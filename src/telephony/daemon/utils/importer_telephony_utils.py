# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Furi Labs
#
# Authors:
# Bardia Moshiri <bardia@furilabs.com>
# Alaraajavamma <aki@urheiluaki.fi>

from collections import Counter
from gettext import gettext as _
from urllib.parse import quote

import json
import os
import shutil
import sqlite3
import tempfile
import zipfile

from telephony.shared.utils.log_utils import logger

from telephony.daemon.utils.importer_local_utils import copy_attachments
from telephony.shared.utils.attachment_entry_utils import attachment_file
from telephony.shared.constants import NEVER_HAPPENED, SETTLED_ON_ARRIVAL

MESSAGE_COLUMNS = ("remote_number", "direction", "body", "status", "timestamp",
                   "type", "subject", "attachments", "sender")
CALL_COLUMNS = ("number", "name", "direction", "duration", "timestamp",
                "anonymous", "multiparty", "transferred", "disconnect_reason")



def table_names(connection):
    cursor = connection.cursor()
    cursor.execute("SELECT name FROM sqlite_master WHERE type='table'")
    return {row[0] for row in cursor.fetchall()}


def present_columns(connection, table, wanted):
    cursor = connection.cursor()
    cursor.execute(f"PRAGMA table_info({table})")
    have = {row[1] for row in cursor.fetchall()}
    return [column for column in wanted if column in have]


def is_inside(path, folder):
    held = os.path.realpath(folder)
    try:
        return os.path.commonpath([os.path.realpath(path), held]) == held
    except ValueError:
        return False


def attachment_files(raw, source_dir, own_attachments):
    """An export is written by another phone, so a path in it is only followed into our own attachments folder."""
    try:
        stored = json.loads(raw) if raw else []
    except Exception as e:
        logger.warning(f"[Importer] Unreadable attachment list: {e}")
        return []

    if not isinstance(stored, list):
        logger.warning(f"[Importer] Attachment list is not a list, skipping: {raw!r}")
        return []

    found = []
    for entry in stored:
        path = attachment_file(entry)
        if not path:
            continue
        beside = os.path.join(source_dir, "attachments", os.path.basename(path))
        if os.path.isfile(beside):
            found.append(beside)
        elif os.path.isabs(path) and os.path.isfile(path) and is_inside(path, own_attachments):
            found.append(path)
        elif os.path.isabs(path):
            logger.warning(f"[Importer] Export names a file that is not its own, skipping: {path}")
    return found


def file_prefix(number):
    kept = "".join(c if c.isalnum() or c in "+-" else "_" for c in str(number))
    return f"telephony_{kept}"


def import_telephony_messages(db_manager, connection, source_dir):
    """Numbers are compared exactly as written: normalising one side and not the other makes every row look new."""
    columns = present_columns(connection, "messages", MESSAGE_COLUMNS)
    if "remote_number" not in columns or "timestamp" not in columns:
        return False, _("Source database not found.")

    own_attachments = os.path.join(db_manager.get_data_dir(), "attachments")

    cursor = connection.cursor()
    cursor.execute(f"SELECT {', '.join(columns)} FROM messages ORDER BY timestamp")
    rows = [dict(zip(columns, row)) for row in cursor.fetchall()]

    with db_manager.lock:
        existing = db_manager.conn_messages.cursor()
        existing.execute("SELECT remote_number, body, timestamp, direction FROM messages")
        held = Counter((r[0], r[1], r[2], r[3]) for r in existing.fetchall())

    to_insert = []
    for row in rows:
        number = str(row.get("remote_number") or "").strip()
        timestamp = row.get("timestamp")
        if not number or not timestamp:
            continue

        status = row.get("status") or "read"
        if status in NEVER_HAPPENED:
            continue
        status = SETTLED_ON_ARRIVAL.get(status, status)

        body = row.get("body") or ""
        direction = row.get("direction") or "incoming"
        signature = (number, body, timestamp, direction)
        if held[signature]:
            held[signature] -= 1
            continue

        found = attachment_files(row.get("attachments"), source_dir, own_attachments)
        attachments = copy_attachments(db_manager, found, file_prefix(number))

        to_insert.append((number, direction, body, status,
                          timestamp, row.get("type") or "sms", row.get("subject"),
                          json.dumps(attachments) if attachments else "[]",
                          row.get("sender") or ("Me" if direction == "outgoing" else number)))

    if to_insert:
        with db_manager.lock:
            target = db_manager.conn_messages.cursor()
            target.executemany('''INSERT INTO messages
                               (remote_number, direction, body, status, timestamp,
                                type, subject, attachments, sender)
                               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)''', to_insert)
            db_manager.conn_messages.commit()

    import_group_names(db_manager, connection)
    return True, _("Imported {count} messages.").format(count=len(to_insert))


