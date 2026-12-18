#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Unified GTK3 GUI for all 15 Neurodesk GE SIGNAWorks Data Apps."""

import os
import subprocess
import threading
import traceback

import gi

gi.require_version("Gdk", "3.0")
gi.require_version("Gtk", "3.0")
from gi.repository import Gdk, GLib, Gtk, Pango

from . import __version__, ge_db, manifest as manifest_mod
from .engines import run_app

CSS = b"""
window {
    background-color: #1e2329;
    color: #e6edf3;
}
.header-box {
    background-color: #161b22;
    border-bottom: 1px solid #30363d;
    padding: 12px 16px;
}
.title-label {
    font-size: 16px;
    font-weight: bold;
    color: #58a6ff;
}
.subtitle-label {
    font-size: 11px;
    color: #8b949e;
}
.section-frame {
    border: 1px solid #30363d;
    border-radius: 6px;
    background-color: #242a32;
    padding: 8px;
}
.section-title {
    font-weight: bold;
    color: #c9d1d9;
}
textview, textview text {
    background-color: #0d1117;
    color: #c9d1d9;
    font-family: monospace;
    font-size: 10px;
}
.run-button {
    background-image: none;
    background-color: #238636;
    color: #ffffff;
    font-weight: bold;
    padding: 8px 18px;
}
.run-button:hover {
    background-color: #2ea043;
}
.run-button:disabled {
    background-color: #2d333b;
    color: #6e7681;
}
.cancel-button {
    background-image: none;
    background-color: #da3633;
    color: #ffffff;
    font-weight: bold;
    padding: 8px 14px;
}
.status-ok {
    color: #3fb950;
    font-weight: bold;
}
.status-err {
    color: #f85149;
    font-weight: bold;
}
"""


def _ellipsize_combo(combo):
    """Prevent long dropdown items from expanding the GTK window past screen bounds."""
    try:
        for cell in combo.get_cells():
            cell.set_property("ellipsize", Pango.EllipsizeMode.END)
    except Exception:
        pass


