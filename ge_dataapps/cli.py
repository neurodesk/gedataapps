#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Unified CLI & GUI entrypoint for all 15 Neurodesk GE SIGNAWorks Data Apps."""

import argparse
import json
import os
import sys

from . import __version__, ge_db, manifest as manifest_mod, scanner_descriptor


def _parse_kv_list(items):
    out = {}
    for item in items or []:
        if "=" not in item:
            raise ValueError("Expected key=value, got: {0!r}".format(item))
        k, v = item.split("=", 1)
        out[k.strip()] = v.strip()
    return out


def _resolve_exam_and_roles(manifest, args):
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
    role_map = ge_db.auto_assign_roles(manifest, series_list, sel["image_set_ids"])

    # Apply explicit --series (for single-input apps) or --role role=series_num overrides
    role_overrides = _parse_kv_list(args.role)
    if args.series is not None:
        primary_role = next(iter(role_map.keys()), "primary")
        role_overrides.setdefault(primary_role, str(args.series))
    if getattr(args, "complex_series", None) is not None:
        role_overrides["complex"] = str(args.complex_series)
    if args.mag_series is not None:
        role_overrides["magnitude"] = str(args.mag_series)
    if args.phase_series is not None:
        role_overrides["phase"] = str(args.phase_series)
    if args.real_series is not None:
        role_overrides["real"] = str(args.real_series)
    if args.imag_series is not None:
        role_overrides["imaginary"] = str(args.imag_series)

    # For QSMxT, avoid leaking auto-assigned conflicting roles when user specifies explicit overrides
    if manifest.get("id") == "qsmxt" and role_overrides:
        if "complex" in role_overrides:
            for k in ("magnitude", "phase", "real", "imaginary"):
                if k not in role_overrides:
                    role_map[k] = None
        elif ("real" in role_overrides or "imaginary" in role_overrides) and "phase" not in role_overrides:
            role_map["complex"] = None
            role_map["phase"] = None
            if "magnitude" not in role_overrides and args.series is None:
                role_map["magnitude"] = None
        elif "phase" in role_overrides and "real" not in role_overrides and "imaginary" not in role_overrides:
            role_map["complex"] = None
            role_map["real"] = None
            role_map["imaginary"] = None
        elif ("magnitude" in role_overrides or args.series is not None) and not any(k in role_overrides for k in ("phase", "real", "imaginary")):
            role_map["complex"] = None
            role_map["phase"] = None
            role_map["real"] = None
            role_map["imaginary"] = None

    for rid, spec in role_overrides.items():
        spec_s = str(spec)
        # Match DICOM SeriesNumber (dcm_series_id) across all series before falling back to internal image_set_id
        match = next((s for s in series_list if str(s["dcm_series_id"]) == spec_s), None)
        if match is None:
            match = next((s for s in series_list if str(s["image_set_id"]) == spec_s), None)
        if match is None:
            raise RuntimeError("Series '{0}' for role '{1}' not found in Exam {2}".format(spec, rid, exam_info["exam_id"]))
        role_map[rid] = match

    return exam_info, role_map


