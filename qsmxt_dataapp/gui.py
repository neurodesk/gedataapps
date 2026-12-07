#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""GTK3 GUI for the QSMxT GE SIGNAWorks Data App.

Designed to match the native GE MR31.0 Data App experience (like Non-ARDL Recon):
auto-loads the exam/series selected in the GE Nuevo Browser via $SDC_SELECTION_FILE,
lets the user confirm/choose Magnitude & Phase series and QSMxT pipeline options,
runs QSMxT with live progress and logs, and imports the QSM DICOM result back into
the GE Image Database.
"""

import os
import subprocess
import threading
import traceback

import gi

gi.require_version("Gtk", "3.0")
from gi.repository import Gdk, GLib, Gtk

from . import __version__, ge_db, qsmxt_runner

PIPELINES = [
    ("qsmxt-defaults", "QSMxT Defaults (ROMEO + V-SHARP)"),
    ("medi-toolbox", "MEDI Toolbox (ROMEO + PDF + MEDI)"),
    ("sti-suite-ilsqr", "STI Suite iLSQR"),
    ("sti-suite-star", "STI Suite Star-QSM"),
    ("qsmart", "QSMART (vessel-aware)"),
]

ALGORITHMS = [
    ("rts", "RTS - Rapid Two-Step (Fast, Recommended)"),
    ("ilsqr", "iLSQR (Iterative LSQR)"),
    ("tv", "TV-ADMM (Total Variation)"),
    ("tkd", "TKD (Thresholded k-space Division)"),
    ("star", "STAR-QSM"),
    ("medi", "MEDI"),
    ("tgv", "TGV-QSM"),
    ("default", "Use Pipeline Default"),
]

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


class QSMxTDataAppWindow(Gtk.Window):
    def __init__(self, selection_file=None):
        super(QSMxTDataAppWindow, self).__init__(title="QSMxT - GE SIGNAWorks Data App")
        self.set_wmclass("QSMxT", "QSMxT")
        self.set_default_size(860, 680)
        self.set_position(Gtk.WindowPosition.CENTER)
        self.set_border_width(0)

        self.selection_file = selection_file
        self.exams = []
        self.current_series = []
        self.worker_thread = None
        self.cancel_event = threading.Event()

        self._apply_css()
        self._build_ui()
        self.connect("delete-event", self._on_delete)
        self.connect("map-event", self._on_map_raise)

        GLib.idle_add(self._load_database)

    def _on_map_raise(self, _widget, _event):
        """Raise window above GE Browser under GE's custom FVWM layer rules."""
        def _raise_fvwm():
            for cmd in (
                'All ("*QSMxT*") Layer 0 200',
                'All ("*QSMxT*") Move 260p 150p',
                'All ("*QSMxT*") Raise',
                'All ("*QSMxT*") Focus',
            ):
                try:
                    subprocess.Popen(
                        ["FvwmCommand", cmd],
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                    )
                except Exception:
                    break
        GLib.timeout_add(250, lambda: (_raise_fvwm(), False)[1])
        return False

    def _apply_css(self):
        provider = Gtk.CssProvider()
        provider.load_from_data(CSS)
        screen = Gdk.Screen.get_default()
        if screen is not None:
            Gtk.StyleContext.add_provider_for_screen(
                screen, provider, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION
            )

    def _build_ui(self):
        root = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=0)
        self.add(root)

        # Header
        header = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=12)
        header.get_style_context().add_class("header-box")
        title_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
        title = Gtk.Label(label="QSMxT Data App", xalign=0)
        title.get_style_context().add_class("title-label")
        subtitle = Gtk.Label(
            label="Quantitative Susceptibility Mapping (GE SIGNAWorks Database Integration) - v{0}".format(
                __version__
            ),
            xalign=0,
        )
        subtitle.get_style_context().add_class("subtitle-label")
        title_box.pack_start(title, False, False, 0)
        title_box.pack_start(subtitle, False, False, 0)
        header.pack_start(title_box, True, True, 0)

        self.refresh_btn = Gtk.Button(label="Refresh DB")
        self.refresh_btn.connect("clicked", lambda _b: self._load_database())
        header.pack_end(self.refresh_btn, False, False, 0)
        root.pack_start(header, False, False, 0)

        # Body container
        body = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)
        body.set_border_width(12)
        root.pack_start(body, True, True, 0)

        # Exam selector row
        exam_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        exam_lbl = Gtk.Label(label="GE Database Exam:", xalign=0)
        exam_lbl.get_style_context().add_class("section-title")
        exam_lbl.set_size_request(150, -1)
        self.exam_combo = Gtk.ComboBoxText()
        self.exam_combo.connect("changed", self._on_exam_changed)
        exam_box.pack_start(exam_lbl, False, False, 0)
        exam_box.pack_start(self.exam_combo, True, True, 0)
        body.pack_start(exam_box, False, False, 0)

        # Series list treeview
        series_frame = Gtk.Frame(label=" Series in Selected Exam ")
        series_frame.get_style_context().add_class("section-frame")
        self.series_store = Gtk.ListStore(int, str, str, str, int, str)
        self.series_view = Gtk.TreeView(model=self.series_store)
        columns = [
            ("Series #", 1, 80),
            ("Description", 2, 230),
            ("Image Type", 3, 210),
            ("Images", 4, 70),
            ("Detected Role", 5, 110),
        ]
        for col_title, col_idx, width in columns:
            renderer = Gtk.CellRendererText()
            col = Gtk.TreeViewColumn(col_title, renderer, text=col_idx)
            col.set_min_width(width)
            col.set_resizable(True)
            self.series_view.append_column(col)

        sw_series = Gtk.ScrolledWindow()
        sw_series.set_min_content_height(130)
        sw_series.set_policy(Gtk.PolicyType.AUTOMATIC, Gtk.PolicyType.AUTOMATIC)
        sw_series.add(self.series_view)
        series_frame.add(sw_series)
        body.pack_start(series_frame, False, True, 0)

        # Magnitude & Phase input selectors + QSMxT options
        cfg_grid = Gtk.Grid(column_spacing=12, row_spacing=8)
        cfg_grid.set_column_homogeneous(False)

        mag_lbl = Gtk.Label(label="Magnitude Series:", xalign=0)
        mag_lbl.set_size_request(150, -1)
        self.mag_combo = Gtk.ComboBoxText()
        self.mag_combo.set_hexpand(True)

        phs_lbl = Gtk.Label(label="Phase Series:", xalign=0)
        self.phase_combo = Gtk.ComboBoxText()
        self.phase_combo.set_hexpand(True)

        pipe_lbl = Gtk.Label(label="QSMxT Pipeline:", xalign=0)
        self.pipeline_combo = Gtk.ComboBoxText()
        for key, label in PIPELINES:
            self.pipeline_combo.append(key, label)
        self.pipeline_combo.set_active(0)
        self.pipeline_combo.set_hexpand(True)

        alg_lbl = Gtk.Label(label="Inversion Algorithm:", xalign=0)
        self.alg_combo = Gtk.ComboBoxText()
        for key, label in ALGORITHMS:
            self.alg_combo.append(key, label)
        self.alg_combo.set_active(0)
        self.alg_combo.set_hexpand(True)

        desc_lbl = Gtk.Label(label="Output Prefix / Threads:", xalign=0)
        opts_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
        self.prefix_entry = Gtk.Entry()
        self.prefix_entry.set_text("QSMxT")
        self.prefix_entry.set_width_chars(16)
        self.swi_check = Gtk.CheckButton(label="Also export SWI")
        self.fft_pad_check = Gtk.CheckButton(label="FFT padding (faster)")
        self.fft_pad_check.set_active(True)
        self.threads_spin = Gtk.SpinButton.new_with_range(1, max(1, os.cpu_count() or 4), 1)
        self.threads_spin.set_value(min(4, os.cpu_count() or 4))
        opts_row.pack_start(self.prefix_entry, False, False, 0)
        opts_row.pack_start(Gtk.Label(label="Threads:"), False, False, 0)
        opts_row.pack_start(self.threads_spin, False, False, 0)
        opts_row.pack_start(self.swi_check, False, False, 0)
        opts_row.pack_start(self.fft_pad_check, False, False, 0)

        cfg_grid.attach(mag_lbl, 0, 0, 1, 1)
        cfg_grid.attach(self.mag_combo, 1, 0, 1, 1)
        cfg_grid.attach(phs_lbl, 0, 1, 1, 1)
        cfg_grid.attach(self.phase_combo, 1, 1, 1, 1)
        cfg_grid.attach(pipe_lbl, 0, 2, 1, 1)
        cfg_grid.attach(self.pipeline_combo, 1, 2, 1, 1)
        cfg_grid.attach(alg_lbl, 0, 3, 1, 1)
        cfg_grid.attach(self.alg_combo, 1, 3, 1, 1)
        cfg_grid.attach(desc_lbl, 0, 4, 1, 1)
        cfg_grid.attach(opts_row, 1, 4, 1, 1)

        body.pack_start(cfg_grid, False, False, 0)

        # Action buttons + progress
        act_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
        self.run_btn = Gtk.Button(label="Run QSMxT & Import Result to GE Database")
        self.run_btn.get_style_context().add_class("run-button")
        self.run_btn.connect("clicked", self._on_run_clicked)

        self.cancel_btn = Gtk.Button(label="Cancel")
        self.cancel_btn.get_style_context().add_class("cancel-button")
        self.cancel_btn.set_sensitive(False)
        self.cancel_btn.connect("clicked", self._on_cancel_clicked)

        self.close_btn = Gtk.Button(label="Close")
        self.close_btn.connect("clicked", lambda _b: self.close())

        act_box.pack_start(self.run_btn, False, False, 0)
        act_box.pack_start(self.cancel_btn, False, False, 0)
        act_box.pack_end(self.close_btn, False, False, 0)
        body.pack_start(act_box, False, False, 0)

        self.progress_bar = Gtk.ProgressBar()
        self.progress_bar.set_show_text(True)
        self.progress_bar.set_text("Ready")
        body.pack_start(self.progress_bar, False, False, 0)

        self.status_label = Gtk.Label(label="", xalign=0)
        body.pack_start(self.status_label, False, False, 0)

        # Log output
        log_frame = Gtk.Frame(label=" Pipeline Log ")
        log_frame.get_style_context().add_class("section-frame")
        self.log_view = Gtk.TextView()
        self.log_view.set_editable(False)
        self.log_view.set_wrap_mode(Gtk.WrapMode.WORD_CHAR)
        self.log_buf = self.log_view.get_buffer()
        sw_log = Gtk.ScrolledWindow()
        sw_log.set_min_content_height(180)
        sw_log.add(self.log_view)
        log_frame.add(sw_log)
        body.pack_start(log_frame, True, True, 0)

    def _append_log(self, msg):
        end_iter = self.log_buf.get_end_iter()
        self.log_buf.insert(end_iter, msg + "\n")
        mark = self.log_buf.create_mark(None, self.log_buf.get_end_iter(), False)
        self.log_view.scroll_to_mark(mark, 0.0, False, 0.0, 1.0)
        return False

    def _set_progress(self, frac, text):
        self.progress_bar.set_fraction(max(0.0, min(1.0, float(frac))))
        self.progress_bar.set_text(text)
        return False

    def _load_database(self):
        self.exam_combo.remove_all()
        self.exams = []
        try:
            self.exams = ge_db.list_exams()
        except Exception as exc:
            self._append_log("ERROR reading GE database: {0}".format(exc))
            self.status_label.set_text("Database error: {0}".format(exc))
            return False

        sel = ge_db.parse_selection_file(self.selection_file)
        if sel["paths"]:
            self._append_log(
                "Loaded GE Browser selection ({0} path(s), exam_id={1}, series_ids={2})".format(
                    len(sel["paths"]), sel["exam_id"], sel["image_set_ids"]
                )
            )

        selected_idx = 0
        for idx, ex in enumerate(self.exams):
            label = "Exam {dcm} (id={eid}) | {pat} | {dt} | {cnt} images".format(
                dcm=ex["dcm_exam_id"],
                eid=ex["exam_id"],
                pat=ex["patient_name"],
                dt=ex["exam_date"] or "n/a",
                cnt=ex["image_count"],
            )
            self.exam_combo.append(str(ex["exam_id"]), label)
            if sel["exam_id"] == ex["exam_id"] or (
                sel["study_uid"] and sel["study_uid"] == ex["exam_uid"]
            ):
                selected_idx = idx

        self._preferred_series_ids = sel["image_set_ids"]
        if self.exams:
            self.exam_combo.set_active(selected_idx)
            self._append_log("Found {0} exam(s) in GE Image Database.".format(len(self.exams)))
        else:
            self._append_log("No exams found in GE Image Database.")
        return False

    def _on_exam_changed(self, combo):
        active_id = combo.get_active_id()
        self.series_store.clear()
        self.mag_combo.remove_all()
        self.phase_combo.remove_all()
        self.current_series = []
        if not active_id:
            return
        exam_id = int(active_id)
        try:
            self.current_series = ge_db.list_series(exam_id)
        except Exception as exc:
            self._append_log("ERROR listing series: {0}".format(exc))
            return

        for s in self.current_series:
            self.series_store.append([
                s["image_set_id"],
                s["dcm_series_id"],
                s["series_description"],
                s["image_type"],
                s["image_count"],
                s["role"].upper(),
            ])
            label = "Series {num}: {desc} [{role}, {cnt} imgs]".format(
                num=s["dcm_series_id"],
                desc=s["series_description"],
                role=s["role"].upper(),
                cnt=s["image_count"],
            )
            sid_str = str(s["image_set_id"])
            self.mag_combo.append(sid_str, label)
            self.phase_combo.append(sid_str, label)

        mag, phase = ge_db.auto_select_mag_phase(
            self.current_series, getattr(self, "_preferred_series_ids", None)
        )
        if mag is not None:
            self.mag_combo.set_active_id(str(mag["image_set_id"]))
        if phase is not None:
            self.phase_combo.set_active_id(str(phase["image_set_id"]))

    def _set_running(self, running):
        self.run_btn.set_sensitive(not running)
        self.refresh_btn.set_sensitive(not running)
        self.exam_combo.set_sensitive(not running)
        self.mag_combo.set_sensitive(not running)
        self.phase_combo.set_sensitive(not running)
        self.pipeline_combo.set_sensitive(not running)
        self.alg_combo.set_sensitive(not running)
        self.cancel_btn.set_sensitive(running)

    def _on_cancel_clicked(self, _btn):
        self.cancel_event.set()
        self._append_log("Cancellation requested...")

    def _on_run_clicked(self, _btn):
        exam_id_str = self.exam_combo.get_active_id()
        mag_id_str = self.mag_combo.get_active_id()
        phs_id_str = self.phase_combo.get_active_id()
        if not exam_id_str or not mag_id_str or not phs_id_str:
            self.status_label.set_text("Please select an Exam, Magnitude series, and Phase series.")
            return
        if mag_id_str == phs_id_str:
            self.status_label.set_text("Magnitude and Phase series must be different.")
            return

        exam_info = next((e for e in self.exams if str(e["exam_id"]) == exam_id_str), None)
        mag_series = next((s for s in self.current_series if str(s["image_set_id"]) == mag_id_str), None)
        phase_series = next((s for s in self.current_series if str(s["image_set_id"]) == phs_id_str), None)

        pipeline = self.pipeline_combo.get_active_id() or "qsmxt-defaults"
        qsm_algorithm = self.alg_combo.get_active_id() or "rts"
        outputs = "chimap,swi" if self.swi_check.get_active() else "chimap"
        prefix = self.prefix_entry.get_text().strip() or "QSMxT"
        n_procs = int(self.threads_spin.get_value())
        fft_padding = self.fft_pad_check.get_active()

        self.cancel_event.clear()
        self._set_running(True)
        self.status_label.set_text("Running QSMxT...")
        self.status_label.get_style_context().remove_class("status-ok")
        self.status_label.get_style_context().remove_class("status-err")

        def _worker():
            try:
                res = qsmxt_runner.run_qsmxt_pipeline(
                    exam_info=exam_info,
                    mag_series=mag_series,
                    phase_series=phase_series,
                    pipeline=pipeline,
                    qsm_algorithm=qsm_algorithm,
                    dicom_outputs=outputs,
                    series_desc_prefix=prefix,
                    n_procs=n_procs,
                    fft_padding=fft_padding,
                    log_cb=lambda m: GLib.idle_add(self._append_log, m),
                    progress_cb=lambda f, t: GLib.idle_add(self._set_progress, f, t),
                    cancel_event=self.cancel_event,
                )
                GLib.idle_add(self._on_run_success, res)
            except Exception as exc:
                tb = traceback.format_exc()
                GLib.idle_add(self._on_run_error, str(exc), tb)

        self.worker_thread = threading.Thread(target=_worker, daemon=True)
        self.worker_thread.start()

    def _on_run_success(self, res):
        self._set_running(False)
        names = ", ".join(
            "Series #{0} ({1}, {2} imgs)".format(
                s["series_number"], s["series_description"], s["image_count"]
            )
            for s in res["imported_series"]
        )
        self.status_label.get_style_context().add_class("status-ok")
        self.status_label.set_text("Imported into GE DB: {0}".format(names))
        self._on_exam_changed(self.exam_combo)
        return False

    def _on_run_error(self, msg, tb):
        self._set_running(False)
        self._append_log("ERROR: " + msg)
        self._append_log(tb)
        self.status_label.get_style_context().add_class("status-err")
        self.status_label.set_text("Failed: " + msg)
        self.progress_bar.set_text("Failed")
        return False

    def _on_delete(self, _widget, _event):
        self.cancel_event.set()
        Gtk.main_quit()
        return False


def launch_gui(selection_file=None):
    win = QSMxTDataAppWindow(selection_file=selection_file)
    win.show_all()
    Gtk.main()