class NeurodeskGEDataAppWindow(Gtk.Window):
    def __init__(
        self,
        initial_app_id=None,
        selection_file=None,
        bundles_dir=None,
        log_dir=None,
        log_file=None,
        save_log=True,
    ):
        self.manifests = {m["id"]: m for m in manifest_mod.load_all_manifests()}
        self.app_ids = sorted(self.manifests.keys())
        self.current_app_id = initial_app_id if initial_app_id in self.manifests else (
            "qsmxt" if "qsmxt" in self.manifests else self.app_ids[0]
        )
        self.selection_file = selection_file
        self.bundles_dir = bundles_dir
        self.log_dir = log_dir
        self.log_file = log_file
        self.save_log = save_log

        app_name = self.manifests[self.current_app_id]["ge"]["app_name"]
        title = "{0} - Neurodesk GE Data App".format(app_name) if initial_app_id else "Neurodesk - GE SIGNAWorks Data Apps"
        super(NeurodeskGEDataAppWindow, self).__init__(title=title)
        self.set_wmclass("NeurodeskGEDataApp", "NeurodeskGEDataApp")
        self.set_default_size(900, 740)
        self.set_position(Gtk.WindowPosition.CENTER)
        self.set_border_width(0)

        self.exams = []
        self.current_series = []
        self.role_combos = {}
        self.option_combos = {}
        self._preferred_series_ids = []
        self.worker_thread = None
        self.cancel_event = threading.Event()

        self._apply_css()
        self._build_ui()
        self.connect("delete-event", self._on_delete)
        self.connect("map-event", self._on_map_raise)

        GLib.idle_add(self._load_database)

    def _apply_css(self):
        try:
            provider = Gtk.CssProvider()
            provider.load_from_data(CSS)
            screen = Gdk.Screen.get_default()
            if screen is not None:
                Gtk.StyleContext.add_provider_for_screen(
                    screen, provider, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION
                )
        except Exception:
            pass

    def _on_map_raise(self, _widget, _event):
        def _raise_fvwm():
            for cmd in (
                'All ("*Neurodesk*") Layer 0 200',
                'All ("*Neurodesk*") Move 240p 130p',
                'All ("*Neurodesk*") Raise',
                'All ("*Neurodesk*") Focus',
            ):
                try:
                    subprocess.Popen(["FvwmCommand", cmd], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                except Exception:
                    break
        GLib.timeout_add(250, lambda: (_raise_fvwm(), False)[1])
        return False

    def _build_ui(self):
        root = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=0)
        self.add(root)

        # Header
        header = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=12)
        header.get_style_context().add_class("header-box")
        title_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
        self.title_lbl = Gtk.Label(label="Neurodesk GE Data Apps", xalign=0)
        self.title_lbl.set_ellipsize(Pango.EllipsizeMode.END)
        self.title_lbl.get_style_context().add_class("title-label")
        self.subtitle_lbl = Gtk.Label(label="GE SIGNAWorks Database Integration - v{0}".format(__version__), xalign=0)
        self.subtitle_lbl.set_ellipsize(Pango.EllipsizeMode.END)
        self.subtitle_lbl.get_style_context().add_class("subtitle-label")
        title_box.pack_start(self.title_lbl, False, False, 0)
        title_box.pack_start(self.subtitle_lbl, False, False, 0)
        header.pack_start(title_box, True, True, 0)

        self.refresh_btn = Gtk.Button(label="Refresh DB")
        self.refresh_btn.connect("clicked", lambda _b: self._load_database())
        header.pack_end(self.refresh_btn, False, False, 0)
        root.pack_start(header, False, False, 0)

        body = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)
        body.set_border_width(12)
        root.pack_start(body, True, True, 0)

        # App & Exam selectors
        top_grid = Gtk.Grid(column_spacing=10, row_spacing=8)
        app_lbl = Gtk.Label(label="Neurodesk App:", xalign=0)
        app_lbl.get_style_context().add_class("section-title")
        app_lbl.set_size_request(150, -1)
        self.app_combo = Gtk.ComboBoxText()
        _ellipsize_combo(self.app_combo)
        for aid in self.app_ids:
            m = self.manifests[aid]
            self.app_combo.append(aid, "{0}  -  {1}".format(m["ge"]["app_name"], m["ge"]["description"]))
        self.app_combo.set_active_id(self.current_app_id)
        self.app_combo.set_hexpand(True)
        self.app_combo.connect("changed", self._on_app_changed)

        self.install_btn = Gtk.Button(label="Install Bundle")
        self.install_btn.connect("clicked", self._on_install_bundle)

        exam_lbl = Gtk.Label(label="GE Database Exam:", xalign=0)
        exam_lbl.get_style_context().add_class("section-title")
        self.exam_combo = Gtk.ComboBoxText()
        _ellipsize_combo(self.exam_combo)
        self.exam_combo.set_hexpand(True)
        self.exam_combo.connect("changed", self._on_exam_changed)

        top_grid.attach(app_lbl, 0, 0, 1, 1)
        top_grid.attach(self.app_combo, 1, 0, 1, 1)
        top_grid.attach(self.install_btn, 2, 0, 1, 1)
        top_grid.attach(exam_lbl, 0, 1, 1, 1)
        top_grid.attach(self.exam_combo, 1, 1, 2, 1)
        body.pack_start(top_grid, False, False, 0)

        # Series list
        series_frame = Gtk.Frame(label=" Series in Selected Exam ")
        series_frame.get_style_context().add_class("section-frame")
        self.series_store = Gtk.ListStore(int, str, str, str, int, str)
        self.series_view = Gtk.TreeView(model=self.series_store)
        for col_title, col_idx, width in [
            ("Series #", 1, 80),
            ("Description", 2, 240),
            ("Image Type", 3, 220),
            ("Images", 4, 70),
            ("Detected Role", 5, 110),
        ]:
            col = Gtk.TreeViewColumn(col_title, Gtk.CellRendererText(), text=col_idx)
            col.set_min_width(width)
            col.set_resizable(True)
            self.series_view.append_column(col)
        sw_series = Gtk.ScrolledWindow()
        sw_series.set_min_content_height(120)
        sw_series.add(self.series_view)
        series_frame.add(sw_series)
        body.pack_start(series_frame, False, True, 0)

        # Dynamic Inputs & Options container
        self.dyn_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        body.pack_start(self.dyn_box, False, False, 0)

        # Action bar
        act_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
        self.run_btn = Gtk.Button(label="Run App & Import Result to GE Database")
        self.run_btn.get_style_context().add_class("run-button")
        self.run_btn.connect("clicked", self._on_run_clicked)

        self.cancel_btn = Gtk.Button(label="Cancel")
        self.cancel_btn.get_style_context().add_class("cancel-button")
        self.cancel_btn.set_sensitive(False)
        self.cancel_btn.connect("clicked", lambda _b: self.cancel_event.set())

        self.close_btn = Gtk.Button(label="Close")
        self.close_btn.connect("clicked", lambda _b: self.close())

        act_box.pack_start(self.run_btn, False, False, 0)
        act_box.pack_start(self.cancel_btn, False, False, 0)
        act_box.pack_end(self.close_btn, False, False, 0)
        body.pack_start(act_box, False, False, 0)

        self.progress_bar = Gtk.ProgressBar()
        self.progress_bar.set_show_text(True)
        self.progress_bar.set_ellipsize(Pango.EllipsizeMode.END)
        self.progress_bar.set_text("Ready")
        body.pack_start(self.progress_bar, False, False, 0)

        self.status_label = Gtk.Label(label="", xalign=0)
        self.status_label.set_hexpand(True)
        self.status_label.set_line_wrap(True)
        self.status_label.set_line_wrap_mode(Pango.WrapMode.WORD_CHAR)
        self.status_label.set_lines(2)
        self.status_label.set_ellipsize(Pango.EllipsizeMode.END)
        self.status_label.set_max_width_chars(80)
        body.pack_start(self.status_label, False, False, 0)

        # Log view
        log_frame = Gtk.Frame(label=" Execution Log ")
        log_frame.get_style_context().add_class("section-frame")
        self.log_view = Gtk.TextView()
        self.log_view.set_editable(False)
        self.log_view.set_wrap_mode(Gtk.WrapMode.WORD_CHAR)
        self.log_buf = self.log_view.get_buffer()
        sw_log = Gtk.ScrolledWindow()
        sw_log.set_min_content_height(150)
        sw_log.add(self.log_view)
        log_frame.add(sw_log)
        body.pack_start(log_frame, True, True, 0)

        self._rebuild_app_controls()

    def _append_log(self, msg):
        end_iter = self.log_buf.get_end_iter()
        self.log_buf.insert(end_iter, msg + "\n")
        mark = self.log_buf.create_mark(None, self.log_buf.get_end_iter(), False)
        self.log_view.scroll_to_mark(mark, 0.0, False, 0.0, 1.0)
        return False

    def _set_status(self, text, style_class=None, tooltip=None):
        ctx = self.status_label.get_style_context()
        ctx.remove_class("status-ok")
        ctx.remove_class("status-err")
        if style_class:
            ctx.add_class(style_class)
        display_text = " ".join(str(text or "").splitlines()).strip()
        self.status_label.set_text(display_text)
        tip = tooltip if tooltip is not None else (str(text) if text else None)
        self.status_label.set_tooltip_text(tip)

    def _set_progress(self, frac, text):
        self.progress_bar.set_fraction(max(0.0, min(1.0, float(frac))))
        self.progress_bar.set_text(text)
        return False

    def _bundle_ready(self, m):
        if m["id"] == "probe":
            return True
        if "webapp" in m:
            return manifest_mod.find_asset_path(m, m["webapp"]["cli_asset_id"], bundles_dir=self.bundles_dir) is not None
        if m["id"] == "qsmxt":
            return manifest_mod.find_asset_path(m, "qsmxt", bundles_dir=self.bundles_dir) is not None
        if m["id"] == "qiba-msk":
            return manifest_mod.find_asset_path(m, "dosma-goyal-sagittal-onnx", bundles_dir=self.bundles_dir) is not None
        return True

    def _rebuild_app_controls(self):
        for child in self.dyn_box.get_children():
            self.dyn_box.remove(child)
        self.role_combos = {}
        self.option_combos = {}

        m = self.manifests[self.current_app_id]
        self.title_lbl.set_text("{0} - Neurodesk GE Data App".format(m["ge"]["app_name"]))
        self.subtitle_lbl.set_text(m["ge"]["description"])
        ready = self._bundle_ready(m)
        self.install_btn.set_label("Bundle Ready" if ready else "Install Bundle")
        self.install_btn.set_sensitive(not ready)

        grid = Gtk.Grid(column_spacing=10, row_spacing=6)
        row = 0

        # Input role pickers
        roles = m.get("inputs", {}).get("roles", [])
        if not roles and m["id"] != "probe":
            roles = [{"id": "primary", "required": True}]
        for r in roles:
            rid = r["id"]
            rlabel = r.get("label") or rid
            req_tag = "" if r.get("required", True) else " (optional)"
            lbl = Gtk.Label(label="Input [{0}]{1}:".format(rlabel, req_tag), xalign=0)
            lbl.set_size_request(195, -1)
            combo = Gtk.ComboBoxText()
            _ellipsize_combo(combo)
            combo.set_hexpand(True)
            grid.attach(lbl, 0, row, 1, 1)
            grid.attach(combo, 1, row, 1, 1)
            self.role_combos[rid] = (combo, bool(r.get("required", True)))
            row += 1

        # Declared manifest [[options]]
        for opt in m.get("options", []):
            name = opt["name"]
            lbl = Gtk.Label(label="Option [{0}]:".format(name), xalign=0)
            lbl.set_size_request(150, -1)
            combo = Gtk.ComboBoxText()
            _ellipsize_combo(combo)
            combo.set_hexpand(True)
            for val in opt.get("allowed_values", [opt["default"]]):
                combo.append(str(val), str(val))
            combo.set_active_id(str(opt["default"]))
            combo.set_tooltip_text(opt.get("description", ""))
            grid.attach(lbl, 0, row, 1, 1)
            grid.attach(combo, 1, row, 1, 1)
            self.option_combos[name] = combo
            row += 1

        self.dyn_box.pack_start(grid, False, False, 0)
        self.dyn_box.show_all()
        self._populate_role_combos()

    def _populate_role_combos(self):
        m = self.manifests[self.current_app_id]
        auto_map = ge_db.auto_assign_roles(m, self.current_series, self._preferred_series_ids)
        for rid, (combo, required) in self.role_combos.items():
            combo.remove_all()
            if not required:
                combo.append("", "(None)")
            for s in self.current_series:
                label = "Series {num}: {desc} [{role}, {cnt} imgs]".format(
                    num=s["dcm_series_id"], desc=s["series_description"],
                    role=s["role"].upper(), cnt=s["image_count"],
                )
                combo.append(str(s["image_set_id"]), label)
            chosen = auto_map.get(rid)
            if chosen is not None:
                combo.set_active_id(str(chosen["image_set_id"]))
            elif not required:
                combo.set_active_id("")

    def _on_app_changed(self, combo):
        aid = combo.get_active_id()
        if aid and aid in self.manifests:
            self.current_app_id = aid
            self._rebuild_app_controls()

    def _load_database(self):
        self.exam_combo.remove_all()
        self.exams = []
        self._set_status("Loading GE Image Database...")

        def _worker():
            try:
                exams = ge_db.list_exams()
                sel = ge_db.parse_selection_file(self.selection_file)
                GLib.idle_add(self._apply_loaded_database, exams, sel, None)
            except Exception as exc:
                GLib.idle_add(self._apply_loaded_database, [], None, str(exc))

        threading.Thread(target=_worker, daemon=True).start()
        return False

    def _apply_loaded_database(self, exams, sel, error_msg):
        if error_msg:
            self._append_log("ERROR reading GE database: {0}".format(error_msg))
            self._set_status("Database error: {0}".format(error_msg), style_class="status-err")
            return False

        self.exams = exams
        self._preferred_series_ids = sel["image_set_ids"] if sel else []
        if sel and sel["paths"]:
            self._append_log("Loaded GE Browser selection (exam_id={0}, series_ids={1})".format(
                sel["exam_id"], sel["image_set_ids"]
            ))

        sel_idx = 0
        for idx, ex in enumerate(self.exams):
            label = "Exam {dcm} (id={eid}) | {pat} | {dt} | {cnt} images".format(
                dcm=ex["dcm_exam_id"], eid=ex["exam_id"], pat=ex["patient_name"],
                dt=ex["exam_date"] or "n/a", cnt=ex["image_count"],
            )
            self.exam_combo.append(str(ex["exam_id"]), label)
            if sel and (sel["exam_id"] == ex["exam_id"] or (sel["study_uid"] and sel["study_uid"] == ex["exam_uid"])):
                sel_idx = idx

        self._set_status("Ready ({0} exam(s) loaded)".format(len(self.exams)))
        if self.exams:
            self.exam_combo.set_active(sel_idx)
        return False

    def _on_exam_changed(self, combo):
        eid = combo.get_active_id()
        self.series_store.clear()
        self.current_series = []
        if not eid:
            return
        target_eid = int(eid)
        self._active_exam_req = target_eid

        def _worker():
            try:
                series = ge_db.list_series(target_eid)
                GLib.idle_add(self._apply_loaded_series, target_eid, series, None)
            except Exception as exc:
                GLib.idle_add(self._apply_loaded_series, target_eid, [], str(exc))

        threading.Thread(target=_worker, daemon=True).start()

    def _apply_loaded_series(self, target_eid, series, error_msg):
        if getattr(self, "_active_exam_req", None) != target_eid:
            return False
        if error_msg:
            self._append_log("ERROR listing series: {0}".format(error_msg))
            return False
        self.series_store.clear()
        self.current_series = series
        for s in self.current_series:
            self.series_store.append([
                s["image_set_id"], s["dcm_series_id"], s["series_description"],
                s["image_type"], s["image_count"], s["role"].upper(),
            ])
        self._populate_role_combos()
        return False

    def _set_running(self, running):
        self.run_btn.set_sensitive(not running)
        self.refresh_btn.set_sensitive(not running)
        self.app_combo.set_sensitive(not running)
        self.exam_combo.set_sensitive(not running)
        self.cancel_btn.set_sensitive(running)

    def _on_install_bundle(self, _btn):
        aid = self.current_app_id
        self._set_running(True)
        self._append_log("Installing Linux x64 bundle for '{0}'...".format(aid))

        def _worker():
            try:
                manifest_mod.install_bundle(aid, bundles_dir=self.bundles_dir, log_cb=lambda m: GLib.idle_add(self._append_log, m))
                GLib.idle_add(self._on_install_done, aid, None)
            except Exception as exc:
                GLib.idle_add(self._on_install_done, aid, str(exc))

        threading.Thread(target=_worker, daemon=True).start()

    def _on_install_done(self, aid, err):
        self._set_running(False)
        if err:
            self._set_status("Bundle install failed: " + err, style_class="status-err")
            self._append_log("ERROR installing bundle: " + err)
        else:
            self._set_status("Bundle installed for '{0}'!".format(aid), style_class="status-ok")
            self._rebuild_app_controls()
        return False

    def _on_run_clicked(self, _btn):
        eid = self.exam_combo.get_active_id()
        if not eid:
            self._set_status("Select an exam first.")
            return
        exam_info = next((e for e in self.exams if str(e["exam_id"]) == eid), None)
        m = self.manifests[self.current_app_id]

        role_map = {}
        for rid, (combo, required) in self.role_combos.items():
            sid = combo.get_active_id()
            if not sid:
                if required:
                    self._set_status("Please select a series for input '{0}'.".format(rid))
                    return
                role_map[rid] = None
            else:
                role_map[rid] = next((s for s in self.current_series if str(s["image_set_id"]) == sid), None)

        opt_overrides = {k: c.get_active_id() for k, c in self.option_combos.items() if c.get_active_id() is not None}
        resolved_opts = manifest_mod.resolve_options(m, opt_overrides)

        self.cancel_event.clear()
        self._set_running(True)
        self._set_status("Running {0}...".format(m["ge"]["app_name"]))

        def _worker():
            try:
                res = run_app(
                    manifest=m,
                    exam_info=exam_info,
                    role_series_map=role_map,
                    resolved_options=resolved_opts,
                    bundles_dir=self.bundles_dir,
                    log_cb=lambda msg: GLib.idle_add(self._append_log, msg),
                    progress_cb=lambda f, t: GLib.idle_add(self._set_progress, f, t),
                    cancel_event=self.cancel_event,
                    log_dir=self.log_dir,
                    log_file=self.log_file,
                    save_log=self.save_log,
                )
                GLib.idle_add(self._on_run_success, res)
            except Exception as exc:
                GLib.idle_add(self._on_run_error, str(exc), traceback.format_exc())

        self.worker_thread = threading.Thread(target=_worker, daemon=True)
        self.worker_thread.start()

    def _on_run_success(self, res):
        self._set_running(False)
        log_file = res.get("log_file")
        if res.get("imported_series"):
            imported = res["imported_series"]
            full_names = ", ".join(
                "Series #{0} ({1}, {2} imgs)".format(s["series_number"], s["series_description"], s["image_count"])
                for s in imported
            )
            for s in imported:
                self._append_log(
                    "Imported Series #{0}: {1} ({2} imgs)".format(
                        s["series_number"], s["series_description"], s["image_count"]
                    )
                )
            if len(imported) == 1:
                summary = "Imported into GE DB: " + full_names
            else:
                nums = ", ".join("#{0}".format(s["series_number"]) for s in imported)
                summary = "Imported {0} series into GE DB ({1}) - see Execution Log for details".format(
                    len(imported), nums
                )
            self._set_status(summary, style_class="status-ok", tooltip="Imported into GE DB: " + full_names)
            self._on_exam_changed(self.exam_combo)
        elif res.get("probe_json_path"):
            self._set_status("Probe written to: " + res["probe_json_path"], style_class="status-ok")
        else:
            self._set_status("Completed successfully.", style_class="status-ok")
        if log_file:
            self._append_log("Processing log saved to: " + log_file)
        return False

    def _on_run_error(self, msg, tb):
        self._set_running(False)
        self._append_log("ERROR: " + msg)
        self._append_log(tb)
        self._set_status("Failed: " + msg, style_class="status-err", tooltip=msg)
        self.progress_bar.set_text("Failed")
        return False

    def _on_delete(self, _widget, _event):
        self.cancel_event.set()
        Gtk.main_quit()
        return False


def launch_gui(initial_app_id=None, selection_file=None, bundles_dir=None, log_dir=None, log_file=None, save_log=True):
    win = NeurodeskGEDataAppWindow(
        initial_app_id=initial_app_id,
        selection_file=selection_file,
        bundles_dir=bundles_dir,
        log_dir=log_dir,
        log_file=log_file,
        save_log=save_log,
    )
    win.show_all()
    Gtk.main()
