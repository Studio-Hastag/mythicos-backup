#!/usr/bin/python3
import gettext
import hashlib
import locale
import os
import stat
import tarfile
import tempfile
import threading
import time

import gi
gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, Gio, GLib, Gtk

import apt_pkg
from aptkit.client import AptClient

APP = "mythicos-backup"
locale.setlocale(locale.LC_ALL, "")
gettext.bindtextdomain(APP, "/usr/share/locale")
gettext.textdomain(APP)
_ = gettext.gettext

HOME = os.path.expanduser("~")
# Same marker as mintbackup, so that existing Mint backups can be restored
META_FILE = ".meta.mint"
FORMATS = {"tar": "w", "tar.gz": "w:gz", "tar.bz2": "w:bz2", "tar.xz": "w:xz"}


def backup_dir():
    documents = GLib.get_user_special_dir(GLib.UserDirectory.DIRECTORY_DOCUMENTS) or HOME
    path = os.path.join(documents, _("Backups"))
    os.makedirs(path, exist_ok=True)
    return path


def checksum(f):
    sha = hashlib.sha1()
    while data := f.read(65536):
        sha.update(data)
    return sha.hexdigest()


def button(label, callback, *args, style=None):
    b = Gtk.Button(label=label, halign=Gtk.Align.CENTER, valign=Gtk.Align.CENTER)
    b.connect("clicked", lambda *x: callback(*args))
    if style:
        b.add_css_class(style)
    return b


