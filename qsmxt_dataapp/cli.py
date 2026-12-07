#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Unified CLI & GUI entrypoint for the QSMxT GE SIGNAWorks Data App."""

import argparse
import json
import os
import sys

from . import __version__, ge_db, qsmxt_runner


def _resolve_exam_and_series(args):
    exams = ge_db.list_exams()
    if not exams:
        raise RuntimeError("No exams found in GE Image Database (dbexpress).")

    sel = ge_db.parse_selection_file(args.selection_file)

    exam_info = None
    if args.exam is not None:
        for e in exams:
            if str(e["exam_id"]) == str(args.exam) or str(e["dcm_exam_id"]) == str(args.exam):
                exam_info = e
                break
        if exam_info is None:
            raise RuntimeError("Exam '{0}' not found in GE database.".format(args.exam))
    elif sel["exam_id"] is not None:
        exam_info = next((e for e in exams if e["exam_id"] == sel["exam_id"]), None)
    elif sel["study_uid"]:
        exam_info = next((e for e in exams if e["exam_uid"] == sel["study_uid"]), None)

    if exam_info is None:
        exam_info = exams[0]

    series_list = ge_db.list_series(exam_info["exam_id"])
    if not series_list:
        raise RuntimeError("No series found for Exam {0}.".format(exam_info["exam_id"]))

    auto_mag, auto_phase = ge_db.auto_select_mag_phase(series_list, sel["image_set_ids"])

    def _find_series(spec, fallback, label):
        if spec is None:
            if fallback is None:
                raise RuntimeError("Could not auto-detect {0} series in Exam {1}.".format(label, exam_info["exam_id"]))
            return fallback
        for s in series_list:
            if str(s["dcm_series_id"]) == str(spec) or str(s["image_set_id"]) == str(spec):
                return s
        raise RuntimeError("{0} series '{1}' not found in Exam {2}.".format(label, spec, exam_info["exam_id"]))

    mag_series = _find_series(args.mag_series, auto_mag, "Magnitude")
    phase_series = _find_series(args.phase_series, auto_phase, "Phase")
    return exam_info, mag_series, phase_series


def main(argv=None):
    parser = argparse.ArgumentParser(
        prog="run_qsmxt_dataapp",
        description="QSMxT GE SIGNAWorks Data App (GUI and headless CLI).",
    )
    parser.add_argument("--version", action="version", version="%(prog)s " + __version__)
    parser.add_argument(
        "--cli",
        action="store_true",
        help="Run headless from the command line instead of launching the GTK3 GUI.",
    )
    parser.add_argument(
        "--list-db",
        action="store_true",
        help="List all exams and series in the GE Image Database and exit.",
    )
    parser.add_argument(
        "--selection-file",
        default=None,
        help="Path to GE Nuevo $SDC_SELECTION_FILE.",
    )
    parser.add_argument(
        "--exam",
        default=None,
        help="GE exam_id or DICOM Exam/Study ID (defaults to selection or latest exam).",
    )
    parser.add_argument(
        "--mag-series",
        default=None,
        help="DICOM SeriesNumber or internal image_set_id for Magnitude (auto-detected if omitted).",
    )
    parser.add_argument(
        "--phase-series",
        default=None,
        help="DICOM SeriesNumber or internal image_set_id for Phase (auto-detected if omitted).",
    )
    parser.add_argument(
        "--pipeline",
        default="qsmxt-defaults",
        help="QSMxT pipeline preset (default: qsmxt-defaults).",
    )
    parser.add_argument(
        "--qsm-algorithm",
        default="rts",
        help="QSM dipole inversion algorithm (default: rts; use 'default' for pipeline default).",
    )
    parser.add_argument(
        "--outputs",
        default="chimap",
        help="Comma-separated QSMxT DICOM outputs to import (default: chimap).",
    )
    parser.add_argument(
        "--series-prefix",
        default="QSMxT",
        help="SeriesDescription prefix for imported QSM series (default: QSMxT).",
    )
    parser.add_argument(
        "--n-procs",
        type=int,
        default=min(4, os.cpu_count() or 4),
        help="Number of CPU threads for QSMxT.",
    )
    parser.add_argument(
        "--fft-padding",
        action="store_true",
        help="Enable QSMxT --fft-padding for faster FFT stages.",
    )
    parser.add_argument(
        "--keep-workdir",
        action="store_true",
        help="Keep temporary working directory after completion.",
    )
    parser.add_argument(
        "positional",
        nargs="*",
        help="Optional positional argument (e.g., SDC_SELECTION_FILE passed by GE Browser).",
    )

    args = parser.parse_args(argv)

    # GE Nuevo Browser sometimes passes SDC_SELECTION_FILE as positional arg
    if args.selection_file is None and args.positional:
        first = args.positional[0]
        if "SDC_SELECTION_FILE" in first:
            args.selection_file = os.environ.get("SDC_SELECTION_FILE", "/usr/tmp/sdc_selection")
        elif os.path.isfile(first):
            args.selection_file = first

    if args.list_db:
        exams = ge_db.list_exams()
        out = []
        for ex in exams:
            ex_copy = dict(ex)
            ex_copy["series"] = ge_db.list_series(ex["exam_id"])
            out.append(ex_copy)
        print(json.dumps(out, indent=2))
        return 0

    if not args.cli and not (args.exam or args.mag_series or args.phase_series):
        from .gui import launch_gui

        launch_gui(selection_file=args.selection_file)
        return 0

    exam_info, mag_series, phase_series = _resolve_exam_and_series(args)
    res = qsmxt_runner.run_qsmxt_pipeline(
        exam_info=exam_info,
        mag_series=mag_series,
        phase_series=phase_series,
        pipeline=args.pipeline,
        qsm_algorithm=args.qsm_algorithm,
        dicom_outputs=args.outputs,
        series_desc_prefix=args.series_prefix,
        n_procs=args.n_procs,
        fft_padding=args.fft_padding,
        keep_workdir=args.keep_workdir,
        log_cb=lambda m: print(m, flush=True),
        progress_cb=lambda f, t: print("[{0:3d}%] {1}".format(int(f * 100), t), flush=True),
    )
    print("\n=== QSMxT GE Data App Summary ===")
    print(json.dumps(res, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
