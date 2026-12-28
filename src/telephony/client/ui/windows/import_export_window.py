# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Furi Labs
#
# Authors:
# Bardia Moshiri <bardia@furilabs.com>
# Alaraajavamma <aki@urheiluaki.fi>

import json
import os
import tempfile
import shutil
from gi.repository import Gtk, Adw, GLib
from telephony.client.ui.widgets.common_widget import (present_sheet, on_sheet_closed,
                                                      sheet_navigation, book_subtitle)
from telephony.shared.utils.log_utils import logger
from gettext import gettext as _
from telephony.shared.utils.thread_utils import run_in_background
from telephony.client.ui.windows.import_wizard_window import ImportWizardWindow
from telephony.client.utils.exporter_android_utils import export_android_sms, export_android_calls
from telephony.client.utils.exporter_local_utils import (in_data_dir, export_linux_chatty,
                                                        export_linux_calls, export_linux_telephony,
                                                        relax_permissions)
from telephony.client.utils.ios_extractor_utils import IOSBackupExtractor


FLOW_SHEET_HEIGHT = 560


class ImportExportDialog:

    def __init__(self, app_window, nav_view=None):
        self.app_window = app_window
        self.db = app_window.db
        self.eds = app_window.eds
        self.nav_view = nav_view
        self.mode_calls = bool(app_window.show_calls_mode)
        self.mode_messages = bool(app_window.show_messages_mode)
        self.mode_contacts = bool(app_window.show_contacts_mode)

    def on_flow_closed(self, _dialog):
        self.nav_view = None

    def push_page(self, page):
        page.set_focusable(True)
        self.nav_view.push(page)

    def show_choices(self, title, entries, description=None):
        view = Adw.ToolbarView()
        view.add_top_bar(Adw.HeaderBar(show_end_title_buttons=False))
        page_content = Adw.PreferencesPage()
        group = Adw.PreferencesGroup()
        if description:
            group.set_description(GLib.markup_escape_text(description))
        for label, callback, subtitle in entries:
            row = Adw.ActionRow(title=label, activatable=True)
            if subtitle:
                row.set_subtitle(subtitle)
            row.add_suffix(Gtk.Image.new_from_icon_name("go-next-symbolic"))
            row.connect("activated", lambda r, cb=callback: GLib.idle_add(lambda: cb() or False))
            group.add(row)
        page_content.add(group)
        view.set_content(page_content)

        page = Adw.NavigationPage(title=title)
        page.set_child(view)
        self.push_page(page)

    def present(self):
        showing = sheet_navigation(self.app_window.sheet_host.get_sheet())
        if self.nav_view is not None and self.nav_view is not showing:
            self.nav_view = None

        if self.nav_view is None:
            self.nav_view = Adw.NavigationView()
            self.nav_view.set_size_request(-1, FLOW_SHEET_HEIGHT)
            present_sheet(self.app_window, self.nav_view)
            on_sheet_closed(self.app_window, lambda: self.on_flow_closed(None))

        rows = []
        if self.mode_contacts:
            rows.append((_("Import Contacts from vCard"), self.on_import_clicked, None))
            rows.append((_("Export Contacts to vCard"), self.on_export_all_clicked, None))
            rows.append((_("Import Contacts from SIM card"), self.ask_import_sim, None))
        if self.mode_messages:
            rows.append((_("Import From local Chatty"), self.ask_import_chatty, None))
        if self.mode_calls:
            rows.append((_("Import From local Calls"), self.ask_import_local_calls, None))
        if self.mode_calls or self.mode_messages:
            rows.append((_("Import From Telephony"), self.ask_import_telephony, None))
            rows.append((_("Import From Android"), self.ask_import_android, None))
            rows.append((_("Import From iOS"), self.ask_import_ios, None))
            if self.mode_calls and self.mode_messages:
                export_title = _("Export Calls or Messages")
            elif self.mode_calls:
                export_title = _("Export Call History")
            else:
                export_title = _("Export Messages")
            rows.append((export_title, self.ask_export_data, None))
        rows.append((_("Export Blocklist"), self.on_export_blocklist, None))
        rows.append((_("Import Blocklist"), self.on_import_blocklist, None))
        self.show_choices(_("Import and Export"), rows)

    def on_export_blocklist(self):
        dialog = Gtk.FileChooserNative(title=_("Export File"), transient_for=self.app_window,
                                       action=Gtk.FileChooserAction.SAVE)
        dialog.set_current_name("blocklist.json")

        def on_resp(d, r):
            if r == Gtk.ResponseType.ACCEPT:
                f = d.get_file()
                path = f.get_path() if f else None
                if not path:
                    self.app_window.notify_error(_("Export failed."))
                    GLib.idle_add(lambda: d.destroy() or False)
                    return

                if in_data_dir(path, self.db.get_data_dir()):
                    self.app_window.notify_error(
                        _("That folder holds the live databases. Choose another place for the export."))
                    GLib.idle_add(lambda: d.destroy() or False)
                    return

                def task():
                    entries = self.db.get_blocked_numbers()
                    for entry in entries:
                        entry.pop("id", None)
                    with open(path, "w") as handle:
                        json.dump(entries, handle, indent=2)
                    return len(entries)

                run_in_background(task, on_complete=lambda n: self.app_window.notify_success(
                    _("Exported {count} entries.").format(count=n)),
                    on_error=lambda e: self.app_window.notify_error(_("Export failed.")))
            GLib.idle_add(lambda: d.destroy() or False)

        dialog.connect("response", on_resp)
        dialog.show()

    def on_import_blocklist(self):
        dialog = Gtk.FileChooserNative(title=_("Select File"), transient_for=self.app_window,
                                       action=Gtk.FileChooserAction.OPEN)

        def on_resp(d, r):
            if r == Gtk.ResponseType.ACCEPT:
                path = d.get_file().get_path()

                def task():
                    with open(path) as handle:
                        payload = handle.read()
                    json.loads(payload)
                    return self.app_window.daemon.import_blocklist(payload)

                def done(result):
                    added, updated = result
                    self.app_window.notify_success(
                        _("Imported: {added} added, {updated} widened.").format(
                            added=added, updated=updated))

                run_in_background(task, on_complete=done,
                                  on_error=lambda e: self.app_window.notify_error(_("Import failed.")))
            GLib.idle_add(lambda: d.destroy() or False)

        dialog.connect("response", on_resp)
        dialog.show()

    def ask_import_sim(self):
        self.prompt_target_book(self.import_sim_to)

    def import_sim_to(self, source_uid):
        self.app_window.notify_loading(_("Importing contacts from SIM..."))

        def done(reply):
            self.app_window.hide_loading()
            if reply is None:
                self.app_window.notify_error(_("SIM Import failed: {e}").format(e="no reply"))
                return
            count, message = reply
            if count < 0:
                self.app_window.notify_error(_("SIM Import failed: {e}").format(e=message))
                return
            if count == 0:
                self.app_window.notify_error(_("No contacts found on SIM card."))
                return
            self.app_window.notify_success(_("Imported {count} contacts from SIM.").format(count=count))
            self.eds.reload()

        self.app_window.daemon.import_sim_contacts(source_uid, done)

    def ask_import_telephony(self):
        rows = []
        if self.mode_messages:
            rows.append((_("Select SMS/MMS file"),
                         lambda: self.choose_telephony_file(_("Messages (SMS/MMS)"), ("*.zip", "*.db")), None))
        if self.mode_calls:
            rows.append((_("Select Call history file"),
                         lambda: self.choose_telephony_file(_("Call History"), ("*.db",)), None))
        where = _("On the other phone open Telephony, then Settings, then Import and"
                  " Export, then the row beginning with Export, then Telephony. Copy the"
                  " file it saves onto this phone and pick it below.")
        self.show_choices(_("Import From Telephony"), rows, description=where)

    def choose_telephony_file(self, filter_name, patterns):
        dialog = Gtk.FileChooserNative(title=_("Select File"), transient_for=self.app_window,
                                       action=Gtk.FileChooserAction.OPEN)
        filter_ext = Gtk.FileFilter()
        filter_ext.set_name(filter_name)
        for pattern in patterns:
            filter_ext.add_pattern(pattern)
        dialog.add_filter(filter_ext)

        def on_resp(d, r):
            if r == Gtk.ResponseType.ACCEPT:
                path = d.get_file().get_path()
                self.app_window.notify_loading(_("Importing..."))
                self.app_window.daemon.import_telephony(path, self.on_import_done)
            GLib.idle_add(lambda: d.destroy() or False)

        dialog.connect("response", on_resp)
        dialog.show()

    def ask_import_chatty(self):
        def on_wizard_done(db_path, mms_path):
            if db_path is False:
                return
            self.app_window.notify_loading(_("Importing Chatty..."))

            self.app_window.daemon.import_chatty(db_path, mms_path, self.on_import_done)

        self.push_page(ImportWizardWindow(self.app_window, "chatty", on_wizard_done))

    def ask_import_local_calls(self):
        def on_wizard_done(db_path, mms_path):
            if db_path is False:
                return
            self.app_window.notify_loading(_("Importing Calls..."))

            self.app_window.daemon.import_local_calls(db_path, self.on_import_done)

        self.push_page(ImportWizardWindow(self.app_window, "calls", on_wizard_done))

    def ask_import_android(self):
        rows = []
        if self.mode_messages:
            rows.append((_("Select SMS/MMS file"), lambda: self.open_file_chooser("android_sms"), None))
        if self.mode_calls:
            rows.append((_("Select Call history file"), lambda: self.open_file_chooser("android_calls"), None))
        if self.mode_calls and not self.mode_messages:
            where = _("On the Android phone, install SMS Backup & Restore by SyncTech and"
                      " let it save a backup. Copy the call history XML onto this phone,"
                      " then pick it below.")
        elif self.mode_messages and not self.mode_calls:
            where = _("On the Android phone, install SMS Backup & Restore by SyncTech and"
                      " let it save a backup. Copy the messages XML onto this phone, then"
                      " pick it below.")
        else:
            where = _("On the Android phone, install SMS Backup & Restore by SyncTech and let"
                      " it save a backup. It saves one XML file for messages and another one"
                      " for call history. Copy the one you need onto this phone, then pick it below.")
        self.show_choices(_("Import From Android"), rows, description=where)

    def ask_import_ios(self):
        rows = [(_("Direct USB Import (Recommended)"), self.start_ios_usb_import, None)]
        if self.mode_messages:
            rows.append((_("Select SMS/MMS file"), lambda: self.open_file_chooser("ios_sms"), None))
        if self.mode_calls:
            rows.append((_("Select Call history file"), lambda: self.open_file_chooser("ios_calls"), None))
        if self.mode_calls and not self.mode_messages:
            where = _("Direct USB Import is easiest: connect the iPhone and unlock it."
                      " Picking a file instead needs the call history taken out of an"
                      " unencrypted Finder or iTunes backup, where the files have"
                      " scrambled names.")
        else:
            where = _("Direct USB Import brings the pictures too; picking a file brings text"
                      " only. Inside a Finder or iTunes backup the files have scrambled"
                      " names, so pull them out with a backup extractor first, and do not"
                      " encrypt the backup.")
        self.show_choices(_("Import From iOS"), rows, description=where)

    def start_ios_usb_import(self):
        run_in_background(IOSBackupExtractor.check_connection, on_complete=self.on_ios_connection_checked)

    def on_ios_connection_checked(self, result):
        connected, trusted, _detail = result if result else (False, False, "")
        if not connected:
            self.app_window.notify_error(_("No iOS device detected. Please connect your iPhone via USB."))
            return
        if not trusted:
            self.app_window.notify_error(_("Device not trusted. Please unlock your iPhone and tap 'Trust'."))
            return

        self.app_window.notify_loading(_("Extracting backup from iPhone... This may take a long time!"))

        def task():
            tmp_dir = tempfile.mkdtemp(prefix="ios_backup_")
            try:
                success, error = IOSBackupExtractor.run_backup(tmp_dir)
                if not success:
                    GLib.idle_add(self.app_window.hide_loading)
                    GLib.idle_add(lambda err=error: self.app_window.notify_error(_("USB Backup failed: {e}").format(e=err)))
                    return

                sms_path, calls_path, manifest_path = IOSBackupExtractor.find_databases(tmp_dir)

                messages_ok = False
                calls_ok = False
                messages_msg = _("No SMS database found in backup.")
                calls_msg = _("No Call History database found in backup.")

                if sms_path and os.path.exists(sms_path):
                    GLib.idle_add(lambda: self.app_window.notify_loading(_("Importing iPhone SMS...")))
                    messages_ok, messages_msg = self.app_window.daemon.import_ios_sms(sms_path, manifest_path, tmp_dir)

                if calls_path and os.path.exists(calls_path):
                    GLib.idle_add(lambda: self.app_window.notify_loading(_("Importing iPhone Calls...")))
                    calls_ok, calls_msg = self.app_window.daemon.import_ios_calls(calls_path)

                GLib.idle_add(self.app_window.hide_loading)
                told = f"{messages_msg}\n{calls_msg}"
                if messages_ok or calls_ok:
                    GLib.idle_add(lambda msg=told: self.app_window.notify_success(msg))
                else:
                    GLib.idle_add(lambda msg=told: self.app_window.notify_error(msg))

            except Exception as e:
                logger.error(f"[IOS Import] Exception: {e}")
                GLib.idle_add(self.app_window.hide_loading)
                GLib.idle_add(lambda err=e: self.app_window.notify_error(_("Error during iOS import: {e}").format(e=err)))
            finally:
                shutil.rmtree(tmp_dir, ignore_errors=True)

        run_in_background(task)

    def open_file_chooser(self, file_type):
        action = Gtk.FileChooserAction.OPEN
        dialog = Gtk.FileChooserNative(title=_("Select File"), transient_for=self.app_window, action=action)
        if "xml" in file_type or "android" in file_type:
            filter_ext = Gtk.FileFilter()
            filter_ext.set_name(_("XML Files"))
            filter_ext.add_pattern("*.xml")
            dialog.add_filter(filter_ext)

        def on_resp(d, r):
            if r == Gtk.ResponseType.ACCEPT:
                f = d.get_file()
                self.run_import_task(file_type, f.get_path())
            GLib.idle_add(lambda: d.destroy() or False)

        dialog.connect("response", on_resp)
        dialog.show()

    def run_import_task(self, import_type, file_path):
        self.app_window.notify_loading(_("Importing..."))

        def task():
            success = False
            msg = ""
            if import_type == "android_sms":
                success, msg = self.app_window.daemon.import_android_sms(file_path)
            elif import_type == "android_calls":
                success, msg = self.app_window.daemon.import_android_calls(file_path)
            elif import_type == "ios_sms":
                success, msg = self.app_window.daemon.import_ios_sms(file_path)
            elif import_type == "ios_calls":
                success, msg = self.app_window.daemon.import_ios_calls(file_path)

            GLib.idle_add(self.app_window.hide_loading)
            if success:
                GLib.idle_add(lambda: self.app_window.notify_success(msg))

            else:
                GLib.idle_add(lambda: self.app_window.notify_error(msg))

        run_in_background(task)

    def on_import_done(self, result):
        self.app_window.hide_loading()
        success, msg = result if result else (False, "")
        if success:
            self.app_window.notify_success(msg)
        else:
            self.app_window.notify_error(msg)

    def ask_export_data(self):
        self.show_choices(_("Export Data"), [
            (_("Linux - Chatty/Calls"), lambda: self.show_export_type_chooser("linux_chatty_calls"), None),
            (_("Linux - Telephony"), lambda: self.show_export_type_chooser("linux_telephony"), None),
            (_("Android"), lambda: self.show_export_type_chooser("android"), None),
            (_("iOS"), lambda: self.show_export_type_chooser("ios"), None),
        ])

    def show_export_type_chooser(self, dest_format):
        description = None
        if dest_format == "ios":
            description = _("Note: This export uses the Android format. When importing this file onto an iOS device, please use the \"Import From Android\" option.")

        rows = []
        if self.mode_messages:
            rows.append((_("Messages (SMS/MMS)"), lambda: self.open_export_file_chooser(dest_format, "sms"), None))
        if self.mode_calls:
            rows.append((_("Call History"), lambda: self.open_export_file_chooser(dest_format, "calls"), None))
        if len(rows) == 1:
            rows[0][1]()
            return
        names = {
            "linux_chatty_calls": _("Linux - Chatty/Calls"),
            "linux_telephony": _("Linux - Telephony"),
            "android": _("Android"),
            "ios": _("iOS"),
        }
        self.show_choices(_("Export to {fmt}").format(fmt=names.get(dest_format, dest_format)),
                          rows, description=description)

    def open_export_file_chooser(self, dest_format, export_type):
        dialog = Gtk.FileChooserNative(title=_("Export File"), transient_for=self.app_window, action=Gtk.FileChooserAction.SAVE)

        default_name = f"export_{export_type}"
        if dest_format == "android":
            default_name += ".xml"
        elif dest_format == "linux_telephony":
            default_name += ".zip" if export_type == "sms" else ".db"
        elif dest_format == "linux_chatty_calls":
            default_name += ".db"
        elif dest_format == "ios":
            default_name += ".db"
        else:
            default_name += ".bak"

        dialog.set_current_name(default_name)

        def on_resp(d, r):
            if r == Gtk.ResponseType.ACCEPT:
                f = d.get_file()
                self.run_export_task(dest_format, export_type, f.get_path() if f else None)
            GLib.idle_add(lambda: d.destroy() or False)

        dialog.connect("response", on_resp)
        dialog.show()

    def run_export_task(self, dest_format, export_type, file_path):
        if not file_path:
            self.app_window.notify_error(_("Export failed."))
            return

        if in_data_dir(file_path, self.db.get_data_dir()):
            self.app_window.notify_error(
                _("That folder holds the live databases. Choose another place for the export."))
            return

        self.app_window.notify_loading(_("Exporting..."))

        def task():
            success = False
            msg = ""

            if dest_format == "android":
                if export_type == "sms":
                    success, msg = export_android_sms(self.db, file_path)
                else:
                    success, msg = export_android_calls(self.db, file_path)
            elif dest_format == "linux_chatty_calls":
                if export_type == "sms":
                    success, msg = export_linux_chatty(self.db, file_path)
                else:
                    success, msg = export_linux_calls(self.db, file_path)
            elif dest_format == "linux_telephony":
                success, msg = export_linux_telephony(self.db, file_path, is_messages=(export_type == "sms"))
            elif dest_format == "ios":
                if export_type == "sms":
                    success, msg = export_android_sms(self.db, file_path)
                else:
                    success, msg = export_android_calls(self.db, file_path)

            GLib.idle_add(self.app_window.hide_loading)
            if success:
                GLib.idle_add(lambda: self.app_window.notify_success(msg))
            else:
                GLib.idle_add(lambda: self.app_window.notify_error(msg))

        run_in_background(task)

    def on_import_clicked(self, btn=None):
        dialog = Gtk.FileChooserNative(title=_("Import VCard"), transient_for=self.app_window, action=Gtk.FileChooserAction.OPEN)
        filter_vcf = Gtk.FileFilter()
        filter_vcf.set_name(_("VCard Files"))
        filter_vcf.add_pattern("*.vcf")
        dialog.add_filter(filter_vcf)
        dialog.connect("response", self.on_import_response)
        dialog.show()

    def on_import_response(self, dialog, response):
        if response == Gtk.ResponseType.ACCEPT:
            f = dialog.get_file()
            self.prompt_import_source(f.get_path())
        GLib.idle_add(lambda: dialog.destroy() or False)

    def prompt_import_source(self, path):
        self.prompt_target_book(lambda uid: self.start_import(path, uid))

    def prompt_target_book(self, on_chosen):
        self.app_window.eds.sources_info_async(
            lambda sources: self.choose_target_book(sources, on_chosen))

    def choose_target_book(self, sources, on_chosen):
        read_only_uids = self.app_window.eds.read_only_source_uids()
        enabled_sources = [s for s in sources if s["enabled"] and s["uid"] not in read_only_uids]

        if not enabled_sources:
            self.app_window.notify_error(_("No enabled address books found"))
            return

        if len(enabled_sources) == 1:
            on_chosen(enabled_sources[0]["uid"])
            return

        enabled_sources.sort(key=lambda s: not s.get("is_system_default"))

        self.show_choices(_("Select Address Book"), [
            (source["name"], (lambda uid=source["uid"]: on_chosen(uid)),
             book_subtitle(source, _("Default") if source.get("is_system_default") else ""))
            for source in enabled_sources
        ], description=_("Where do you want to import contacts?"))

    def start_import(self, path, source_uid):
        self.app_window.notify_loading(_("Importing..."))
        run_in_background(self.import_task, path, source_uid)

    def import_task(self, path, source_uid=None):
        try:
            with open(path, "r", encoding="utf-8") as f:
                content = f.read()
            count = self.app_window.daemon.import_contacts(content, source_uid)
            GLib.idle_add(self.app_window.hide_loading)
            GLib.idle_add(lambda: self.app_window.notify_success(_("Imported {count} contacts").format(count=count)))
        except Exception as e:
            logger.error(f"[ImportExportWindow] Import failed: {e}")
            GLib.idle_add(self.app_window.hide_loading)
            GLib.idle_add(lambda e=e: self.app_window.notify_error(_("Import failed: {e}").format(e=str(e))))

    def on_export_all_clicked(self, btn=None):
        self.prompt_export_source()

    def prompt_export_source(self):
        self.app_window.eds.sources_info_async(self.choose_export_source)

    def choose_export_source(self, sources):
        enabled_sources = [s for s in sources if s["enabled"]]

        if not enabled_sources:
            self.app_window.notify_error(_("No enabled address books found"))
            return

        enabled_sources.sort(key=lambda s: not s.get("is_system_default"))

        self.show_choices(_("Export Contacts"), [
            (_("Export All Address Books"), lambda: self.show_export_file_chooser(None), None)
        ] + [
            (source["name"], (lambda uid=source["uid"]: self.show_export_file_chooser(uid)),
             _("Default") if source.get("is_system_default") else None)
            for source in enabled_sources
        ], description=_("Which address book do you want to export?"))

    def show_export_file_chooser(self, source_uid):
        dialog = Gtk.FileChooserNative(title=_("Export Contacts"), transient_for=self.app_window, action=Gtk.FileChooserAction.SAVE)
        name_suffix = "all" if not source_uid else "filtered"
        dialog.set_current_name(f"contacts_backup_{name_suffix}.vcf")

        def on_resp(d, r):
            self.on_export_file_response(d, r, source_uid)

        dialog.connect("response", on_resp)
        dialog.show()

    def on_export_file_response(self, dialog, response, source_uid):
        if response == Gtk.ResponseType.ACCEPT:
            f = dialog.get_file()
            run_in_background(self.export_all_task, f.get_path() if f else None, source_uid)
        GLib.idle_add(lambda: dialog.destroy() or False)

    def export_all_task(self, path, source_uid=None):
        if not path:
            GLib.idle_add(lambda: self.app_window.notify_error(_("Export failed.")))
            return

        if in_data_dir(path, self.db.get_data_dir()):
            GLib.idle_add(lambda: self.app_window.notify_error(
                _("That folder holds the live databases. Choose another place for the export.")))
            return

        try:
            vcards = self.app_window.db.get_all_vcards(source_uid)

            if not vcards:
                GLib.idle_add(lambda: self.app_window.notify_error(_("No contacts found to export")))
                return

            full_content = "".join(v + "\n" for v in vcards)

            handle, temp_path = tempfile.mkstemp(dir=os.path.dirname(os.path.abspath(path)),
                                                 prefix=".telephony-export-")
            os.close(handle)
            try:
                relax_permissions(temp_path)
                with open(temp_path, "w", encoding="utf-8") as f:
                    f.write(full_content)
                    f.flush()
                    os.fsync(f.fileno())
                os.replace(temp_path, path)
            finally:
                if os.path.exists(temp_path):
                    os.remove(temp_path)

            GLib.idle_add(lambda: self.app_window.notify_success(_("Exported {count} contacts").format(count=len(vcards))))
        except Exception as e:
            logger.error(f"[ImportExportWindow] Export error: {e}")
            GLib.idle_add(lambda e=e: self.app_window.notify_error(_("Export error: {e}").format(e=e)))