class Window(Adw.ApplicationWindow):
    def __init__(self, app):
        super().__init__(application=app, title=_("Backup Tool"), default_width=640, default_height=640)
        self.settings = Gio.Settings(schema_id="com.mythicos.backup")
        self.cancel = threading.Event()
        self.busy = False
        self.nav = Adw.NavigationView()
        self.toasts = Adw.ToastOverlay(child=self.nav)
        self.set_content(self.toasts)
        self.connect("close-request", self.on_close)
        self.show_home()

    # Helpers
    def page(self, title, child, action=None, menu=False):
        view = Adw.ToolbarView(content=child)
        header = Adw.HeaderBar()
        if menu:
            model = Gio.Menu()
            model.append(_("About"), "app.about")
            model.append(_("Quit"), "app.quit")
            header.pack_end(Gtk.MenuButton(icon_name="open-menu-symbolic", menu_model=model))
        view.add_top_bar(header)
        if action:
            action.add_css_class("pill")
            action.set_margin_top(12)
            action.set_margin_bottom(12)
            view.add_bottom_bar(action)
        page = Adw.NavigationPage(title=title, child=view)
        self.nav.push(page)
        return page

    def status(self, title, description, icon="object-select-symbolic", child=None):
        status = Adw.StatusPage(title=title, description=GLib.markup_escape_text(description),
                                icon_name=icon, child=child)
        view = Adw.ToolbarView(content=status)
        view.add_top_bar(Adw.HeaderBar())
        home = Adw.NavigationPage(title=_("Backup Tool"), child=view, can_pop=False)
        status_button = button(_("Back to start"), self.show_home, style="pill")
        view.add_bottom_bar(status_button)
        self.nav.replace([home])

    def toast(self, text):
        self.toasts.add_toast(Adw.Toast(title=GLib.markup_escape_text(text)))

    def show_home(self):
        self.nav.replace([])
        prefs = Adw.PreferencesPage()
        for title, rows in (
            (_("Personal data"), ((_("Back up your files"), self.backup_page),
                                  (_("Restore your files"), self.restore_page))),
            (_("Software selection"), ((_("Back up your applications"), self.packages_page),
                                       (_("Restore your applications"), self.package_restore_page)))):
            group = Adw.PreferencesGroup(title=title)
            for label, callback in rows:
                row = Adw.ActionRow(title=label, activatable=True)
                row.add_suffix(Gtk.Image(icon_name="go-next-symbolic"))
                row.connect("activated", lambda r, cb=callback: cb())
                group.add(row)
            prefs.add(group)
        self.page(_("Backup Tool"), prefs, menu=True)

    def pick(self, method, callback, pattern=None):
        dialog = Gtk.FileDialog(initial_folder=Gio.File.new_for_path(HOME if "multiple" in method else backup_dir()))
        if pattern:
            file_filter = Gtk.FileFilter()
            file_filter.add_pattern(pattern)
            dialog.set_default_filter(file_filter)

        def done(source, result):
            try:
                value = getattr(dialog, method + "_finish")(result)
            except GLib.Error:
                return  # dismissed
            if "multiple" in method:
                callback([value.get_item(i).get_path() for i in range(value.get_n_items())])
            else:
                callback(value.get_path())

        getattr(dialog, method)(self, None, done)

    def chooser_row(self, title, path, method, pattern=None):
        row = Adw.ActionRow(title=title, subtitle=GLib.markup_escape_text(path or _("None")))
        row.path = path

        def chosen(new_path):
            row.path = new_path
            row.set_subtitle(GLib.markup_escape_text(new_path or ""))

        row.add_suffix(button(_("Choose…"), self.pick, method, chosen, pattern))
        return row

    # File backup
    def backup_page(self):
        prefs = Adw.PreferencesPage()
        group = Adw.PreferencesGroup()
        destination = self.chooser_row(_("Destination"), backup_dir(), "select_folder")
        group.add(destination)
        prefs.add(group)

        excluded = {}
        excludes = Adw.PreferencesGroup(title=_("Excluded files and folders"))
        box = Gtk.Box(spacing=6)

        def add_excluded(paths, removable=True):
            for path in paths:
                if not path.startswith(HOME + os.sep):
                    self.toast(_("%s is not located in your home directory.") % path)
                    continue
                if path in excluded:
                    continue
                row = Adw.ActionRow(title=GLib.markup_escape_text(os.path.relpath(path, HOME)))
                excluded[path] = row
                if removable:
                    remove = button(None, lambda p: excludes.remove(excluded.pop(p)), path, style="flat")
                    remove.set_icon_name("list-remove-symbolic")
                    row.add_suffix(remove)
                excludes.add(row)

        box.append(button(_("Add files"), self.pick, "open_multiple", add_excluded))
        box.append(button(_("Add folders"), self.pick, "select_multiple_folders", add_excluded))
        excludes.set_header_suffix(box)
        add_excluded([backup_dir()], False)
        add_excluded([p for p in map(os.path.expanduser, self.settings.get_strv("excluded-paths")) if os.path.exists(p)])
        prefs.add(excludes)

        saved = {os.path.expanduser(p) for p in self.settings.get_strv("included-hidden-paths")}
        hidden = Adw.PreferencesGroup(title=_("Hidden files and folders to include"))
        checks = {}
        for name in sorted(n for n in os.listdir(HOME) if n.startswith(".")):
            path = os.path.join(HOME, name)
            check = Gtk.CheckButton(active=path in saved, valign=Gtk.Align.CENTER)
            row = Adw.ActionRow(title=GLib.markup_escape_text(name), activatable_widget=check)
            row.add_prefix(check)
            hidden.add(row)
            checks[path] = check

        def select_all():
            for check in checks.values():
                check.set_active(True)

        hidden.set_header_suffix(button(_("Select all"), select_all))
        prefs.add(hidden)

        def start():
            dest = destination.path
            if not dest or not os.access(dest, os.W_OK):
                self.toast(_("You do not have the permission to write in the selected directory."))
                return
            included = {p for p, c in checks.items() if c.get_active()}
            for key, paths in (("excluded-paths", excluded), ("included-hidden-paths", included)):
                self.settings.set_strv(key, [p.replace(HOME, "~", 1) for p in paths])
            self.run_job(_("Backing up:"), self.backup, dest, set(excluded), included)

        self.page(_("Back up your files"), prefs, button(_("Back up"), start, style="suggested-action"))

    # Jobs run in a thread; every UI update goes through GLib.idle_add
    def run_job(self, title, job, *args):
        self.cancel.clear()
        self.busy = True
        bar = Gtk.ProgressBar(show_text=True, text=_("Calculating..."))
        label = Gtk.Label(ellipsize=3, max_width_chars=50)
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12, margin_start=24,
                      margin_end=24, valign=Gtk.Align.CENTER)
        for widget in (label, bar, button(_("Cancel"), self.cancel.set)):
            box.append(widget)
        page = self.page(title, box)
        page.set_can_pop(False)
        last = [0.0]

        def update(done, total, path):
            bar.set_fraction(min(done / max(total, 1), 1))
            bar.set_text("%d%%" % (100 * bar.get_fraction()))
            label.set_label(path)

        def progress(done, total, path):
            if time.monotonic() - last[0] > 0.1:
                last[0] = time.monotonic()
                GLib.idle_add(update, done, total, path)

        def work():
            errors = []
            try:
                message = job(progress, errors, *args)
            except Exception as e:
                message = ""
                errors.append(str(e))
            GLib.idle_add(finish, message, errors)

        def finish(message, errors):
            self.busy = False
            if errors:
                text = Gtk.Label(label="\n".join(errors[:200]), wrap=True, wrap_mode=2, selectable=True)
                scroll = Gtk.ScrolledWindow(child=text, min_content_height=200)
                self.status(_("The following errors occurred:"), message, "dialog-error-symbolic", scroll)
            elif self.cancel.is_set():
                self.status(_("The operation was aborted."), "", "dialog-warning-symbolic")
            else:
                self.status(_("Done"), message)

        threading.Thread(target=work, daemon=True).start()

    def scan(self, errors, excluded, included, skip):
        follow = self.settings.get_boolean("backup-follow-symlink")
        for top, dirs, files in os.walk(HOME, followlinks=follow):
            if self.cancel.is_set():
                return
            if top == HOME:
                dirs[:] = [d for d in dirs if not d.startswith(".") or os.path.join(HOME, d) in included]
                files = [f for f in files if not f.startswith(".") or os.path.join(HOME, f) in included]
            dirs[:] = [d for d in dirs if os.path.join(top, d) not in excluded]
            for name in files:
                path = os.path.join(top, name)
                if path in excluded or path in skip or not os.path.exists(path):
                    continue
                if os.path.islink(path) and not follow:
                    continue
                if stat.S_ISFIFO(os.stat(path).st_mode):
                    errors.append(_("Skipping %s because named pipes are not supported.") % path)
                    continue
                yield path

    def backup(self, progress, errors, dest, excluded, included):
        fmt = self.settings.get_string("backup-format")
        fmt = fmt if fmt in FORMATS else "tar"
        filename = os.path.join(dest, "%s.%s" % (time.strftime("%Y-%m-%d-%H%M-backup"), fmt))
        part = filename + ".part"
        skip = {part, filename}
        total = sum(1 for _path in self.scan([], excluded, included, skip))
        count = 0
        follow = self.settings.get_boolean("backup-follow-symlink")
        try:
            with tarfile.open(part, FORMATS[fmt], dereference=follow) as tar:
                with tempfile.NamedTemporaryFile("w") as meta:
                    meta.write("num_files: %d\n" % total)
                    meta.flush()
                    tar.add(meta.name, arcname=META_FILE)
                for path in self.scan(errors, excluded, included, skip):
                    progress(count, total, os.path.relpath(path, HOME))
                    try:
                        tar.add(path, arcname=os.path.relpath(path, HOME), recursive=False)
                        count += 1
                    except OSError as e:
                        errors.append("%s: %s" % (path, e))
            if not self.cancel.is_set():
                os.rename(part, filename)
        finally:
            if os.path.exists(part):
                os.remove(part)
        if count < total and not self.cancel.is_set():
            errors.append(_("Warning: Some files were not saved. Only %(archived)d files were backed up out of %(total)d.")
                          % {"archived": count, "total": total})
        return _("Your files were successfully saved in %s.") % filename

    # File restore
    def restore_page(self):
        prefs = Adw.PreferencesPage()
        group = Adw.PreferencesGroup()
        source = self.chooser_row(_("Backup file"), "", "open", "*.tar*")
        overwrite = Adw.SwitchRow(title=_("Overwrite existing files"))
        group.add(source)
        group.add(overwrite)
        prefs.add(group)

        def start():
            if not source.path:
                self.toast(_("Please choose a backup file."))
                return
            self.run_job(_("Restoring:"), self.restore, source.path, overwrite.get_active())

        self.page(_("Restore your files"), prefs, button(_("Restore"), start, style="suggested-action"))

    def restore(self, progress, errors, source, overwrite):
        with tarfile.open(source) as tar:
            members = tar.getmembers()
            if META_FILE not in (m.name for m in members):
                raise ValueError(_("This backup file is either too old or it was created with a different tool. Please extract it manually."))
            members = [m for m in members if m.name != META_FILE]
            for count, member in enumerate(members):
                if self.cancel.is_set():
                    break
                progress(count, len(members), member.name)
                target = os.path.join(HOME, member.name)
                try:
                    if os.path.isfile(target):
                        if not overwrite:
                            continue
                        if member.isreg() and member.size == os.path.getsize(target):
                            with tar.extractfile(member) as a, open(target, "rb") as b:
                                if checksum(a) == checksum(b):
                                    continue
                    # The "tar" filter rejects paths leading outside of the home directory
                    tar.extract(member, HOME, filter="tar")
                except (OSError, tarfile.TarError) as e:
                    errors.append("%s: %s" % (member.name, e))
        return _("Your files were successfully restored.")

    # Software selection
    def package_list(self, title, packages, action_label, callback):
        prefs = Adw.PreferencesPage()
        group = Adw.PreferencesGroup()
        checks = {}
        for name, summary in sorted(packages):
            check = Gtk.CheckButton(active=True, valign=Gtk.Align.CENTER)
            row = Adw.ActionRow(title=GLib.markup_escape_text(name),
                                subtitle=GLib.markup_escape_text(summary), activatable_widget=check)
            row.add_prefix(check)
            group.add(row)
            checks[name] = check

        def toggle():
            active = not all(c.get_active() for c in checks.values())
            for check in checks.values():
                check.set_active(active)

        def apply():
            selected = [n for n, c in checks.items() if c.get_active()]
            if selected:
                callback(selected)
            else:
                self.toast(_("Please select at least one application."))

        group.set_header_suffix(button(_("Select or deselect all"), toggle))
        prefs.add(group)
        self.page(title, prefs, button(action_label, apply, style="suggested-action"))

    def packages_page(self):
        try:
            with open(os.path.join(GLib.get_user_data_dir(), "mythicstore", "installed")) as f:
                names = f.read().split()
        except OSError:
            names = []
        apt_pkg.init()
        cache = apt_pkg.Cache()
        records = apt_pkg.PackageRecords(cache)
        packages = []
        for name in names:
            # Skip what has since been removed by another tool
            if name in cache and cache[name].current_ver:
                records.lookup(cache[name].current_ver.translated_description.file_list[0])
                packages.append((name, records.short_desc))
        if not packages:
            self.toast(_("No applications installed from MythicStore were found."))
            return
        self.package_list(_("Back up your applications"), packages, _("Save selection"), self.save_selection)

    def save_selection(self, names):
        path = os.path.join(backup_dir(), time.strftime("%Y-%m-%d-%H%M-packages.list"))
        try:
            with open(path, "w") as f:
                f.writelines("%s\tinstall\n" % name for name in names)
        except OSError as e:
            self.toast(str(e))
            return
        self.status(_("Done"), _("Your software selection was saved in %s") % path)

    def package_restore_page(self):
        prefs = Adw.PreferencesPage()
        group = Adw.PreferencesGroup()
        source = self.chooser_row(_("Software selection"), "", "open", "*.list")
        group.add(source)
        prefs.add(group)
        self.page(_("Restore your applications"), prefs,
                  button(_("Continue"), lambda: self.load_selection(source.path), style="suggested-action"))

    def load_selection(self, path):
        try:
            with open(path) as f:
                lines = [line.split() for line in f if line.strip() and not line.startswith("#")]
            if any(len(line) != 2 or line[1] != "install" for line in lines):
                self.toast(_("The selected file is not a valid software selection."))
                return
        except (OSError, UnicodeError):
            self.toast(_("An error occurred while reading the file."))
            return
        apt_pkg.init()
        cache = apt_pkg.Cache()
        depcache = apt_pkg.DepCache(cache)
        records = apt_pkg.PackageRecords(cache)
        packages, missing = [], []
        for name, _state in lines:
            if name in cache and cache[name].current_ver:
                continue
            candidate = depcache.get_candidate_ver(cache[name]) if name in cache else None
            if candidate and candidate.downloadable:
                records.lookup(candidate.translated_description.file_list[0])
                packages.append((name, records.short_desc))
            else:
                missing.append(name)
        if missing:
            self.toast(_("Could not locate these packages: %s") % ", ".join(missing))
        if packages:
            self.package_list(_("Restore your applications"), packages, _("Install"), self.install)
        else:
            self.status(_("Done"), _("No packages need to be installed."))

    def install(self, names):
        box = Adw.Spinner()
        page = self.page(_("Installing…"), box)
        page.set_can_pop(False)
        self.busy = True

        def finished(transaction, exit_state):
            self.busy = False
            if exit_state == "exit-success":
                self.status(_("Done"), _("The applications were installed."))
            else:
                self.status(_("The installation failed."), "", "dialog-error-symbolic")

        def failed(error):
            self.busy = False
            self.status(_("The installation failed."), str(error), "dialog-error-symbolic")

        def ready(transaction):
            transaction.connect("finished", finished)
            transaction.run(error_handler=failed)

        AptClient().install_packages(names, reply_handler=ready, error_handler=failed)

    def on_close(self, window):
        if self.busy:
            self.cancel.set()
            self.toast(_("An operation is in progress."))
            return True
        return False


class Application(Adw.Application):
    def __init__(self):
        super().__init__(application_id="com.mythicos.backup")

    def do_startup(self):
        Adw.Application.do_startup(self)
        for name, callback, accel in (("about", self.about, "F1"), ("quit", self.close, "<Control>q")):
            action = Gio.SimpleAction(name=name)
            action.connect("activate", callback)
            self.add_action(action)
            self.set_accels_for_action("app." + name, [accel])

    def do_activate(self):
        (self.props.active_window or Window(self)).present()

    def close(self, *args):
        if self.props.active_window:
            self.props.active_window.close()

    def about(self, *args):
        Adw.AboutDialog(application_name=_("Backup Tool"), application_icon=APP, version="__DEB_VERSION__",
                        license_type=Gtk.License.GPL_3_0, developer_name="Studio Hastag",
                        comments=_("Backup apps and files"),
                        website="https://github.com/Studio-Hastag/mythicos-backup").present(self.props.active_window)


if __name__ == "__main__":
    GLib.set_prgname(APP)
    Application().run(None)
