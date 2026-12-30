# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Furi Labs
#
# Authors:
# Bardia Moshiri <bardia@furilabs.com>
# Alaraajavamma <aki@urheiluaki.fi>

import json
from gi.repository import GLib, Gio
from telephony.cli.cli_utils import get_proxy, report

TRACKED_SMS_REPLY_TIMEOUT_MS = 30000


def cmd_sms(args):
    proxy = get_proxy()
    if args.tracked:
        res = proxy.call_sync("SendTrackedSms", GLib.Variant("(ss)", (args.number, args.text)),
                              Gio.DBusCallFlags.NONE, TRACKED_SMS_REPLY_TIMEOUT_MS, None)
        ok_message = f"SMS queued to {args.number}; the daemon tracks its delivery."
    else:
        res = proxy.call_sync("SendSms", GLib.Variant("(ss)", (args.number, args.text)),
                              Gio.DBusCallFlags.NONE, -1, None)
        ok_message = f"SMS sent to {args.number}."
    report(res.unpack()[0], ok_message, f"Failed to send SMS to {args.number}.")


def cmd_mms(args):
    proxy = get_proxy()
    atts = json.dumps(args.attachments) if args.attachments else "[]"
    res = proxy.call_sync("SendMms", GLib.Variant("(sss)", (args.number, args.text, atts)), Gio.DBusCallFlags.NONE, -1, None)
    report(res.unpack()[0], f"MMS sent to {args.number}.", f"Failed to send MMS to {args.number}.")


def cmd_schedule_sms(args):
    proxy = get_proxy()
    res = proxy.call_sync("ScheduleSms", GLib.Variant("(sss)", (args.number, args.text, args.scheduled_timestamp)), Gio.DBusCallFlags.NONE, -1, None)
    report(res.unpack()[0], f"SMS scheduled to {args.number} at {args.scheduled_timestamp}.",
           f"Failed to schedule SMS to {args.number}.")


def cmd_schedule_mms(args):
    proxy = get_proxy()
    atts = json.dumps(args.attachments) if args.attachments else "[]"
    res = proxy.call_sync("ScheduleMms", GLib.Variant("(ssss)", (args.number, args.text, atts, args.scheduled_timestamp)), Gio.DBusCallFlags.NONE, -1, None)
    report(res.unpack()[0], f"MMS scheduled to {args.number} at {args.scheduled_timestamp}.",
           f"Failed to schedule MMS to {args.number}.")


def cmd_set_group_name(args):
    proxy = get_proxy()
    res = proxy.call_sync("SetGroupName", GLib.Variant("(ss)", (args.recipients, args.new_name)), Gio.DBusCallFlags.NONE, -1, None)
    report(res.unpack()[0], f"Group name updated to {args.new_name}.", "Failed to update group name.")


def cmd_conversations(args):
    proxy = get_proxy()
    res = proxy.call_sync("GetConversations", GLib.Variant("(i)", (args.limit,)), Gio.DBusCallFlags.NONE, -1, None)
    data = json.loads(res.unpack()[0])
    for c in data:
        print(f"Num: {c.get("number")} | Unread: {c.get("unread_count")} | Last: {c.get("body")} | Time: {c.get("timestamp")}")
    print("(Hint: use '--limit N' to see more results, default is 10)")


def cmd_messages(args):
    proxy = get_proxy()
    res = proxy.call_sync("GetMessages", GLib.Variant("(si)", (args.number, args.limit)), Gio.DBusCallFlags.NONE, -1, None)
    data = json.loads(res.unpack()[0])
    for m in data:
        dir_str = "->" if m.get("direction") == "outgoing" else "<-"
        print(f"[{m.get("timestamp")}] {dir_str} {m.get("body")} ({m.get("status")})")
    print("(Hint: use '--limit N' to see more results, default is 10)")


def cmd_message_del(args):
    proxy = get_proxy()
    proxy.call_sync("DeleteMessage", GLib.Variant("(i)", (args.msg_id,)), Gio.DBusCallFlags.NONE, -1, None)
    print(f"Deleted message {args.msg_id}.")


def cmd_conversation_del(args):
    proxy = get_proxy()
    proxy.call_sync("DeleteConversation", GLib.Variant("(s)", (args.number,)), Gio.DBusCallFlags.NONE, -1, None)
    print(f"Deleted conversation {args.number}.")


def cmd_message_favorite(args):
    proxy = get_proxy()
    wanted = not args.remove
    res = proxy.call_sync("SetMessageFavorite", GLib.Variant("(ib)", (args.msg_id, wanted)),
                          Gio.DBusCallFlags.NONE, -1, None)
    if not res.unpack()[0]:
        print(f"No message {args.msg_id} to mark.")
        return
    print(f"{"Unmarked" if args.remove else "Marked"} message {args.msg_id}.")


