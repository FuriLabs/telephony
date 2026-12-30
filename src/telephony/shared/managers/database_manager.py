# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Furi Labs
#
# Authors:
# Bardia Moshiri <bardia@furilabs.com>
# Alaraajavamma <aki@urheiluaki.fi>

import json
import os
import re
import shutil
import sqlite3
import threading
from gettext import gettext as _

from gi.repository import GLib, GObject
from telephony.shared.utils.log_utils import logger

from telephony.shared.utils.datetime_utils import format_timestamp
from telephony.shared.utils.phone_utils import build_search_variants, normalize_number
from telephony.shared.utils.thread_utils import run_in_background

SQLITE_MAX_BATCH_VARIABLES = 900
SQLITE_CACHE_KIB = 512
PHONE_VARIANT_PATTERN = re.compile(r"[0-9+*#]+")


HISTORY_COLUMNS = ("id", "number", "name", "direction", "duration",
                   "timestamp", "anonymous", "multiparty", "transferred",
                   "disconnect_reason")


def fts_match_query(query):
    """Turn what somebody typed into a prefix MATCH expression fts5 will accept.

    Bare words go into fts5 as syntax, so an apostrophe or a bracket raises a syntax
    error rather than finding nothing, and the search returns empty with no sign of
    why. Quoting each word hands it over as a literal string instead.
    """
    terms = []
    for word in query.split():
        escaped = word.replace('"', '""')
        terms.append(f'"{escaped}"*')
    return " AND ".join(terms)