def main(argv=None):
    parser = argparse.ArgumentParser(
        prog="run_ge_dataapp",
        description="Unified Neurodesk GE SIGNAWorks Data Apps (15 MRI processing apps).",
    )
    parser.add_argument("--version", action="version", version="%(prog)s " + __version__)
    parser.add_argument("--app", default=None, help="App ID (e.g., qsmxt, n4, degibbs, brain-extraction, synthseg, probe, ...).")
    parser.add_argument("--bundles-dir", default=None, help="Override bundles directory.")
    parser.add_argument("--list-apps", action="store_true", help="List all declared Neurodesk GE Data Apps and exit.")
    parser.add_argument("--list-db", action="store_true", help="List exams and series in GE dbexpress and exit.")
    parser.add_argument("--install-bundle", default=None, help="Download & SHA-256 verify Linux x64 bundle for an app ID (or 'all').")
    parser.add_argument("--install-archive", default=None, help="Verify and install an untouched neurodesk/webapps linux-x64 CLI archive (.tar.gz).")
    parser.add_argument("--catalog", default=None, help="Path to signed scanner-catalog.json (for --install-archive).")
    parser.add_argument("--catalog-sig", default=None, help="Path to Ed25519 scanner-catalog.json.sig (for --install-archive).")
    parser.add_argument("--pubkey", default=None, help="Path to Ed25519 public key PEM (for --install-archive).")
    parser.add_argument("--allow-unverified", action="store_true", help="Developer only: allow --install-archive without a signed catalog.")
    parser.add_argument("--register", action="store_true", help="Register installed app dynamically in GE Nuevo Browser.")
    parser.add_argument("--site-config", default=None, help="Path to site-config.json (series naming hints and timing overrides).")
    parser.add_argument("--force-install", action="store_true", help="Re-download bundle assets even if already present.")
    parser.add_argument("--self-check", default=None, help="Run self-check for an app ID (or 'all').")
    parser.add_argument("--cli", action="store_true", help="Run headless from command line instead of launching GTK3 GUI.")
    parser.add_argument("--selection-file", default=None, help="Path to GE Nuevo $SDC_SELECTION_FILE.")
    parser.add_argument("--exam", default=None, help="GE exam_id or DICOM Exam ID.")
    parser.add_argument("--series", default=None, help="DICOM SeriesNumber or image_set_id for single-input apps.")
    parser.add_argument("--role", action="append", default=[], help="Explicit role assignment: role_id=series_number (repeatable).")
    parser.add_argument("--opt", action="append", default=[], help="App option override: key=value (repeatable).")
    # Backwards-compatible QSMxT shortcuts
    parser.add_argument("--complex-series", default=None, help="QSMxT combined complex / GE SWAN series number.")
    parser.add_argument("--mag-series", default=None, help="QSMxT magnitude (or combined complex) series number.")
    parser.add_argument("--phase-series", default=None, help="QSMxT phase series number.")
    parser.add_argument("--real-series", default=None, help="QSMxT real series number (for GE Real/Imaginary pairs).")
    parser.add_argument("--imag-series", default=None, help="QSMxT imaginary series number (for GE Real/Imaginary pairs).")
    parser.add_argument("--pipeline", default=None, help="QSMxT pipeline preset shortcut.")
    parser.add_argument("--qsm-algorithm", default=None, help="QSMxT inversion algorithm shortcut.")
    parser.add_argument("--fft-padding", action="store_true", help="QSMxT FFT padding shortcut.")
    parser.add_argument("--n-procs", type=int, default=min(4, os.cpu_count() or 4), help="CPU thread count.")
    parser.add_argument("--keep-workdir", action="store_true", help="Keep temporary work directory.")
    parser.add_argument("--log-dir", default=None, help="Directory for per-run processing log files (default: <install_dir>/logs or $GE_DATAAPPS_LOG_DIR).")
    parser.add_argument("--log-file", default=None, help="Explicit file path for this processing run's log.")
    parser.add_argument("--no-log-file", action="store_true", help="Disable writing a per-run processing log file.")
    parser.add_argument("positional", nargs="*", help="Optional positional argument (e.g., SDC_SELECTION_FILE=...).")

    args = parser.parse_args(argv)

    if args.selection_file is None and args.positional:
        first = args.positional[0]
        if "SDC_SELECTION_FILE" in first:
            args.selection_file = first.split("=", 1)[1] if "=" in first else os.environ.get("SDC_SELECTION_FILE", "/usr/tmp/sdc_selection")
        elif os.path.isfile(first):
            args.selection_file = first

    if args.install_archive:
        pubkey_pem = None
        if args.pubkey:
            with open(args.pubkey, "r", encoding="utf-8") as fh:
                pubkey_pem = fh.read()
        bundles_dir = args.bundles_dir or manifest_mod.BUNDLES_DIR
        install_root = os.path.dirname(os.path.abspath(bundles_dir))
        res = scanner_descriptor.install_webapps_archive(
            archive_path=args.install_archive,
            bundles_dir=bundles_dir,
            catalog_path=args.catalog,
            sig_path=args.catalog_sig,
            pubkey_pem=pubkey_pem,
            allow_unverified=args.allow_unverified,
            bin_dir=os.path.join(install_root, "bin"),
            launcher_path=os.path.join(install_root, "run_ge_dataapp"),
            register_ge=args.register,
            log_cb=lambda m: print(m, flush=True),
        )
        print(json.dumps(res, indent=2))
        return 0

    if args.list_apps:
        rows = []
        for m in manifest_mod.load_all_manifests(bundles_dir=args.bundles_dir, site_config_path=args.site_config):
            ready = True
            if "webapp" in m:
                ready = manifest_mod.find_asset_path(m, m["webapp"]["cli_asset_id"], bundles_dir=args.bundles_dir) is not None
            elif m["id"] == "qsmxt":
                ready = manifest_mod.find_asset_path(m, "qsmxt", bundles_dir=args.bundles_dir) is not None
            elif m["id"] == "qiba-msk":
                ready = (
                    manifest_mod.find_asset_path(m, "dosma-goyal-sagittal-onnx", bundles_dir=args.bundles_dir) is not None
                    and manifest_mod.find_optional_asset_path(m, "qiba-msk-cli", bundles_dir=args.bundles_dir) is not None
                )
            rows.append({
                "id": m["id"],
                "ge_name": m["ge"]["app_name"],
                "description": m["ge"]["description"],
                "engine": "webapp" if "webapp" in m else m["id"],
                "bundle_installed": ready,
                "outputs": [o["id"] for o in m.get("outputs", [])],
            })
        print(json.dumps(rows, indent=2))
        return 0

    if args.install_bundle:
        targets = manifest_mod.list_app_ids() if args.install_bundle == "all" else [a.strip() for a in args.install_bundle.split(",")]
        for aid in targets:
            print("=== Installing bundle: {0} ===".format(aid), flush=True)
            manifest_mod.install_bundle(aid, bundles_dir=args.bundles_dir, force=args.force_install)
        return 0

    if args.self_check:
        targets = manifest_mod.list_app_ids(bundles_dir=args.bundles_dir) if args.self_check == "all" else [a.strip() for a in args.self_check.split(",")]
        results = [manifest_mod.run_self_check(aid, bundles_dir=args.bundles_dir) for aid in targets]
        print(json.dumps(results, indent=2))
        return 0 if all(r["ok"] for r in results) else 1

    if args.list_db:
        exams = ge_db.list_exams()
        out = []
        for ex in exams:
            ec = dict(ex)
            ec["series"] = ge_db.list_series(ex["exam_id"])
            out.append(ec)
        print(json.dumps(out, indent=2))
        return 0

    # Launch GTK3 GUI unless --cli or explicit headless selection flags were passed
    headless = args.cli or any([
        args.exam, args.series, args.role,
        args.complex_series, args.mag_series, args.phase_series, args.real_series, args.imag_series,
    ])
    if not headless:
        from .gui import launch_gui

        launch_gui(
            initial_app_id=args.app,
            selection_file=args.selection_file,
            bundles_dir=args.bundles_dir,
            log_dir=args.log_dir,
            log_file=args.log_file,
            save_log=(not args.no_log_file),
        )
        return 0

    app_id = args.app or "probe"
    m = manifest_mod.load_manifest(app_id, bundles_dir=args.bundles_dir, site_config_path=args.site_config)
    opt_overrides = _parse_kv_list(args.opt)
    if args.pipeline is not None:
        opt_overrides["pipeline"] = args.pipeline
    if args.qsm_algorithm is not None:
        opt_overrides["qsm_algorithm"] = args.qsm_algorithm
    if args.fft_padding:
        opt_overrides["fft_padding"] = "true"
    resolved_opts = manifest_mod.resolve_options(m, opt_overrides)

    exam_info, role_map = _resolve_exam_and_roles(m, args)
    from .engines import run_app

    res = run_app(
        manifest=m,
        exam_info=exam_info,
        role_series_map=role_map,
        resolved_options=resolved_opts,
        n_procs=args.n_procs,
        bundles_dir=args.bundles_dir,
        keep_workdir=args.keep_workdir,
        log_cb=lambda msg: print(msg, flush=True),
        progress_cb=lambda f, t: print("[{0:3d}%] {1}".format(int(f * 100), t), flush=True),
        log_dir=args.log_dir,
        log_file=args.log_file,
        save_log=(not args.no_log_file),
    )
    print("\n=== Neurodesk GE Data App Summary ({0}) ===".format(app_id))
    print(json.dumps(res, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