def cmd_mark_read(args):
    proxy = get_proxy()
    proxy.call_sync("MarkThreadAsRead", GLib.Variant("(s)", (args.number,)), Gio.DBusCallFlags.NONE, -1, None)
    print(f"Marked conversation {args.number} as read.")


def cmd_missed_list(args):
    proxy = get_proxy()
    res = proxy.call_sync("GetMissedMessages", None, Gio.DBusCallFlags.NONE, -1, None)
    data = json.loads(res.unpack()[0])
    for m in data:
        print(f"ID: {m.get("id")} | Number: {m.get("number")} | Time: {m.get("timestamp")} | Body: {m.get("body")}")


def cmd_missed_send(args):
    proxy = get_proxy()
    proxy.call_sync("SendMissedMessage", GLib.Variant("(i)", (args.msg_id,)), Gio.DBusCallFlags.NONE, -1, None)
    print(f"Triggered sending for missed message {args.msg_id}.")


def setup_parsers(subparsers):
    p_sms = subparsers.add_parser("sms", help="Send an SMS")
    p_sms.add_argument("number", type=str, help="Recipient number")
    p_sms.add_argument("text", type=str, help="Message content")
    p_sms.add_argument("--tracked", action="store_true",
                       help="Follow the delivery report and record sent/failed on the message")
    p_sms.set_defaults(func=cmd_sms)

    p_mms = subparsers.add_parser("mms", help="Send an MMS")
    p_mms.add_argument("number", type=str, help="Recipient number(s), comma separated")
    p_mms.add_argument("text", type=str, help="Message content", nargs="?", default="")
    p_mms.add_argument("--attachments", type=str, nargs="+", help="Paths to file attachments")
    p_mms.set_defaults(func=cmd_mms)

    p_sched_sms = subparsers.add_parser("schedule-sms", help="Schedule an SMS")
    p_sched_sms.add_argument("number", type=str, help="Recipient number")
    p_sched_sms.add_argument("text", type=str, help="Message content")
    p_sched_sms.add_argument("scheduled_timestamp", type=str, help="Scheduled time (e.g. 'YYYY-MM-DD HH:MM')")
    p_sched_sms.set_defaults(func=cmd_schedule_sms)

    p_sched_mms = subparsers.add_parser("schedule-mms", help="Schedule an MMS")
    p_sched_mms.add_argument("number", type=str, help="Recipient number(s), comma separated")
    p_sched_mms.add_argument("text", type=str, help="Message content", nargs="?", default="")
    p_sched_mms.add_argument("scheduled_timestamp", type=str, help="Scheduled time (e.g. 'YYYY-MM-DD HH:MM')")
    p_sched_mms.add_argument("--attachments", type=str, nargs="+", help="Paths to file attachments")
    p_sched_mms.set_defaults(func=cmd_schedule_mms)

    p_sgn = subparsers.add_parser("set-group-name", help="Set custom name for a group chat")
    p_sgn.add_argument("recipients", type=str, help="Comma separated list of recipients or JSON array")
    p_sgn.add_argument("new_name", type=str, help="New group name")
    p_sgn.set_defaults(func=cmd_set_group_name)

    p_conv = subparsers.add_parser("conversations", help="List SMS conversations")
    p_conv.add_argument("--limit", type=int, default=10, help="Limit number of results")
    p_conv.set_defaults(func=cmd_conversations)

    p_msg = subparsers.add_parser("messages", help="List messages for a chat")
    p_msg.add_argument("number", type=str, help="Chat number")
    p_msg.add_argument("--limit", type=int, default=10, help="Limit number of results")
    p_msg.set_defaults(func=cmd_messages)

    p_mdel = subparsers.add_parser("message-del", help="Delete a specific message")
    p_mdel.add_argument("msg_id", type=int)
    p_mdel.set_defaults(func=cmd_message_del)

    p_cdel = subparsers.add_parser("conversation-del", help="Delete a conversation thread")
    p_cdel.add_argument("number", type=str)
    p_cdel.set_defaults(func=cmd_conversation_del)

    p_fav = subparsers.add_parser("message-favorite", help="Mark a message as a favorite")
    p_fav.add_argument("msg_id", type=int)
    p_fav.add_argument("--remove", action="store_true", help="Remove the mark instead")
    p_fav.set_defaults(func=cmd_message_favorite)

    p_markread = subparsers.add_parser("mark-read", help="Mark a conversation as read")
    p_markread.add_argument("number", type=str)
    p_markread.set_defaults(func=cmd_mark_read)

    p_mlist = subparsers.add_parser("missed-messages", help="List scheduled messages that were missed")
    p_mlist.set_defaults(func=cmd_missed_list)

    p_msend = subparsers.add_parser("missed-send", help="Send a missed scheduled message")
    p_msend.add_argument("msg_id", type=int)
    p_msend.set_defaults(func=cmd_missed_send)