class DatabaseManager(GObject.Object):

    __gsignals__ = {
        "history-updated": (GObject.SignalFlags.RUN_FIRST, None, ()),
        "messages-updated": (GObject.SignalFlags.RUN_FIRST, None, (str, str)),
        "blocklist-updated": (GObject.SignalFlags.RUN_FIRST, None, ()),
        "contacts-updated": (GObject.SignalFlags.RUN_FIRST, None, ())
    }

    def __init__(self, eds_manager, gsettings_mgr=None, owns_writes=True):
        """Initialize the database manager. owns_writes is False in a window process, whose writes must go through the daemon interface; every data write refuses locally so a bypass cannot creep back in."""
        GObject.Object.__init__(self)
        self.eds = eds_manager
        self.gsettings_mgr = gsettings_mgr
        self.owns_writes = owns_writes

        self.conn_calls = None
        self.conn_messages = None
        self.conn_blocklist = None
        self.conn_contacts = None

        self.lock = threading.Lock()
        self.init_dbs()

    def tune_connection(self, conn):
        """Apply WAL journaling, relaxed sync and a bounded page cache. sqlite would otherwise keep up to two megabytes of pages warm per connection, and this manager holds four connections in every process for databases read in occasional bursts."""
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA synchronous=NORMAL")
            conn.execute(f"PRAGMA cache_size=-{SQLITE_CACHE_KIB}")
        except Exception as e:
            logger.warning(f"[DB] Connection tuning failed: {e}")

    def init_dbs(self):
        try:
            data_dir = os.path.join(GLib.get_user_data_dir(), "telephony")

            if not os.path.exists(data_dir):
                os.makedirs(data_dir, exist_ok=True)

            att_dir = os.path.join(data_dir, "attachments")
            if not os.path.exists(att_dir):
                os.makedirs(att_dir, exist_ok=True)

            self.conn_contacts = sqlite3.connect(os.path.join(data_dir, "contacts.db"), check_same_thread=False)
            self.tune_connection(self.conn_contacts)
            self.conn_calls = sqlite3.connect(os.path.join(data_dir, "calls.db"), check_same_thread=False)
            self.tune_connection(self.conn_calls)
            self.conn_messages = sqlite3.connect(os.path.join(data_dir, "messages.db"), check_same_thread=False)
            self.tune_connection(self.conn_messages)
            self.conn_blocklist = sqlite3.connect(os.path.join(data_dir, "blocklist.db"), check_same_thread=False)
            self.tune_connection(self.conn_blocklist)

            if self.owns_writes:
                self.migrate_schema()

            logger.info("[DB] Databases initialized.")
        except Exception as e:
            logger.error(f"[DB] Init Error: {e}")

    def migrate_schema(self):
        try:
            c = self.conn_contacts.cursor()
            c.execute('''CREATE TABLE IF NOT EXISTS contacts
                         (uid TEXT PRIMARY KEY,
                          source_uid TEXT NOT NULL,
                          name TEXT,
                          phones TEXT,
                          emails TEXT,
                          vcard TEXT,
                          search_index_name TEXT,
                          search_index_phones TEXT,
                          is_fav INTEGER DEFAULT 0,
                          vcard_hash TEXT)''')
            c.execute("CREATE INDEX IF NOT EXISTS idx_source_uid ON contacts(source_uid)")

            self.conn_contacts.commit()

            c = self.conn_calls.cursor()
            c.execute('''CREATE TABLE IF NOT EXISTS history
                         (id INTEGER PRIMARY KEY AUTOINCREMENT,
                          number TEXT,
                          name TEXT,
                          direction TEXT,
                          duration INTEGER,
                          timestamp DATETIME,
                          anonymous INTEGER DEFAULT 0,
                    multiparty INTEGER DEFAULT 0,
                    transferred INTEGER DEFAULT 0)''')
            history_cols = [row[1] for row in c.execute("PRAGMA table_info(history)").fetchall()]
            for column in ("anonymous", "multiparty", "transferred"):
                if column not in history_cols:
                    c.execute(f"ALTER TABLE history ADD COLUMN {column} INTEGER DEFAULT 0")
            if "disconnect_reason" not in history_cols:
                c.execute("ALTER TABLE history ADD COLUMN disconnect_reason TEXT DEFAULT NULL")
            c.execute("CREATE INDEX IF NOT EXISTS idx_history_ts ON history(timestamp DESC, id DESC)")
            c.execute("CREATE INDEX IF NOT EXISTS idx_history_number ON history(number)")
            self.conn_calls.commit()

            c = self.conn_messages.cursor()
            c.execute('''CREATE TABLE IF NOT EXISTS messages
                         (id INTEGER PRIMARY KEY AUTOINCREMENT,
                          remote_number TEXT,
                          direction TEXT,
                          body TEXT,
                          status TEXT,
                          timestamp DATETIME,
                          type TEXT DEFAULT 'sms',
                          subject TEXT DEFAULT NULL,
                          attachments TEXT DEFAULT '[]',
                          sender TEXT)''')
            c.execute('''CREATE TABLE IF NOT EXISTS group_names
                         (id TEXT PRIMARY KEY, name TEXT)''')
            c.execute("CREATE INDEX IF NOT EXISTS idx_messages_conv ON messages(remote_number, timestamp DESC, id DESC)")
            c.execute("CREATE INDEX IF NOT EXISTS idx_messages_unread ON messages(remote_number) WHERE status='unread' AND direction='incoming'")

            try:
                c.execute("SELECT sql FROM sqlite_master WHERE name='messages_search'")
                row = c.fetchone()
                if row and "content=" not in row[0]:
                    logger.info("[DB] Dropping legacy FTS table")
                    c.execute("DROP TABLE messages_search")
            except Exception as e:
                logger.error(f"[DB] Legacy FTS Check Error: {e}")

            c.execute('''CREATE VIRTUAL TABLE IF NOT EXISTS messages_search
                         USING fts5(body, remote_number, content='messages', content_rowid='id')''')

            c.execute('''CREATE TRIGGER IF NOT EXISTS messages_ai AFTER INSERT ON messages BEGIN
                           INSERT INTO messages_search(rowid, body, remote_number) VALUES (new.id, new.body, new.remote_number);
                         END;''')
            c.execute('''CREATE TRIGGER IF NOT EXISTS messages_ad AFTER DELETE ON messages BEGIN
                           INSERT INTO messages_search(messages_search, rowid, body, remote_number) VALUES('delete', old.id, old.body, old.remote_number);
                         END;''')
            c.execute('''CREATE TRIGGER IF NOT EXISTS messages_au AFTER UPDATE ON messages BEGIN
                           INSERT INTO messages_search(messages_search, rowid, body, remote_number) VALUES('delete', old.id, old.body, old.remote_number);
                           INSERT INTO messages_search(rowid, body, remote_number) VALUES (new.id, new.body, new.remote_number);
                         END;''')

            self.conn_messages.commit()
            self.upgrade_schema_messages()
            self.rebuild_fts()

            c = self.conn_blocklist.cursor()
            c.execute('''CREATE TABLE IF NOT EXISTS blocklist
                         (id INTEGER PRIMARY KEY AUTOINCREMENT,
                          number TEXT UNIQUE NOT NULL,
                          note TEXT,
                          block_calls INTEGER DEFAULT 1,
                          block_messages INTEGER DEFAULT 1)'''
                      )
            block_cols = [row[1] for row in c.execute("PRAGMA table_info(blocklist)").fetchall()]
            for column in ("block_calls", "block_messages"):
                if column not in block_cols:
                    c.execute(f"ALTER TABLE blocklist ADD COLUMN {column} INTEGER DEFAULT 1")
            self.conn_blocklist.commit()
        except Exception as e:
            logger.error(f"[DB] Migrate Error: {e}")

    def upgrade_schema_messages(self):
        try:
            with self.lock:
                c = self.conn_messages.cursor()
                c.execute("PRAGMA table_info(messages)")
                cols = [info[1] for info in c.fetchall()]

                if "subject" not in cols:
                    logger.info("[DB] Upgrading messages schema: Adding 'subject'")
                    c.execute("ALTER TABLE messages ADD COLUMN subject TEXT DEFAULT NULL")

                if "attachments" not in cols:
                    logger.info("[DB] Upgrading messages schema: Adding 'attachments'")
                    c.execute("ALTER TABLE messages ADD COLUMN attachments TEXT DEFAULT '[]'")

                if "sender" not in cols:
                    logger.info("[DB] Upgrading messages schema: Adding 'sender'")
                    c.execute("ALTER TABLE messages ADD COLUMN sender TEXT")

                if "scheduled_timestamp" not in cols:
                    logger.info("[DB] Upgrading messages schema: Adding 'scheduled_timestamp'")
                    c.execute("ALTER TABLE messages ADD COLUMN scheduled_timestamp TEXT DEFAULT NULL")

                if "is_favorite" not in cols:
                    logger.info("[DB] Upgrading messages schema: Adding 'is_favorite'")
                    c.execute("ALTER TABLE messages ADD COLUMN is_favorite INTEGER DEFAULT 0")

                self.conn_messages.commit()
        except Exception as e:
            logger.error(f"[DB] Schema Upgrade Error: {e}")

    def rebuild_fts(self):
        try:
            with self.lock:
                c = self.conn_messages.cursor()
                fts_count = 0
                try:
                    c.execute("SELECT count(*) FROM messages_search_docsize")
                    row = c.fetchone()
                    if row:
                        fts_count = row[0]
                except sqlite3.OperationalError as e:
                    logger.debug(f"[DB] FTS docsize table unavailable, assuming empty index: {e}")

                c.execute("SELECT count(*) FROM messages")
                msg_count = c.fetchone()[0]

                if fts_count == 0 and msg_count > 0:
                    logger.info("[DB] Rebuilding FTS index...")
                    c.execute("INSERT INTO messages_search(messages_search) VALUES('rebuild')")
                    self.conn_messages.commit()
        except Exception as e:
            logger.error(f"[DB] FTS Rebuild Error: {e}")

    def get_data_dir(self):
        return os.path.join(GLib.get_user_data_dir(), "telephony")

    def refuse_write(self, action):
        if self.owns_writes:
            return False
        logger.error(f"[DB] Refusing {action}: only the daemon writes the database")
        return True

    def set_group_name(self, recipients_list, name):
        if self.refuse_write("set_group_name"):
            return False
        try:
            sorted_nums = sorted([normalize_number(n, permissive=True) for n in recipients_list])
            group_id = ",".join(sorted_nums)

            with self.lock:
                c = self.conn_messages.cursor()
                if not name:
                    c.execute("DELETE FROM group_names WHERE id=?", (group_id,))
                else:
                    c.execute("INSERT OR REPLACE INTO group_names (id, name) VALUES (?, ?)", (group_id, name))
                self.conn_messages.commit()
            return True
        except Exception as e:
            logger.error(f"[DB] Set Group Name Error: {e}")
            return False

    def get_all_group_names(self):
        try:
            with self.lock:
                c = self.conn_messages.cursor()
                c.execute("SELECT id, name FROM group_names")
                return dict(c.fetchall())
        except Exception as e:
            logger.error(f"[DB] Get Group Names Error: {e}")
            return {}

    def get_group_name(self, recipients_list):
        try:
            sorted_nums = sorted([normalize_number(n, permissive=True) for n in recipients_list])
            group_id = ",".join(sorted_nums)
            with self.lock:
                c = self.conn_messages.cursor()
                c.execute("SELECT name FROM group_names WHERE id=?", (group_id,))
                row = c.fetchone()
                return row[0] if row else None
        except Exception as e:
            logger.error(f"[DB] Get Group Name Error: {e}")
            return None

    def clear_messages(self):
        if self.refuse_write("clear_messages"):
            return False
        try:
            with self.lock:
                c = self.conn_messages.cursor()
                c.execute("DELETE FROM messages")
                self.conn_messages.commit()

            att_dir = os.path.join(self.get_data_dir(), "attachments")
            if os.path.exists(att_dir):
                shutil.rmtree(att_dir)
                os.makedirs(att_dir)

            with self.lock:
                self.conn_messages.execute("VACUUM")

            GLib.idle_add(self.emit, "messages-updated", "", "delete")
            return True
        except Exception as e:
            logger.error(f"[DB] Clear Messages Error: {e}")
            return False

    def count_rows(self, table):
        connections = {
            "history": self.conn_calls,
            "messages": self.conn_messages,
            "group_names": self.conn_messages,
            "blocklist": self.conn_blocklist,
        }
        connection = connections.get(table)
        if connection is None:
            logger.error(f"[DB] No connection for counting {table}")
            return 0
        try:
            with self.lock:
                c = connection.cursor()
                c.execute(f"SELECT COUNT(*) FROM {table}")
                row = c.fetchone()
                return row[0] if row else 0
        except Exception as e:
            logger.error(f"[DB] Count {table} error: {e}")
            return 0

    def clear_group_names(self):
        if self.refuse_write("clear_group_names"):
            return False
        try:
            with self.lock:
                self.conn_messages.execute("DELETE FROM group_names")
                self.conn_messages.commit()
            return True
        except Exception as e:
            logger.error(f"[DB] Clear Group Names Error: {e}")
            return False

    def clear_blocklist(self):
        if self.refuse_write("clear_blocklist"):
            return False
        try:
            with self.lock:
                self.conn_blocklist.execute("DELETE FROM blocklist")
                self.conn_blocklist.commit()
            GLib.idle_add(self.emit, "blocklist-updated")
            return True
        except Exception as e:
            logger.error(f"[DB] Clear Blocklist Error: {e}")
            return False

    def clear_history(self):
        if self.refuse_write("clear_history"):
            return
        try:
            with self.lock:
                c = self.conn_calls.cursor()
                c.execute("DELETE FROM history")
                self.conn_calls.commit()
            GLib.idle_add(self.emit, "history-updated")
        except Exception as e:
            logger.error(f"[DB] Clear History Error: {e}")


    def clear_everything(self):
        if self.refuse_write("clear_everything"):
            return False
        self.clear_messages()

        try:
            with self.lock:
                self.conn_calls.execute("DELETE FROM history")
                self.conn_calls.commit()
                self.conn_blocklist.execute("DELETE FROM blocklist")
                self.conn_blocklist.commit()
                self.conn_messages.execute("DELETE FROM group_names")
                self.conn_messages.commit()

                self.conn_calls.execute("VACUUM")
                self.conn_blocklist.execute("VACUUM")


                GLib.idle_add(self.emit, "history-updated")
                GLib.idle_add(self.emit, "blocklist-updated")

                return True
        except Exception as e:
            logger.error(f"[DB] Clear Everything Error: {e}")
            return False

    def add_call(self, number, _name_ignored, direction, duration=0, anonymous=False,
                 multiparty=False, transferred=False, disconnect_reason=None):
        if self.refuse_write("add_call"):
            return

        def task():
            try:
                norm_number = normalize_number(number, permissive=False)
                real_name = "Unknown"
                if self.eds:
                    real_name = self.eds.get_contact_name(norm_number) or "Unknown"
                now_str = format_timestamp()

                with self.lock:
                    c = self.conn_calls.cursor()
                    c.execute("INSERT INTO history (number, name, direction, duration, timestamp, anonymous, multiparty, transferred, disconnect_reason) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                              (norm_number, real_name, direction, duration, now_str, 1 if anonymous else 0,
                               1 if multiparty else 0, 1 if transferred else 0, disconnect_reason))
                    self.conn_calls.commit()
                GLib.idle_add(self.emit, "history-updated")
            except Exception as e:
                logger.error(f"[DB] Add Call Error: {e}")
        run_in_background(task)

    def get_history(self, direction=None, limit=200, offset=0):
        try:
            with self.lock:
                c = self.conn_calls.cursor()
                sql = "SELECT id, number, name, direction, duration, timestamp, anonymous, multiparty, transferred, disconnect_reason FROM history"
                params = []

                if direction and direction != "all":
                    if direction == "incoming":
                        sql += " WHERE direction IN ('incoming', 'missed', 'rejected')"
                    elif direction == "outgoing":
                        sql += " WHERE direction IN ('outgoing', 'cancelled')"
                    else:
                        sql += " WHERE direction = ?"
                        params.append(direction)

                sql += " ORDER BY timestamp DESC, id DESC LIMIT ? OFFSET ?"
                params.extend([limit, offset])

                c.execute(sql, params)
                return [dict(zip(HISTORY_COLUMNS, r)) for r in c.fetchall()]
        except Exception as e:
            logger.error(f"[DB] Get History Error: {e}")
            return []

    def search_history(self, query, limit=50, offset=0):
        try:
            found_numbers = set()
            if self.eds:
                contacts = self.eds.search_contacts(query)
                for c in contacts:
                    if c[3]:
                        for p in c[3]:
                            found_numbers.add(p[0])

            with self.lock:
                c = self.conn_calls.cursor()

                sql = "SELECT id, number, name, direction, duration, timestamp, anonymous, multiparty, transferred, disconnect_reason FROM history WHERE "
                params = []

                conditions = ["number LIKE ?"]
                params.append(f"%{query}%")

                if found_numbers:
                    placeholders = ",".join("?" * len(found_numbers))
                    conditions.append(f"number IN ({placeholders})")
                    params.extend(list(found_numbers))

                sql += f"({" OR ".join(conditions)})"
                sql += " ORDER BY timestamp DESC, id DESC LIMIT ? OFFSET ?"
                params.extend([limit, offset])

                c.execute(sql, params)
                return [dict(zip(HISTORY_COLUMNS, r)) for r in c.fetchall()]
        except Exception as e:
            logger.error(f"[DB] Search History Error: {e}")
            return []

    def delete_call_by_id(self, call_id):
        if self.refuse_write("delete_call_by_id"):
            return

        def task():
            try:
                with self.lock:
                    c = self.conn_calls.cursor()
                    c.execute("DELETE FROM history WHERE id=?", (call_id,))
                    self.conn_calls.commit()
                GLib.idle_add(self.emit, "history-updated")
            except Exception as e:
                logger.error(f"[DB] Delete Call Error: {e}")
        run_in_background(task)

    def update_history_names(self, numbers, new_name=None):
        if not numbers:
            return
        if self.refuse_write("update_history_names"):
            return
        try:
            with self.lock:
                c = self.conn_calls.cursor()
                placeholders = ",".join("?" * len(numbers))

                if new_name:
                    sql = f"UPDATE history SET name=? WHERE number IN ({placeholders})"
                    params = [new_name] + list(numbers)
                else:
                    sql = f"UPDATE history SET name=number WHERE number IN ({placeholders})"
                    params = list(numbers)

                c.execute(sql, params)
                self.conn_calls.commit()
                logger.info(f"[DB] Updated history names for {len(numbers)} numbers.")
            GLib.idle_add(self.emit, "history-updated")
        except Exception as e:
            logger.error(f"[DB] Update history names error: {e}")

    def normalize_chat_id(self, number_or_list):
        if isinstance(number_or_list, list):
            cleaned = [normalize_number(n, permissive=True) for n in number_or_list]
            return ",".join(sorted(cleaned))
        if "," in str(number_or_list):
            return number_or_list
        return normalize_number(number_or_list, permissive=True)

    def has_conversation(self, number_or_list):
        try:
            chat_id = self.normalize_chat_id(number_or_list)
            with self.lock:
                c = self.conn_messages.cursor()
                c.execute("SELECT 1 FROM messages WHERE remote_number=? AND status != 'draft' LIMIT 1", (chat_id,))
                return c.fetchone() is not None
        except Exception as e:
            logger.error(f"[DB] Conversation exists check error: {e}")
            return False

    def get_conversation_summary(self, number):
        try:
            chat_id = self.normalize_chat_id(number)
            with self.lock:
                c = self.conn_messages.cursor()
                c.execute('''SELECT body, timestamp, status,
                                    (SELECT COUNT(*) FROM messages WHERE remote_number=? AND status='unread' AND direction='incoming')
                             FROM messages WHERE remote_number=?
                             ORDER BY timestamp DESC, id DESC LIMIT 1''', (chat_id, chat_id))
                return c.fetchone()
        except Exception as e:
            logger.error(f"[DB] Get Conversation Summary Error: {e}")
            return None

    def get_conversation_ids(self):
        try:
            with self.lock:
                c = self.conn_messages.cursor()
                c.execute("SELECT DISTINCT remote_number FROM messages WHERE status != 'draft'")
                return [r[0] for r in c.fetchall() if r[0]]
        except Exception as e:
            logger.error(f"[DB] Get Conversation Ids Error: {e}")
            return []

    def thread_participants(self, parts):
        """An incoming group message lists everyone but the receiver while an outgoing one is addressed to everyone, so the same conversation would otherwise get two keys."""
        if len(parts) < 2:
            return parts

        own = self.gsettings_mgr.get_setting("own_number") if self.gsettings_mgr else ""
        if not own:
            return parts

        norm_own = normalize_number(own, permissive=True)
        kept = [p for p in parts if p != norm_own]
        return kept if kept else parts

    def add_message(self, remote_number, direction, body, status="unread", attachments=[], sender=None, scheduled_timestamp=None, msg_type=None):
        if not remote_number or not direction:
            logger.warning("[DB] Cannot add message: missing remote_number or direction.")
            return None
        if self.refuse_write("add_message"):
            return None
        try:
            if isinstance(remote_number, list):
                parts = [normalize_number(n, permissive=True) for n in remote_number]
            elif "," in str(remote_number):
                parts = [normalize_number(n, permissive=True)
                         for n in str(remote_number).split(",") if n.strip()]
            else:
                parts = None

            if parts is None:
                norm_number = normalize_number(remote_number, permissive=True)
            else:
                norm_number = ",".join(sorted(self.thread_participants(parts)))

            att_json = json.dumps(attachments) if attachments else "[]"
            if not msg_type:
                msg_type = "mms" if attachments else "sms"

            if not sender:
                sender = "Me" if direction == "outgoing" else norm_number

            now_str = format_timestamp()
            final_ts = now_str
            if status == "scheduled" and scheduled_timestamp:
                final_ts = scheduled_timestamp

            with self.lock:
                c = self.conn_messages.cursor()
                c.execute('''INSERT INTO messages
                             (remote_number, direction, body, status, timestamp, type, attachments, sender, scheduled_timestamp)
                             VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)''',
                          (norm_number, direction, body, status, final_ts, msg_type, att_json, sender, scheduled_timestamp))
                self.conn_messages.commit()
                rowid = c.lastrowid

            GLib.idle_add(self.emit, "messages-updated", norm_number, "insert")
            return rowid
        except Exception as e:
            logger.error(f"[DB] Add Message Error: {e}")
            return None

    def get_missed_scheduled_messages(self, timestamp_limit):
        try:
            with self.lock:
                c = self.conn_messages.cursor()
                c.execute('''SELECT id, remote_number, body, subject, attachments, scheduled_timestamp
                             FROM messages
                             WHERE status='scheduled' AND scheduled_timestamp < ?''', (timestamp_limit,))
                return c.fetchall()
        except Exception as e:
            logger.error(f"[DB] Get Missed Scheduled Messages Error: {e}")
            return []

    def get_recent_scheduled_messages(self, start_ts, end_ts):
        try:
            with self.lock:
                c = self.conn_messages.cursor()
                c.execute('''SELECT id, remote_number, body, subject, attachments, scheduled_timestamp
                             FROM messages
                             WHERE status='scheduled' AND scheduled_timestamp >= ? AND scheduled_timestamp <= ?''', (start_ts, end_ts))
                return c.fetchall()
        except Exception as e:
            logger.error(f"[DB] Get Recent Scheduled Messages Error: {e}")
            return []

    def get_next_scheduled_timestamp(self):
        try:
            with self.lock:
                c = self.conn_messages.cursor()
                c.execute("SELECT MIN(scheduled_timestamp) FROM messages WHERE status='scheduled'")
                row = c.fetchone()
                return row[0] if row else None
        except Exception as e:
            logger.error(f"[DB] Get Next Scheduled Timestamp Error: {e}")
            return None

    def get_message_details(self, msg_id):
        try:
            with self.lock:
                c = self.conn_messages.cursor()
                c.execute('''SELECT id, remote_number, body, subject, attachments, status
                             FROM messages WHERE id=?''', (msg_id,))
                return c.fetchone()
        except Exception as e:
            logger.error(f"[DB] Get Message Details Error: {e}")
            return None

    def update_message_status(self, msg_id, status):
        if self.refuse_write("update_message_status"):
            return False
        try:
            with self.lock:
                c = self.conn_messages.cursor()
                c.execute("UPDATE messages SET status=? WHERE id=?", (status, msg_id))
                c.execute("SELECT remote_number FROM messages WHERE id=?", (msg_id,))
                row = c.fetchone()
                self.conn_messages.commit()

            GLib.idle_add(self.emit, "messages-updated", row[0] if row else "", "status")
            return True
        except Exception as e:
            logger.error(f"[DB] Update Status Error: {e}")
            return False

    def fail_stale_sending(self):
        if self.refuse_write("fail_stale_sending"):
            return
        try:
            with self.lock:
                c = self.conn_messages.cursor()
                c.execute("UPDATE messages SET status='failed' WHERE status='sending'")
                changed = c.rowcount
                self.conn_messages.commit()

            if changed > 0:
                logger.warning(f"[DB] Marked {changed} stale sending messages as failed")
                GLib.idle_add(self.emit, "messages-updated", "", "status")
        except Exception as e:
            logger.error(f"[DB] Fail Stale Sending Error: {e}")

    def complete_incoming_download(self, msg_id, body, attachments, status,
                                   sender=None, remote_number=None):
        """A notification carries only the sender, so a group MMS is announced against that one number and the thread has to be rekeyed once the fetched body names everyone else."""
        if self.refuse_write("complete_incoming_download"):
            return False
        try:
            att_json = json.dumps(attachments) if attachments else "[]"
            msg_type = "mms"

            norm_number = None
            if remote_number:
                if isinstance(remote_number, list):
                    norm_number = ",".join(sorted(
                        normalize_number(n, permissive=True) for n in remote_number))
                else:
                    norm_number = normalize_number(remote_number, permissive=True)

            with self.lock:
                c = self.conn_messages.cursor()
                if norm_number:
                    c.execute("UPDATE messages SET remote_number=? WHERE id=?",
                              (norm_number, msg_id))
                if sender:
                    c.execute("""UPDATE messages
                                 SET body=?, attachments=?, status=?, type=?, sender=?
                                 WHERE id=?""",
                              (body, att_json, status, msg_type, sender, msg_id))
                else:
                    c.execute("""UPDATE messages
                                 SET body=?, attachments=?, status=?, type=?
                                 WHERE id=?""",
                              (body, att_json, status, msg_type, msg_id))
                c.execute("SELECT remote_number FROM messages WHERE id=?", (msg_id,))
                row = c.fetchone()
                self.conn_messages.commit()

            GLib.idle_add(self.emit, "messages-updated", row[0] if row else "", "content")
            return True
        except Exception as e:
            logger.error(f"[DB] Complete Incoming Download Error: {e}")
            return False

    def fail_stale_downloading(self):
        """A download interrupted by a restart can never be resumed: mmsd keeps
        no fetch state across its own restart, so the row would otherwise sit at
        downloading for good. Mirrors fail_stale_sending for the receive side."""
        if self.refuse_write("fail_stale_downloading"):
            return
        try:
            with self.lock:
                c = self.conn_messages.cursor()
                c.execute("UPDATE messages SET status='download_failed' WHERE status='downloading'")
                changed = c.rowcount
                self.conn_messages.commit()

            if changed > 0:
                logger.warning(f"[DB] Marked {changed} stale downloading messages as failed")
                GLib.idle_add(self.emit, "messages-updated", "", "status")
        except Exception as e:
            logger.error(f"[DB] Fail Stale Downloading Error: {e}")

    def update_message_schedule(self, msg_id, status="sent", timestamp=None):
        if self.refuse_write("update_message_schedule"):
            return False
        try:
            with self.lock:
                c = self.conn_messages.cursor()
                if status == "scheduled" and timestamp:
                    c.execute("UPDATE messages SET status=?, scheduled_timestamp=? WHERE id=?", (status, timestamp, msg_id))
                elif status in ("sent", "sending"):
                    now_str = format_timestamp()
                    c.execute("UPDATE messages SET status=?, timestamp=?, scheduled_timestamp=NULL WHERE id=?", (status, now_str, msg_id))
                else:
                    c.execute("UPDATE messages SET status=? WHERE id=?", (status, msg_id))
                c.execute("SELECT remote_number FROM messages WHERE id=?", (msg_id,))
                row = c.fetchone()
                self.conn_messages.commit()
                GLib.idle_add(self.emit, "messages-updated", row[0] if row else "", "status")
                return True
        except Exception as e:
            logger.error(f"[DB] Update Schedule Error: {e}")
            return False

    def get_conversations(self, query=None, limit=50, offset=0, filters=(), favorite_ids=()):
        """Latest message per thread, narrowed by any combination of filter names.

        Filters combine, so asking for both halves of one axis (group and individual)
        is a contradiction the caller has to avoid: it returns nothing, correctly.

        A thread counts as a favorite either because it was marked as one, which only
        the window knows about, or because a message inside it was starred, which only
        the database knows about. The caller passes the first in so one query can
        answer both.
        """
        try:
            with self.lock:
                c = self.conn_messages.cursor()

                base_query = '''
                    SELECT m.remote_number, m.body, m.timestamp,
                           (SELECT COUNT(*) FROM messages WHERE remote_number = m.remote_number AND status = 'unread' AND direction='incoming') as unread_count,
                           m.id,
                           m.status
                    FROM messages m
                    WHERE m.id IN (
                        SELECT id FROM messages m2
                        WHERE m2.remote_number = m.remote_number
                        ORDER BY m2.timestamp DESC, m2.id DESC LIMIT 1
                    )
                '''

                if "unread" in filters:
                    base_query += " AND (SELECT COUNT(*) FROM messages WHERE remote_number = m.remote_number AND status = 'unread' AND direction='incoming') > 0"
                if "group" in filters:
                    base_query += " AND m.remote_number LIKE '%,%'"
                if "individual" in filters:
                    base_query += " AND m.remote_number NOT LIKE '%,%'"
                if "service" in filters:
                    base_query += " AND m.remote_number GLOB '*[a-zA-Z]*'"

                params = []
                if "favorite" in filters:
                    starred = ("EXISTS (SELECT 1 FROM messages f WHERE f.remote_number ="
                               " m.remote_number AND f.is_favorite = 1)")
                    marked = list(favorite_ids)
                    if marked:
                        placeholders = ",".join("?" * len(marked))
                        base_query += f" AND ({starred} OR m.remote_number IN ({placeholders}))"
                        params.extend(marked)
                    else:
                        base_query += f" AND {starred}"

                base_query += " ORDER BY m.timestamp DESC, m.id DESC"

                needs_contact_filter = "saved" in filters or "unknown" in filters

                if not needs_contact_filter:
                    base_query += " LIMIT ? OFFSET ?"
                    c.execute(base_query, params + [limit, offset])
                    rows = c.fetchall()
                    return rows

                c.execute(base_query, params)
                all_rows = c.fetchall()

                filtered_rows = []
                contact_map = self.get_contacts_lookup_map()

                for r in all_rows:
                    num = str(r[0])
                    is_saved = False
                    if "," in num:
                        recipients = [n.strip() for n in num.split(",")]
                        for rc in recipients:
                            norm = normalize_number(rc)
                            if norm in contact_map:
                                is_saved = True
                                break
                    else:
                        norm = normalize_number(num)
                        if norm in contact_map:
                            is_saved = True

                    if "saved" in filters and not is_saved:
                        continue
                    if "unknown" in filters and is_saved:
                        continue
                    filtered_rows.append(r)

                return filtered_rows[offset:offset+limit]
        except Exception as e:
            logger.error(f"[DB] Get Conversations Error: {e}")
            return []

    def search_messages(self, query, chat_id=None, limit=50, offset=0):
        try:
            with self.lock:
                c = self.conn_messages.cursor()

                fts_query = fts_match_query(query)

                sql = """
                    SELECT m.remote_number, m.body, m.timestamp, m.id
                    FROM messages_search fts
                    JOIN messages m ON fts.rowid = m.id
                    WHERE messages_search MATCH ?
                """
                params = [fts_query]

                if chat_id:
                    if "," in str(chat_id):
                        norm_id = chat_id
                    else:
                        norm_id = normalize_number(chat_id, permissive=True)

                    sql += " AND m.remote_number = ?"
                    params.append(norm_id)

                sql += " ORDER BY rank LIMIT ? OFFSET ?"
                params.extend([limit, offset])

                c.execute(sql, params)
                return c.fetchall()
        except Exception as e:
            logger.error(f"[DB] Search Error: {e}")
            try:
                with self.lock:
                    c = self.conn_messages.cursor()
                    sql = "SELECT remote_number, body, timestamp, id FROM messages WHERE (body LIKE ? OR remote_number LIKE ?)"
                    like_query = f"%{query}%"
                    params = [like_query, like_query]

                    if chat_id:
                        sql += " AND remote_number = ?"
                        params.append(chat_id)

                    sql += " ORDER BY timestamp DESC, id DESC LIMIT ? OFFSET ?"
                    params.extend([limit, offset])

                    c.execute(sql, params)
                    return c.fetchall()
            except Exception as e:
                logger.error(f"[DB] Fallback Search Error: {e}")
                return []

    def get_message_offset(self, msg_id):
        try:
            with self.lock:
                c = self.conn_messages.cursor()
                c.execute("SELECT remote_number, timestamp FROM messages WHERE id=?", (msg_id,))
                target = c.fetchone()
                if not target:
                    return 0
                remote_number, target_ts = target
                c.execute("SELECT COUNT(*) FROM messages WHERE remote_number=? AND timestamp > ?", (remote_number, target_ts))
                row = c.fetchone()
                return row[0] if row else 0
        except Exception as e:
            logger.error(f"[DB] Get Message Offset Error: {e}")
            return 0

    def get_chat_messages_around(self, msg_id, limit_before=20, limit_after=50):
        try:
            with self.lock:
                c = self.conn_messages.cursor()

                c.execute("SELECT remote_number, timestamp FROM messages WHERE id=?", (msg_id,))
                target = c.fetchone()
                if not target:
                    return []

                remote_number, target_ts = target

                c.execute('''SELECT id, direction, body, timestamp, status, subject, attachments, sender, scheduled_timestamp, is_favorite
                             FROM messages
                             WHERE remote_number=? AND timestamp <= ? AND id != ?
                             ORDER BY timestamp DESC, id DESC LIMIT ?''',
                          (remote_number, target_ts, msg_id, limit_before))
                before = c.fetchall()

                c.execute('''SELECT id, direction, body, timestamp, status, subject, attachments, sender, scheduled_timestamp, is_favorite
                             FROM messages
                             WHERE remote_number=? AND timestamp >= ? AND id != ?
                             ORDER BY timestamp ASC, id ASC LIMIT ?''',
                          (remote_number, target_ts, msg_id, limit_after))
                after = c.fetchall()

                c.execute('''SELECT id, direction, body, timestamp, status, subject, attachments, sender, scheduled_timestamp, is_favorite
                             FROM messages WHERE id=?''', (msg_id,))
                current = c.fetchall()

                full_list = before[::-1] + current + after

                return [
                    (
                        r[0], r[1], r[2], r[3], r[4], r[5],
                        json.loads(r[6]) if r[6] else [],
                        r[7] if len(r) > 7 else "Unknown",
                        r[8] if len(r) > 8 else None,
                        bool(r[9]) if len(r) > 9 else False
                    )
                    for r in full_list
                ]
        except Exception as e:
            logger.error(f"[DB] Get Context Error: {e}")
            return []

    def get_chat_messages(self, number, limit=100, offset=0):
        try:
            if "," in str(number):
                norm_number = number
            else:
                norm_number = normalize_number(number, permissive=True)

            with self.lock:
                c = self.conn_messages.cursor()
                c.execute('''SELECT id, direction, body, timestamp, status, subject, attachments, sender, scheduled_timestamp, is_favorite
                             FROM messages WHERE remote_number=?
                             ORDER BY timestamp DESC, id DESC LIMIT ? OFFSET ?''', (norm_number, limit, offset))

                raw_rows = c.fetchall()
                return [
                    (
                        r[0], r[1], r[2], r[3], r[4], r[5],
                        json.loads(r[6]) if r[6] else [],
                        r[7] if len(r) > 7 else "Unknown",
                        r[8] if len(r) > 8 else None,
                        bool(r[9]) if len(r) > 9 else False
                    )
                    for r in raw_rows
                ]
        except Exception as e:
            logger.error(f"[DB] Get Chat Error: {e}")
            return []

    def mark_conversation_read(self, number):
        if self.refuse_write("mark_conversation_read"):
            return
        try:
            if "," in str(number):
                norm_number = number
            else:
                norm_number = normalize_number(number, permissive=True)

            with self.lock:
                c = self.conn_messages.cursor()
                c.execute("UPDATE messages SET status='read' WHERE remote_number=? AND status='unread' AND direction='incoming'", (norm_number,))
                changed = c.rowcount
                self.conn_messages.commit()

            if changed > 0:
                GLib.idle_add(self.emit, "messages-updated", norm_number, "status")
        except Exception as e:
            logger.error(f"[DB] Mark Read Error: {e}")

    def mark_conversation_unread_from_message(self, number, message_id):
        if self.refuse_write("mark_conversation_unread_from_message"):
            return
        try:
            if "," in str(number):
                norm_number = number
            else:
                norm_number = normalize_number(number, permissive=True)

            with self.lock:
                c = self.conn_messages.cursor()
                c.execute("SELECT timestamp FROM messages WHERE id=?", (message_id,))
                row = c.fetchone()
                if not row:
                    return

                target_ts = row[0]
                c.execute("UPDATE messages SET status='unread' WHERE remote_number=? AND direction='incoming' AND status='read' AND (timestamp > ? OR (timestamp = ? AND id >= ?))", (norm_number, target_ts, target_ts, message_id))
                self.conn_messages.commit()
            GLib.idle_add(self.emit, "messages-updated", norm_number, "status")
        except Exception as e:
            logger.error(f"[DB] Mark Unread Error: {e}")

    def set_message_favorite(self, message_id, favorite):
        """Star or unstar one message. Returns whether a row actually changed."""
        if self.refuse_write("set_message_favorite"):
            return False
        try:
            with self.lock:
                c = self.conn_messages.cursor()
                c.execute("SELECT remote_number FROM messages WHERE id=?", (message_id,))
                row = c.fetchone()
                if not row:
                    return False

                c.execute("UPDATE messages SET is_favorite=? WHERE id=?",
                          (1 if favorite else 0, message_id))
                self.conn_messages.commit()
                number = str(row[0])
            GLib.idle_add(self.emit, "messages-updated", number, "status")
            return True
        except Exception as e:
            logger.error(f"[DB] Set Message Favorite Error: {e}")
            return False

    def get_favorite_messages(self, limit=100):
        """Every starred message, newest first, in the shape the search results use."""
        try:
            with self.lock:
                c = self.conn_messages.cursor()
                c.execute("SELECT remote_number, body, timestamp, id FROM messages"
                          " WHERE is_favorite=1 ORDER BY timestamp DESC, id DESC LIMIT ?",
                          (limit,))
                return c.fetchall()
        except Exception as e:
            logger.error(f"[DB] Get Favorite Messages Error: {e}")
            return []

    def get_unread_count(self, number):
        try:
            if isinstance(number, list):
                cleaned = [normalize_number(n, permissive=True) for n in number]
                norm_number = ",".join(sorted(cleaned))
            elif "," in str(number):
                norm_number = number
            else:
                norm_number = normalize_number(number, permissive=True)

            with self.lock:
                c = self.conn_messages.cursor()
                c.execute("SELECT COUNT(*) FROM messages WHERE remote_number=? AND status='unread' AND direction='incoming'", (norm_number,))
                row = c.fetchone()
                return row[0] if row else 0
        except Exception as e:
            logger.error(f"[DB] Get Unread Count Error: {e}")
            return 0

    def get_total_unread_count(self):
        try:
            with self.lock:
                c = self.conn_messages.cursor()
                c.execute("SELECT COUNT(*) FROM messages WHERE status='unread' AND direction='incoming'")
                row = c.fetchone()
                return row[0] if row else 0
        except Exception as e:
            logger.error(f"[DB] Get Total Unread Error: {e}")
            return 0

    def delete_message(self, msg_id):
        if self.refuse_write("delete_message"):
            return False
        try:
            with self.lock:
                c = self.conn_messages.cursor()
                c.execute("SELECT remote_number FROM messages WHERE id=?", (msg_id,))
                row = c.fetchone()
                c.execute("DELETE FROM messages WHERE id=?", (msg_id,))
                self.conn_messages.commit()
                GLib.idle_add(self.emit, "messages-updated", row[0] if row else "", "delete")
                return True
        except Exception as e:
            logger.error(f"[DB] Delete Msg Error: {e}")
            return False

    def delete_drafts(self, number):
        if self.refuse_write("delete_drafts"):
            return False
        try:
            if "," in str(number):
                norm_number = number
            else:
                norm_number = normalize_number(number, permissive=True)

            with self.lock:
                c = self.conn_messages.cursor()
                c.execute("DELETE FROM messages WHERE remote_number=? AND status='draft'", (norm_number,))
                changed = c.rowcount
                self.conn_messages.commit()

            if changed > 0:
                GLib.idle_add(self.emit, "messages-updated", norm_number, "draft")
            return True
        except Exception as e:
            logger.error(f"[DB] Delete Drafts Error: {e}")
            return False

    def delete_conversation(self, number):
        if self.refuse_write("delete_conversation"):
            return False
        try:
            if "," in str(number):
                norm_number = number
            else:
                norm_number = normalize_number(number, permissive=True)

            with self.lock:
                c = self.conn_messages.cursor()
                c.execute("DELETE FROM messages WHERE remote_number=?", (norm_number,))
                self.conn_messages.commit()
                GLib.idle_add(self.emit, "messages-updated", norm_number, "delete")
                return True
        except Exception as e:
            logger.error(f"[DB] Delete Conv Error: {e}")
            return False

    def set_blocked_flags(self, bid, block_calls, block_messages):
        if self.refuse_write("set_blocked_flags"):
            return False
        try:
            with self.lock:
                c = self.conn_blocklist.cursor()
                c.execute("UPDATE blocklist SET block_calls = ?, block_messages = ? WHERE id = ?",
                          (1 if block_calls else 0, 1 if block_messages else 0, bid))
                self.conn_blocklist.commit()
            GLib.idle_add(self.emit, "blocklist-updated")
            return True
        except Exception as e:
            logger.error(f"[DB] Set Blocked Flags Error: {e}")
            return False

    def update_blocked_number(self, bid, number, note="", block_calls=True, block_messages=True):
        if self.refuse_write("update_blocked_number"):
            return False
        try:
            clean_num = normalize_number(number, permissive=False)
            if not clean_num:
                logger.warning("[DB] Refusing a blocklist entry with no number")
                return False

            with self.lock:
                c = self.conn_blocklist.cursor()
                c.execute("SELECT id FROM blocklist WHERE number = ? AND id != ?", (clean_num, bid))
                if c.fetchone() is not None:
                    logger.warning(f"[DB] {clean_num} is already blocked under another entry")
                    return False

                c.execute("""UPDATE blocklist
                             SET number = ?, note = ?, block_calls = ?, block_messages = ?
                             WHERE id = ?""",
                          (clean_num, note, 1 if block_calls else 0,
                           1 if block_messages else 0, bid))
                self.conn_blocklist.commit()

            if self.gsettings_mgr:
                self.gsettings_mgr.remove_from_special_lists(clean_num)
            GLib.idle_add(self.emit, "blocklist-updated")
            return True
        except Exception as e:
            logger.error(f"[DB] Update blocked number error: {e}")
            return False

    def import_blocklist(self, entries):
        if self.refuse_write("import_blocklist"):
            return (0, 0)
        before = {e["number"]: e for e in self.get_blocked_numbers()}
        added = 0
        updated = 0
        for entry in entries:
            number = str(entry.get("number", "")).strip()
            if not number:
                continue
            clean = normalize_number(number, permissive=False)
            ok = self.add_blocked_number(number, str(entry.get("note", "") or ""),
                                         bool(entry.get("block_calls", True)),
                                         bool(entry.get("block_messages", True)))
            if not ok:
                continue
            if clean in before:
                updated += 1
            else:
                added += 1
        return (added, updated)

    def blocking_markers(self):
        return ({"Blocked Number", _("Blocked Number")},
                {"Unknown", _("Unknown")})

    def overwritten_history_names(self):
        blocked, unknown = self.blocking_markers()
        wanted = tuple(blocked | unknown)
        placeholders = ",".join("?" * len(wanted))
        try:
            with self.lock:
                c = self.conn_calls.cursor()
                c.execute(f"SELECT DISTINCT number, name FROM history WHERE name IN ({placeholders})",
                          wanted)
                return c.fetchall()
        except Exception as e:
            logger.error(f"[DB] Could not look for overwritten history names: {e}")
            return []

    def rename_history_rows(self, number, old_name, new_name):
        if new_name == old_name:
            return 0
        try:
            with self.lock:
                c = self.conn_calls.cursor()
                c.execute("UPDATE history SET name=? WHERE number=? AND name=?",
                          (new_name, number, old_name))
                changed = c.rowcount
                self.conn_calls.commit()
            return changed
        except Exception as e:
            logger.error(f"[DB] Could not rename history rows for {number}: {e}")
            return 0

    def repair_blocked_history_names(self):
        if self.refuse_write("repair_blocked_history_names"):
            return

        _blocked, unknown = self.blocking_markers()
        repaired = 0
        for number, name in self.overwritten_history_names():
            resolved = self.eds.get_contact_name(number) if self.eds else None
            if not resolved and name in unknown:
                continue
            repaired += self.rename_history_rows(number, name, resolved or number)

        if repaired:
            logger.info(f"[DB] Gave back {repaired} history names that blocking had written over")
            GLib.idle_add(self.emit, "history-updated")

    def block_number(self, number, note="", block_calls=True, block_messages=True):
        if self.refuse_write("block_number"):
            return False
        clean_num = normalize_number(number, permissive=False)
        return self.add_blocked_number(clean_num, note, block_calls, block_messages)

    def unblock_number(self, bid):
        if self.refuse_write("unblock_number"):
            return
        self.remove_blocked_number(bid)

    def add_blocked_number(self, number, note="", block_calls=True, block_messages=True):
        if self.refuse_write("add_blocked_number"):
            return False
        try:
            clean_num = normalize_number(number, permissive=False)
            with self.lock:
                c = self.conn_blocklist.cursor()
                c.execute("""INSERT INTO blocklist (number, note, block_calls, block_messages)
                             VALUES (?, ?, ?, ?)
                             ON CONFLICT(number) DO UPDATE SET
                               block_calls = MAX(block_calls, excluded.block_calls),
                               block_messages = MAX(block_messages, excluded.block_messages),
                               note = CASE WHEN excluded.note != '' THEN excluded.note ELSE note END""",
                          (clean_num, note, 1 if block_calls else 0, 1 if block_messages else 0))
                self.conn_blocklist.commit()

            if self.gsettings_mgr:
                self.gsettings_mgr.remove_from_special_lists(clean_num)
            GLib.idle_add(self.emit, "blocklist-updated")
            return True
        except sqlite3.IntegrityError:
            return False
        except Exception as e:
            logger.error(f"[DB] Block Error: {e}")
            return False

    def remove_blocked_number(self, bid):
        if self.refuse_write("remove_blocked_number"):
            return
        try:
            with self.lock:
                c = self.conn_blocklist.cursor()
                c.execute("DELETE FROM blocklist WHERE id = ?", (bid,))
                self.conn_blocklist.commit()
            GLib.idle_add(self.emit, "blocklist-updated")
        except Exception as e:
            logger.error(f"[DB] Unblock Error: {e}")

    def is_blocked(self, number, kind="calls"):
        conditions = {"calls": "AND block_calls = 1",
                      "messages": "AND block_messages = 1",
                      "any": ""}
        condition = conditions.get(kind, conditions["calls"])
        try:
            clean_num = normalize_number(number, permissive=False)
            with self.lock:
                c = self.conn_blocklist.cursor()
                c.execute(f"SELECT id FROM blocklist WHERE number = ? {condition}", (clean_num,))
                return c.fetchone() is not None
        except Exception as e:
            logger.error(f"[DB] Block check error: {e}")
            return False

    def get_blocked_numbers(self):
        try:
            with self.lock:
                c = self.conn_blocklist.cursor()
                c.execute("SELECT id, number, note, block_calls, block_messages FROM blocklist ORDER BY id DESC")
                return [{"id": r[0], "number": r[1], "note": r[2],
                         "block_calls": bool(r[3]), "block_messages": bool(r[4])} for r in c.fetchall()]
        except Exception as e:
            logger.error(f"[DB] Get Blocked Numbers Error: {e}")
            return []

    def get_contacts_lookup_map(self):
        if not self.eds:
            return {}
        with self.eds.cache_lock:
            return dict(self.eds.lookup_map)

    def search_contacts(self, query="", limit=None, offset=0):
        if not self.eds:
            return []
        try:
            return self.eds.search_contacts(query, limit=limit, offset=offset)
        except Exception as e:
            logger.error(f"[DB] Search contacts error: {e}")
            return []

    def get_cached_contacts(self, source_uid):
        try:
            with self.lock:
                c = self.conn_contacts.cursor()
                c.execute("SELECT uid, name, phones, emails, vcard_hash, is_fav FROM contacts WHERE source_uid=?", (source_uid,))
                rows = c.fetchall()

            results = []
            for r in rows:
                results.append({
                    "uid": r[0],
                    "name": r[1],
                    "phones": json.loads(r[2]) if r[2] else [],
                    "emails": json.loads(r[3]) if r[3] else [],
                    "vcard_hash": r[4],
                    "is_fav": bool(r[5]),
                })
            return results
        except Exception as e:
            logger.error(f"[DB] Get Cached Contacts Error: {e}")
            return []

    def search_contacts_db(self, query="", limit=None, offset=0):
        try:
            tokens = query.lower().split() if query else []
            if query and not tokens:
                return []

            allowed_sources = self.eds.loaded_source_uids() if self.eds else set()
            if not allowed_sources:
                return []

            where = ["source_uid IN ({})".format(",".join("?" for _ in allowed_sources))]
            params = sorted(allowed_sources)
            for token in tokens:
                clause = ["instr(search_index_name, ?) > 0"]
                params.append(token)
                for variant in build_search_variants(token):
                    if not PHONE_VARIANT_PATTERN.fullmatch(variant):
                        continue
                    clause.append("instr(search_index_phones, ?) > 0")
                    params.append(variant)
                where.append("(" + " OR ".join(clause) + ")")

            sql = ("SELECT uid, name, phones, emails, is_fav, source_uid FROM contacts"
                   + " WHERE " + " AND ".join(where)
                   + " ORDER BY is_fav DESC,"
                   + " CASE WHEN search_index_name IS NULL OR search_index_name = ''"
                   + " THEN 'zz_unknown' ELSE search_index_name END")
            if limit is not None:
                sql += " LIMIT ? OFFSET ?"
                params.extend([limit, offset])
            elif offset:
                sql += " LIMIT -1 OFFSET ?"
                params.append(offset)

            with self.lock:
                c = self.conn_contacts.cursor()
                c.execute(sql, params)
                rows = c.fetchall()

            results = []
            for uid, name, phones_json, emails_json, is_fav, source_uid in rows:
                if not uid:
                    continue
                parts = (name or "").split(" ", 1)
                first = parts[0]
                last = parts[1] if len(parts) > 1 else ""
                phones = json.loads(phones_json) if phones_json else []
                emails = json.loads(emails_json) if emails_json else []
                results.append((uid, first, last, phones, emails, bool(is_fav), source_uid))
            return results
        except Exception as e:
            logger.error(f"[DB] Contact search error: {e}")
            return []

    def get_all_vcards(self, source_uid=None):
        try:
            with self.lock:
                c = self.conn_contacts.cursor()
                if source_uid:
                    c.execute("SELECT vcard FROM contacts WHERE source_uid=?", (source_uid,))
                else:
                    allowed = self.eds.loaded_source_uids() if self.eds else set()
                    if not allowed:
                        return []
                    placeholders = ",".join("?" for _ in allowed)
                    c.execute(f"SELECT vcard FROM contacts WHERE source_uid IN ({placeholders})",
                              sorted(allowed))
                rows = c.fetchall()
            return [r[0] for r in rows if r[0]]
        except Exception as e:
            logger.error(f"[DB] Get vcards error: {e}")
            return []

    def get_contact_vcard(self, uid):
        try:
            with self.lock:
                c = self.conn_contacts.cursor()
                c.execute("SELECT vcard FROM contacts WHERE uid=?", (uid,))
                row = c.fetchone()
                return row[0] if row else ""
        except Exception as e:
            logger.error(f"[DB] Get Contact VCard Error: {e}")
            return ""

    def upsert_contacts_batch(self, data_list, source_uid):
        if self.refuse_write("upsert_contacts_batch"):
            return False
        try:
            batch = []
            for data in data_list:
                uid = data.get("uid")
                if not uid:
                    continue
                name = data.get("name", "")
                phones = json.dumps(data.get("phones", []))
                emails = json.dumps(data.get("emails", []))
                vcard = data.get("vcard", "")
                idx_name = data.get("idx_name", "")
                idx_phones = json.dumps(data.get("idx_phones", []))
                is_fav = 1 if data.get("is_fav") else 0
                vcard_hash = data.get("vcard_hash")
                batch.append((uid, source_uid, name, phones, emails, vcard, idx_name, idx_phones, is_fav, vcard_hash))
            if batch:
                with self.lock:
                    c = self.conn_contacts.cursor()
                    c.executemany("INSERT OR REPLACE INTO contacts (uid, source_uid, name, phones, emails, vcard, search_index_name, search_index_phones, is_fav, vcard_hash) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)", batch)
                    self.conn_contacts.commit()
                GLib.idle_add(self.emit, "contacts-updated")
            return True
        except Exception as e:
            logger.error(f"[DB] Upsert Contacts Batch Error: {e}")
            return False

    def delete_contact(self, uid):
        if self.refuse_write("delete_contact"):
            return False
        try:
            with self.lock:
                c = self.conn_contacts.cursor()

                c.execute("SELECT phones FROM contacts WHERE uid=?", (uid,))
                row = c.fetchone()
                if row:
                    try:
                        phones_json = json.loads(row[0])
                        for p in phones_json:
                            norm = normalize_number(p[0])
                            if norm and self.gsettings_mgr:
                                self.gsettings_mgr.remove_from_special_lists(norm)
                    except json.JSONDecodeError as e:
                        logger.error(f"[DB] Failed to decode phones json during delete: {e}")
                    except Exception as e:
                        logger.error(f"[DB] Error removing from special lists: {e}")

                c.execute("DELETE FROM contacts WHERE uid=?", (uid,))
                self.conn_contacts.commit()
            GLib.idle_add(self.emit, "contacts-updated")
            return True
        except Exception as e:
            logger.error(f"[DB] Delete Contact Error: {e}")
            return False

    def forget_vanished_books(self, known_source_uids):
        """A book that is only switched off keeps its rows, so switching it back on costs no resync. Favourites and the other number lists are left alone, because the same numbers usually come back under a new book."""
        if self.refuse_write("forget_vanished_books"):
            return 0
        if not known_source_uids:
            logger.debug("[DB] No books known yet, keeping every cached contact")
            return 0
        try:
            with self.lock:
                c = self.conn_contacts.cursor()
                c.execute("SELECT DISTINCT source_uid FROM contacts")
                gone = [row[0] for row in c.fetchall()
                        if row[0] and row[0] not in known_source_uids]
                if not gone:
                    return 0
                placeholders = ",".join("?" * len(gone))
                c.execute(f"DELETE FROM contacts WHERE source_uid IN ({placeholders})", gone)
                dropped = c.rowcount
                self.conn_contacts.commit()
            logger.info(f"[DB] Dropped {dropped} cached contacts of books that are gone: {gone}")
            GLib.idle_add(self.emit, "contacts-updated")
            return dropped
        except Exception as e:
            logger.error(f"[DB] Vanished book cleanup failed: {e}")
            return 0

    def sync_deleted_contacts(self, source_uid, active_uids_list):
        if self.refuse_write("sync_deleted_contacts"):
            return False
        try:
            if not active_uids_list:
                with self.lock:
                    c = self.conn_contacts.cursor()

                    c.execute("SELECT phones FROM contacts WHERE source_uid=?", (source_uid,))
                    for row in c.fetchall():
                        try:
                            phones_json = json.loads(row[0])
                            for p in phones_json:
                                norm = normalize_number(p[0])
                                if norm and self.gsettings_mgr:
                                    self.gsettings_mgr.remove_from_special_lists(norm)
                        except json.JSONDecodeError as e:
                            logger.error(f"[DB] Failed to decode phones json during sync: {e}")
                        except Exception as e:
                            logger.error(f"[DB] Error removing stale contacts: {e}")

                    c.execute("DELETE FROM contacts WHERE source_uid=?", (source_uid,))
                    self.conn_contacts.commit()
                GLib.idle_add(self.emit, "contacts-updated")
                return True

            with self.lock:
                c = self.conn_contacts.cursor()
                c.execute("SELECT uid FROM contacts WHERE source_uid=?", (source_uid,))
                local_uids = {r[0] for r in c.fetchall()}

                active_set = set(active_uids_list)
                to_delete = list(local_uids - active_set)

                if to_delete:
                    batch_size = SQLITE_MAX_BATCH_VARIABLES
                    for i in range(0, len(to_delete), batch_size):
                        batch = to_delete[i:i + batch_size]
                        placeholders = ",".join("?" * len(batch))

                        c.execute(f"SELECT phones FROM contacts WHERE uid IN ({placeholders})", batch)
                        for row in c.fetchall():
                            try:
                                phones_json = json.loads(row[0])
                                for p in phones_json:
                                    norm = normalize_number(p[0])
                                    if norm and self.gsettings_mgr:
                                        self.gsettings_mgr.remove_from_special_lists(norm)
                            except json.JSONDecodeError as e:
                                logger.error(f"[DB] Failed to decode phones json during clear: {e}")
                            except Exception as e:
                                logger.error(f"[DB] Error removing from special lists: {e}")

                        c.execute(f"DELETE FROM contacts WHERE uid IN ({placeholders})", batch)
                    self.conn_contacts.commit()
                    logger.info(f"[DB] Synced: Removed {len(to_delete)} stale contacts for source {source_uid}")

            GLib.idle_add(self.emit, "contacts-updated")
            return True
        except Exception as e:
            logger.error(f"[DB] Sync Deleted Contacts Error: {e}")
            return False
