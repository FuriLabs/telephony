# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Furi Labs
#
# Authors:
# Bardia Moshiri <bardia@furilabs.com>
# Alaraajavamma <aki@urheiluaki.fi>

import mimetypes
import base64
import time
from gettext import gettext as _

from collections import Counter
import json
import os
import xml.etree.ElementTree as ET

from telephony.shared.utils.log_utils import logger

from telephony.daemon.utils.importer_core_utils import get_xml_value, parse_generic_timestamp
from telephony.shared.utils.phone_utils import normalize_number


def import_android_sms(db_manager, file_path):
    if not os.path.exists(file_path):
        return False, _("File not found.")

    try:
        tree = ET.parse(file_path)
        root = tree.getroot()

        to_insert = []
        with db_manager.lock:
            db_c = db_manager.conn_messages.cursor()
            db_c.execute("SELECT remote_number, body, timestamp, direction FROM messages")
            existing_messages = Counter((r[0], r[1], r[2], r[3]) for r in db_c.fetchall())

        local_att_dir = os.path.join(db_manager.get_data_dir(), "attachments")
        os.makedirs(local_att_dir, exist_ok=True)

        count = 0
        unreadable = 0
        already_here = 0
        held = root.findall("sms") + root.findall("mms")
        considered = len(held)
        for msg in held:
            try:
                phone = get_xml_value(msg, ["address", "number", "contact", "target", "phone"])
                if not phone:
                    continue

                norm_number = normalize_number(str(phone), permissive=True)
                msg_type = get_xml_value(msg, ["type", "msg_box", "direction"])
                dir_str = "incoming" if msg_type in ("1", "incoming", 1) else "outgoing"

                body = get_xml_value(msg, ["body", "text", "content", "message", "msg"], "")

                if msg.tag == "mms":
                    parts = msg.find("parts")
                    if parts is not None:
                        for part in parts.findall("part"):
                            ct = part.get("ct", "")
                            if ct == "text/plain":
                                body += part.get("text", "")

                ts = get_xml_value(msg, ["date", "time", "timestamp", "created"])
                time_str = parse_generic_timestamp(ts)

                if not norm_number or not dir_str or not time_str:
                    logger.warning("[Importer] Skipping android message: missing required details")
                    if not time_str:
                        unreadable += 1
                    continue

                sig = (norm_number, str(body), time_str, dir_str)
                if existing_messages[sig]:
                    existing_messages[sig] -= 1
                    already_here += 1
                    continue

                attachments_json = "[]"
                db_msg_type = "sms"

                if msg.tag == "mms":
                    parts = msg.find("parts")
                    if parts is not None:
                        local_atts = []
                        for part in parts.findall("part"):
                            ct = part.get("ct", "")
                            if part.get("data") and ct and ct != "application/smil" and ct != "text/plain":
                                try:
                                    b64_data = part.get("data")
                                    decoded = base64.b64decode(b64_data)

                                    ext = mimetypes.guess_extension(ct) or ".bin"
                                    filename = f"android_mms_{int(time.time() * 1000)}_{count}{ext}"
                                    dest_path = os.path.join(local_att_dir, filename)

                                    with open(dest_path, "wb") as f:
                                        f.write(decoded)

                                    local_atts.append(dest_path)
                                except Exception as e:
                                    logger.warning(f"[Importer] Failed to decode MMS part: {e}")

                        if local_atts:
                            attachments_json = json.dumps(local_atts)
                            db_msg_type = "mms"

                sender = "Me" if dir_str == "outgoing" else norm_number
                to_insert.append((norm_number, dir_str, str(body), "read", time_str, db_msg_type, attachments_json, sender))

                count += 1
            except Exception as e:
                logger.warning(f"[Importer] Error processing Android SMS row: {e}")
                continue

        if to_insert:
            to_insert.sort(key=lambda x: x[4])

            with db_manager.lock:
                db_c = db_manager.conn_messages.cursor()
                db_c.executemany('''INSERT INTO messages
                                (remote_number, direction, body, status, timestamp, type, attachments, sender)
                                VALUES (?, ?, ?, ?, ?, ?, ?, ?)''', to_insert)
                db_manager.conn_messages.commit()
            count = len(to_insert)

        if unreadable and unreadable == considered:
            logger.error("[Importer] No android message carried a readable time")
            return False, _("Import failed.")

        return True, _("Imported {count} messages from Android backup.").format(count=count)
    except Exception as e:
        logger.error(f"[Importer] Error importing Android SMS: {e}")
        return False, str(e)


def import_android_calls(db_manager, file_path):
    if not os.path.exists(file_path):
        return False, _("File not found.")

    try:
        tree = ET.parse(file_path)
        root = tree.getroot()

        to_insert = []
        with db_manager.lock:
            db_c = db_manager.conn_calls.cursor()
            db_c.execute("SELECT number, timestamp, duration, direction FROM history")
            existing_calls = Counter((r[0], r[1], r[2], r[3]) for r in db_c.fetchall())

        count = 0
        unreadable = 0
        already_here = 0
        held = root.findall("call")
        considered = len(held)
        for call in held:
            try:
                phone = get_xml_value(call, ["number", "address", "phone", "contact", "target"])
                if not phone:
                    continue

                call_type = get_xml_value(call, ["type", "direction", "inbound"])
                if call_type == "1":
                    dir_str = "incoming"
                elif call_type == "2":
                    dir_str = "outgoing"
                elif call_type == "3":
                    dir_str = "missed"
                elif call_type == "5":
                    dir_str = "rejected"
                else:
                    dir_str = "incoming"

                duration_str = get_xml_value(call, ["duration", "length"], "0")
                duration = int(duration_str) if str(duration_str).isdigit() else 0

                ts = get_xml_value(call, ["date", "time", "timestamp", "start"])
                time_str = parse_generic_timestamp(ts)

                norm_number = normalize_number(str(phone))
                if not norm_number or not time_str:
                    logger.warning("[Importer] Skipping android call: missing required details")
                    if not time_str:
                        unreadable += 1
                    continue

                sig = (norm_number, time_str, duration, dir_str)
                if existing_calls[sig]:
                    existing_calls[sig] -= 1
                    already_here += 1
                    continue

                real_name = "Unknown"
                if db_manager.eds:
                    real_name = db_manager.eds.get_contact_name(norm_number) or call.get("contact_name") or "Unknown"

                to_insert.append((norm_number, real_name, dir_str, duration, time_str))
                count += 1
            except Exception as e:
                logger.warning(f"[Importer] Error processing Android Calls row: {e}")
                continue

        if to_insert:
            to_insert.sort(key=lambda x: x[4])

            with db_manager.lock:
                db_c = db_manager.conn_calls.cursor()
                db_c.executemany("INSERT INTO history (number, name, direction, duration, timestamp) VALUES (?, ?, ?, ?, ?)", to_insert)
                db_manager.conn_calls.commit()
            count = len(to_insert)

        if unreadable and unreadable == considered:
            logger.error("[Importer] No android call carried a readable time")
            return False, _("Import failed.")

        return True, _("Imported {count} calls from Android backup.").format(count=count)
    except Exception as e:
        logger.error(f"[Importer] Error importing Android Calls: {e}")
        return False, str(e)