def import_group_names(db_manager, connection):
    if "group_names" not in table_names(connection):
        return

    try:
        cursor = connection.cursor()
        cursor.execute("SELECT id, name FROM group_names")
        names = cursor.fetchall()
        if not names:
            return

        with db_manager.lock:
            target = db_manager.conn_messages.cursor()
            target.executemany("INSERT OR IGNORE INTO group_names (id, name) VALUES (?, ?)",
                               names)
            db_manager.conn_messages.commit()
    except Exception as e:
        logger.warning(f"[Importer] Group names not carried over: {e}")


def import_telephony_calls(db_manager, connection):
    columns = present_columns(connection, "history", CALL_COLUMNS)
    if "number" not in columns or "timestamp" not in columns:
        return False, _("Source database not found.")

    cursor = connection.cursor()
    cursor.execute(f"SELECT {', '.join(columns)} FROM history ORDER BY timestamp")
    rows = [dict(zip(columns, row)) for row in cursor.fetchall()]

    with db_manager.lock:
        existing = db_manager.conn_calls.cursor()
        existing.execute("SELECT number, timestamp, duration, direction FROM history")
        held = Counter((r[0], r[1], r[2], r[3]) for r in existing.fetchall())

    to_insert = []
    for row in rows:
        number = str(row.get("number") or "").strip()
        timestamp = row.get("timestamp")
        if not number or not timestamp:
            continue

        duration = row.get("duration") or 0
        direction = row.get("direction") or "incoming"
        signature = (number, timestamp, duration, direction)
        if held[signature]:
            held[signature] -= 1
            continue

        name = row.get("name")
        if not name and db_manager.eds:
            name = db_manager.eds.get_contact_name(number)

        to_insert.append((number, name or "Unknown", direction, duration, timestamp,
                          row.get("anonymous") or 0, row.get("multiparty") or 0,
                          row.get("transferred") or 0, row.get("disconnect_reason")))

    if to_insert:
        with db_manager.lock:
            target = db_manager.conn_calls.cursor()
            target.executemany('''INSERT INTO history
                               (number, name, direction, duration, timestamp,
                                anonymous, multiparty, transferred, disconnect_reason)
                               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)''', to_insert)
            db_manager.conn_calls.commit()

    return True, _("Imported {count} calls.").format(count=len(to_insert))


def stays_inside(member):
    if member.startswith("/") or member.startswith("\\"):
        return False
    return ".." not in member.replace("\\", "/").split("/")


def unpack_bundle(file_path):
    work = tempfile.mkdtemp(prefix="telephony-import-")
    try:
        with zipfile.ZipFile(file_path) as bundle:
            for member in bundle.namelist():
                if not stays_inside(member):
                    logger.warning(f"[Importer] Refusing bundle entry {member}")
                    continue
                bundle.extract(member, work)
    except Exception:
        shutil.rmtree(work, ignore_errors=True)
        raise

    for name in sorted(os.listdir(work)):
        if name.endswith(".db"):
            return work, os.path.join(work, name)
    return work, None


def import_telephony_export(db_manager, file_path):
    if not file_path or not os.path.exists(file_path):
        return False, _("File not found.")

    work = None
    connection = None
    try:
        if zipfile.is_zipfile(file_path):
            try:
                work, inner = unpack_bundle(file_path)
            except Exception as e:
                logger.error(f"[Importer] Unreadable export bundle: {e}")
                return False, _("Source database not found.")

            if inner is None:
                return False, _("Source database not found.")
            file_path = inner

        connection = sqlite3.connect(f"file:{quote(file_path)}?mode=ro", uri=True)
        tables = table_names(connection)
        source_dir = os.path.dirname(os.path.abspath(file_path))

        if "messages" in tables:
            return import_telephony_messages(db_manager, connection, source_dir)
        if "history" in tables:
            return import_telephony_calls(db_manager, connection)

        return False, _("Source database not found.")
    except sqlite3.DatabaseError as e:
        logger.error(f"[Importer] Not a Telephony export: {e}")
        return False, _("Source database not found.")
    except Exception as e:
        logger.error(f"[Importer] Telephony import failed: {e}")
        return False, str(e)
    finally:
        if connection is not None:
            connection.close()
        if work:
            shutil.rmtree(work, ignore_errors=True)
