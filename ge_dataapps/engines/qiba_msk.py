#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Thin GE SIGNAWorks wrapper for the unified neurodesk/webapps `qiba-msk` CLI.

Keeps strictly GE-specific DICOM I/O in `gedataapps`:
  1. Loads DESS (2-echo RSS) and multi-echo MAPSS T1rho (and optional MAPSS T2) from GE DB,
     extracting acquisition timings (`TriggerTime` / `EchoTime`) and `FrameOfReferenceUID`s.
  2. Writes standard NIfTI-1 volumes + `timings.json` and invokes the unified parity-verified
     `neurodesk/webapps` `qiba-msk` Rust CLI (`for-identity` or 6-DOF `rigid` registration,
     DOSMA `goyal_sagittal` ONNX segmentation, variable-projection Brent T1rho/T2 fitting).
  3. Parses `--report <file>`, stages all derived GE Classic MR DICOM series (`S01` Cartilage
     Labels, `S02` T1rho ms, optional `S03` T2 ms, `S04` 512x512 burned-in QC summary), and
     imports them into GE `dbexpress`.
"""

import codecs
from collections import deque
import json
import os
import selectors
import shutil
import signal
import struct
import subprocess
import tempfile
import time

import numpy as np
import pydicom

from .. import ge_db, manifest as manifest_mod, nifti_dicom
from .webapp_nifti import _load_report_artifacts


def _kill_proc_group(proc, pgid=None, grace_secs=0.5):
    """Send SIGTERM to the child process group, escalating to SIGKILL if any member survives."""
    if pgid is None:
        try:
            pgid = os.getpgid(proc.pid)
        except Exception:
            pgid = proc.pid

    def _signal_group(sig):
        try:
            os.killpg(pgid, sig)
            return
        except ProcessLookupError:
            return
        except Exception:
            pass
        try:
            if sig == signal.SIGTERM:
                proc.terminate()
            else:
                proc.kill()
        except Exception:
            pass

    def _group_alive():
        if proc.poll() is None:
            return True
        try:
            os.killpg(pgid, 0)
            return True
        except ProcessLookupError:
            return False
        except PermissionError:
            return True
        except Exception:
            return False

    _signal_group(signal.SIGTERM)
    deadline = time.monotonic() + max(0.0, float(grace_secs))
    if proc.poll() is None:
        remaining = max(0.0, deadline - time.monotonic())
        try:
            proc.wait(timeout=remaining)
        except Exception:
            pass

    while _group_alive() and time.monotonic() < deadline:
        time.sleep(min(0.05, max(0.0, deadline - time.monotonic())))

    if _group_alive():
        _signal_group(signal.SIGKILL)
        try:
            proc.wait(timeout=5)
        except Exception:
            pass


def _run_qiba_cli(cmd, timeout_secs=1800.0, cancel_event=None, log_cb=None):
    """Run qiba-msk CLI while continuously draining stdout/stderr to avoid pipe deadlocks."""
    proc = subprocess.Popen(
        cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        start_new_session=True,
    )
    try:
        pgid = os.getpgid(proc.pid)
    except Exception:
        pgid = proc.pid

    tail_lines = deque(maxlen=500)
    deadline = time.monotonic() + float(timeout_secs)
    timed_out = False
    cancelled = False

    def _emit_line(raw_line):
        ln = raw_line.rstrip("\r\n")
        if ln:
            tail_lines.append(ln)
            if log_cb:
                log_cb("  [qiba-msk] " + ln)

    decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
    pending = ""

    def _feed_bytes(chunk, final=False):
        nonlocal pending
        text = decoder.decode(chunk, final=final)
        if text:
            pending += text
            while True:
                idx = pending.find("\n")
                if idx == -1:
                    break
                _emit_line(pending[:idx])
                pending = pending[idx + 1:]
        if final and pending:
            _emit_line(pending)
            pending = ""

    sel = selectors.DefaultSelector()
    pipe_open = proc.stdout is not None
    pipe_fd = None
    if pipe_open:
        pipe_fd = proc.stdout.fileno()
        sel.register(pipe_fd, selectors.EVENT_READ)

    rc = None
    try:
        while True:
            if cancel_event is not None and cancel_event.is_set():
                cancelled = True
                _kill_proc_group(proc, pgid=pgid)
                break
            remaining = deadline - time.monotonic()
            if remaining <= 0.0:
                timed_out = True
                _kill_proc_group(proc, pgid=pgid)
                break

            wait_s = min(0.25, remaining)
            if pipe_open:
                events = sel.select(timeout=wait_s)
                if events:
                    chunk = os.read(pipe_fd, 65536)
                    if not chunk:
                        _feed_bytes(b"", final=True)
                        sel.unregister(pipe_fd)
                        pipe_open = False
                    else:
                        _feed_bytes(chunk, final=False)
                        continue
                if proc.poll() is not None:
                    while pipe_open and sel.select(timeout=0.0):
                        chunk = os.read(pipe_fd, 65536)
                        if not chunk:
                            _feed_bytes(b"", final=True)
                            sel.unregister(pipe_fd)
                            pipe_open = False
                            break
                        _feed_bytes(chunk, final=False)
                    if pipe_open:
                        _feed_bytes(b"", final=True)
                        sel.unregister(pipe_fd)
                        pipe_open = False
                    break
            else:
                try:
                    proc.wait(timeout=min(0.05, wait_s))
                    break
                except subprocess.TimeoutExpired:
                    pass
    finally:
        try:
            sel.close()
        except Exception:
            pass
        try:
            if proc.stdout is not None:
                proc.stdout.close()
        except Exception:
            pass
        if proc.poll() is None:
            _kill_proc_group(proc, pgid=pgid)
        try:
            rc = proc.wait(timeout=5)
        except Exception:
            rc = proc.poll()

    if cancelled:
        raise RuntimeError("Cancelled by user.")
    if timed_out:
        timeout_label = (
            str(int(timeout_secs))
            if float(timeout_secs).is_integer()
            else "{0:g}".format(float(timeout_secs))
        )
        raise RuntimeError("qiba-msk CLI timed out after {0}s".format(timeout_label))
    if rc != 0:
        raise RuntimeError("qiba-msk CLI failed (rc={0}):\n{1}".format(rc, "\n".join(tail_lines)))
    return rc


def _slice_sort_coord(ds):
    """Project ImagePositionPatient onto the slice normal (handles axial, sagittal, coronal, oblique)."""
    ipp = getattr(ds, "ImagePositionPatient", None)
    iop = getattr(ds, "ImageOrientationPatient", None)
    if ipp is not None and iop is not None and len(ipp) >= 3 and len(iop) >= 6:
        p = np.array([float(x) for x in ipp[:3]], dtype=np.float64)
        r = np.array([float(x) for x in iop[:3]], dtype=np.float64)
        c = np.array([float(x) for x in iop[3:6]], dtype=np.float64)
        return round(float(np.dot(p, np.cross(r, c))), 4)
    if ipp is not None and len(ipp) >= 3:
        return round(float(ipp[2]), 4)
    return float(getattr(ds, "InstanceNumber", 0))


def _build_stack_ras_affine_and_zooms(sorted_datasets):
    """Build 4x4 voxel (col, row, slice) -> RAS mm affine and (col_sp, row_sp, slice_sp) zooms."""
    ds0 = sorted_datasets[0]
    ps = [float(x) for x in getattr(ds0, "PixelSpacing", [1.0, 1.0])]
    row_sp, col_sp = ps[0], ps[1]
    iop = [float(x) for x in getattr(ds0, "ImageOrientationPatient", [1.0, 0.0, 0.0, 0.0, 1.0, 0.0])]
    row_vec = np.array(iop[0:3], dtype=np.float64)  # along increasing column index
    col_vec = np.array(iop[3:6], dtype=np.float64)  # along increasing row index
    ipp0 = np.array([float(x) for x in getattr(ds0, "ImagePositionPatient", [0.0, 0.0, 0.0])], dtype=np.float64)

    if len(sorted_datasets) >= 2 and hasattr(sorted_datasets[1], "ImagePositionPatient"):
        ipp1 = np.array([float(x) for x in sorted_datasets[1].ImagePositionPatient], dtype=np.float64)
        slice_step = ipp1 - ipp0
        slice_sp = float(np.linalg.norm(slice_step))
    else:
        slice_sp = 0.0
        slice_step = np.zeros(3, dtype=np.float64)

    if slice_sp <= 1e-6:
        slice_sp = float(getattr(ds0, "SpacingBetweenSlices", None) or getattr(ds0, "SliceThickness", 1.0) or 1.0)
        slice_step = np.cross(row_vec, col_vec) * slice_sp

    # NIfTI voxel axis order: (col, row, slice) -> LPS -> RAS (negate X, Y)
    aff_lps = np.eye(4, dtype=np.float64)
    aff_lps[:3, 0] = row_vec * col_sp
    aff_lps[:3, 1] = col_vec * row_sp
    aff_lps[:3, 2] = slice_step
    aff_lps[:3, 3] = ipp0
    aff_ras = aff_lps.copy()
    aff_ras[0, :] *= -1.0
    aff_ras[1, :] *= -1.0
    return aff_ras, (col_sp, row_sp, slice_sp)


def _write_nifti_f32(path, data_crs_or_crst, ras_affine, zooms):
    """Write a 3D (C, R, Z) or 4D (C, R, Z, T) float32 NIfTI-1 file using stdlib + NumPy."""
    arr = np.asarray(data_crs_or_crst, dtype="<f4")
    ndim = arr.ndim
    if ndim not in (3, 4):
        raise ValueError("Expected 3D or 4D array for NIfTI export, got shape {0}".format(arr.shape))
    dims = [ndim, arr.shape[0], arr.shape[1], arr.shape[2], arr.shape[3] if ndim == 4 else 1, 1, 1, 1]
    pixdim = [1.0, float(zooms[0]), float(zooms[1]), float(zooms[2]), 1.0, 0.0, 0.0, 0.0]

    hdr = bytearray(352)
    struct.pack_into("<i", hdr, 0, 348)
    struct.pack_into("<8h", hdr, 40, *dims)
    struct.pack_into("<h", hdr, 70, 16)  # NIFTI_TYPE_FLOAT32
    struct.pack_into("<h", hdr, 72, 32)  # bitpix
    struct.pack_into("<8f", hdr, 76, *pixdim)
    struct.pack_into("<f", hdr, 108, 352.0)  # vox_offset
    struct.pack_into("<f", hdr, 112, 1.0)  # scl_slope
    struct.pack_into("<f", hdr, 116, 0.0)  # scl_inter
    struct.pack_into("<h", hdr, 252, 0)  # qform_code
    struct.pack_into("<h", hdr, 254, 1)  # sform_code
    struct.pack_into("<4f", hdr, 280, *[float(x) for x in ras_affine[0]])
    struct.pack_into("<4f", hdr, 296, *[float(x) for x in ras_affine[1]])
    struct.pack_into("<4f", hdr, 312, *[float(x) for x in ras_affine[2]])
    hdr[344:348] = b"n+1\x00"

    with open(path, "wb") as fh:
        fh.write(hdr)
        fh.write(np.asfortranarray(arr).tobytes(order="F"))


def _load_multi_contrast_stack(dicom_files, timing_attr="TriggerTime"):
    """Load Classic MR multi-contrast slices grouped by (timing_value, normal-projected slice pos)."""
    groups = {}
    ref_slices = []
    ref_datasets = []
    for fp in dicom_files:
        ds = pydicom.dcmread(fp)
        t_val = getattr(ds, timing_attr, None)
        if t_val is None:
            t_val = getattr(ds, "EchoTime", 0.0)
        t_ms = round(float(t_val or 0.0), 4)
        s_key = _slice_sort_coord(ds)
        arr = ds.pixel_array.astype(np.float64)
        slope = float(getattr(ds, "RescaleSlope", 1.0))
        inter = float(getattr(ds, "RescaleIntercept", 0.0))
        arr = arr * slope + inter
        groups.setdefault(t_ms, []).append((s_key, int(getattr(ds, "InstanceNumber", 0)), arr, fp, ds))

    timings = sorted(groups.keys())
    volumes = []
    for idx, t_ms in enumerate(timings):
        sl = sorted(groups[t_ms], key=lambda x: (x[0], x[1]))
        # Transpose (R, C) -> (C, R) per slice so NIfTI voxel order is (col, row, slice)
        vol = np.stack([x[2].T for x in sl], axis=-1)
        volumes.append(vol)
        if idx == 0:
            ref_slices = [x[3] for x in sl]
            ref_datasets = [x[4] for x in sl]
    ras_affine, zooms = _build_stack_ras_affine_and_zooms(ref_datasets)
    for_uid = str(getattr(ref_datasets[0], "FrameOfReferenceUID", "") or "").strip()
    return np.array(timings, dtype=np.float64), np.stack(volumes, axis=-1), ref_slices, ref_datasets, ras_affine, zooms, for_uid


def find_qiba_cli(manifest, bundles_dir=None):
    """Locate the unified neurodesk/webapps `qiba-msk` executable."""
    env_bin = os.environ.get("NEURODESK_QIBA_MSK_BIN")
    if env_bin and os.path.isfile(env_bin):
        return env_bin
    cli_path = manifest_mod.find_optional_asset_path(manifest, "qiba-msk-cli", bundles_dir=bundles_dir)
    if cli_path:
        return cli_path
    base = bundles_dir or manifest_mod.BUNDLES_DIR
    for rel in (
        os.path.join("qiba-msk", "qiba-msk"),
        os.path.join("qiba-msk", "bin", "qiba-msk"),
    ):
        cand = os.path.join(base, rel)
        if os.path.isfile(cand) and os.access(cand, os.X_OK):
            return cand
    return shutil.which("qiba-msk")


def run(
    manifest,
    exam_info,
    role_series_map,
    resolved_options,
    bundles_dir=None,
    keep_workdir=False,
    log_cb=None,
    progress_cb=None,
    cancel_event=None,
):
    t0 = time.time()

    def _log(msg):
        if log_cb:
            log_cb(msg)

    def _prog(frac, msg):
        if progress_cb:
            progress_cb(frac, msg)

    dess_series = role_series_map.get("dess")
    t1rho_series = role_series_map.get("mapss_t1rho")
    t2_series = role_series_map.get("mapss_t2")
    if not dess_series or not t1rho_series:
        raise RuntimeError("QIBA MSK requires both DESS and MAPSS T1rho series.")

    qiba_cli = find_qiba_cli(manifest, bundles_dir=bundles_dir)
    if not qiba_cli:
        raise FileNotFoundError(
            "Unified neurodesk/webapps `qiba-msk` CLI binary not found. "
            "Install the `qiba-msk` archive via --install-archive or set NEURODESK_QIBA_MSK_BIN."
        )
    onnx_path = manifest_mod.find_asset_path(manifest, "dosma-goyal-sagittal-onnx", bundles_dir=bundles_dir)
    if not onnx_path:
        raise FileNotFoundError(
            "DOSMA goyal_sagittal.onnx not installed. Run: run_ge_dataapp --install-bundle qiba-msk"
        )

    registration = str(resolved_options.get("registration", "for-identity") or "for-identity")
    work_dir = tempfile.mkdtemp(prefix="gedataapp_qiba_msk_")
    try:
        _prog(0.10, "Loading DESS and MAPSS series from GE database...")
        dess_files = ge_db.get_series_dicom_files(dess_series)
        t1rho_files = ge_db.get_series_dicom_files(t1rho_series)
        dess_ts, dess_4d, dess_refs, _, dess_aff, dess_zooms, dess_for = _load_multi_contrast_stack(
            dess_files, timing_attr="EchoTime"
        )
        dess_rss = np.sqrt(np.sum(dess_4d ** 2, axis=-1))

        t1rho_ts, t1rho_4d, t1rho_refs, _, t1rho_aff, t1rho_zooms, t1rho_for = _load_multi_contrast_stack(
            t1rho_files, timing_attr="TriggerTime"
        )
        if len(t1rho_ts) < 3:
            raise RuntimeError("MAPSS T1rho requires >= 3 spin-lock contrasts, found {0}".format(len(t1rho_ts)))

        dess_nii = os.path.join(work_dir, "dess_rss.nii")
        t1rho_nii = os.path.join(work_dir, "mapss_t1rho.nii")
        _write_nifti_f32(dess_nii, dess_rss, dess_aff, dess_zooms)
        _write_nifti_f32(t1rho_nii, t1rho_4d, t1rho_aff, t1rho_zooms)

        if registration == "for-identity" and (not dess_for or not t1rho_for):
            raise RuntimeError(
                "Missing FrameOfReferenceUID on DESS or MAPSS T1rho series (required for --registration for-identity)."
            )
        timings_payload = {
            "t1rho_times_ms": [float(x) for x in t1rho_ts],
            "dess_for_uid": dess_for or None,
            "t1rho_for_uid": t1rho_for or None,
            "dess_echo_count": int(len(dess_ts)),
        }

        t2_nii = None
        t2_refs = None
        if t2_series:
            t2_files = ge_db.get_series_dicom_files(t2_series)
            t2_ts, t2_4d, t2_refs, _, t2_aff, t2_zooms, t2_for = _load_multi_contrast_stack(
                t2_files, timing_attr="EchoTime"
            )
            if len(t2_ts) >= 3:
                t2_nii = os.path.join(work_dir, "mapss_t2.nii")
                _write_nifti_f32(t2_nii, t2_4d, t2_aff, t2_zooms)
                timings_payload["t2_times_ms"] = [float(x) for x in t2_ts]
                timings_payload["t2_for_uid"] = t2_for

        timings_json = os.path.join(work_dir, "timings.json")
        with open(timings_json, "w", encoding="utf-8") as fh:
            json.dump(timings_payload, fh, indent=2)

        cli_out_dir = os.path.join(work_dir, "qiba_out")
        os.makedirs(cli_out_dir, exist_ok=True)
        report_json = os.path.join(work_dir, "qiba_report.json")
        cmd = [
            qiba_cli,
            "run",
            "--dess", dess_nii,
            "--mapss-t1rho", t1rho_nii,
            "--timings", timings_json,
            "--model", onnx_path,
            "--registration", registration,
            "--output-dir", cli_out_dir,
            "--report", report_json,
        ]
        if t2_nii:
            cmd.extend(["--mapss-t2", t2_nii])

        _prog(0.30, "Running unified neurodesk/webapps qiba-msk CLI ({0})...".format(registration))
        _log("Running: " + " ".join(cmd))
        _run_qiba_cli(cmd, timeout_secs=1800.0, cancel_event=cancel_event, log_cb=_log)

        art_by_role = _load_report_artifacts(report_json, cli_out_dir, "qiba-msk")

        labels_data = nifti_dicom.read_nifti(art_by_role["cartilage_labels"])["data"]
        t1rho_data = nifti_dicom.read_nifti(art_by_role["t1rho_map"])["data"]
        # Transpose NIfTI (C, R, Z) -> DICOM (R, C, Z)
        labels_rcz = np.transpose(np.rint(labels_data).astype(np.uint16), (1, 0, 2))
        t1rho_rcz = np.transpose(np.nan_to_num(t1rho_data, nan=0.0).astype(np.float64), (1, 0, 2))
        t2_rcz = None
        if "t2_map" in art_by_role and t2_refs:
            t2_data = nifti_dicom.read_nifti(art_by_role["t2_map"])["data"]
            t2_rcz = np.transpose(np.nan_to_num(t2_data, nan=0.0).astype(np.float64), (1, 0, 2))

        qc_lines = ["QIBA MSK CARTILAGE T1RHO SUMMARY ({0})".format(registration.upper())]
        if "metrics" in art_by_role and os.path.isfile(art_by_role["metrics"]):
            with open(art_by_role["metrics"], "r", encoding="utf-8") as fh:
                metrics = json.load(fh)
            for comp in metrics.get("t1rho_compartments", []):
                if comp.get("mean_ms") is not None:
                    qc_lines.append(
                        "{0}: N={1} MEAN={2:.1f} MS SD={3:.1f} MS".format(
                            comp.get("name", "?"),
                            comp.get("valid_fit_count", 0),
                            float(comp["mean_ms"]),
                            float(comp.get("std_ms") or 0.0),
                        )
                    )

        # Stage all derived DICOM series BEFORE importing any into GE DB
        existing = ge_db.list_series(exam_info["exam_id"])
        has_t2 = t2_rcz is not None and bool(t2_refs)
        allocated_snums = ge_db.allocate_series_numbers(existing, count=4 if has_t2 else 3)
        staged_imports = []

        def _stage_stack(vol_rcz, refs, ser_num, desc, encoding, slope=None, unit=None):
            d = os.path.join(work_dir, "ge_import", "series_{0}".format(ser_num))
            os.makedirs(d, exist_ok=True)
            slices = [vol_rcz[:, :, k] for k in range(vol_rcz.shape[2])]
            u16_list, meta = nifti_dicom._encode_pixels_and_window(slices, encoding, fixed_slope=slope, ucum_unit=unit)
            suid = pydicom.uid.generate_uid()
            for idx, (rf, u16) in enumerate(zip(refs, u16_list), 1):
                ds = pydicom.dcmread(rf, stop_before_pixels=True)
                nifti_dicom._finalize_dicom_slice(ds, u16, meta, suid, ser_num, desc, "DERIVED\\PRIMARY\\OTHER", "QIBA MSK (neurodesk/webapps)", idx)
                ds.save_as(os.path.join(d, "IM_{0:05d}.dcm".format(idx)), write_like_original=False)
            staged_imports.append((d, ser_num, desc, suid))

        _prog(0.75, "Staging QIBA MSK Cartilage Labels & T1rho/T2 GE Classic MR DICOMs...")
        _stage_stack(labels_rcz, t1rho_refs, allocated_snums[0], "QIBA MSK Cartilage Labels", "label-map")
        _stage_stack(t1rho_rcz, t1rho_refs, allocated_snums[1], "MAPSS T1rho (ms)", "quantitative-map", slope=0.01, unit="ms")
        next_qc = allocated_snums[2]
        if has_t2:
            _stage_stack(t2_rcz, t2_refs, allocated_snums[2], "MAPSS T2 (ms)", "quantitative-map", slope=0.01, unit="ms")
            next_qc = allocated_snums[3]

        qc_dir = os.path.join(work_dir, "ge_import", "series_{0}".format(next_qc))
        qc_res = nifti_dicom.write_burned_in_qc_report(
            labels_rcz, (t1rho_zooms[1], t1rho_zooms[0], t1rho_zooms[2]), t1rho_refs[0], qc_dir, next_qc,
            "QIBA MSK QC Report", "QIBA MSK QC REPORT", extra_lines=qc_lines,
        )
        staged_imports.append((qc_dir, next_qc, "QIBA MSK QC Report", qc_res["series_uid"]))

        _prog(0.88, "Importing staged QIBA MSK series into GE DB...")
        imported = []
        for d, ser_num, desc, suid in staged_imports:
            inst = ge_db.install_dicom_dir(
                d, log_cb=_log, exam_id=exam_info["exam_id"], expected_series_uid=suid,
            )
            imported.append({
                "series_number": ser_num,
                "series_description": desc,
                "series_uid": suid,
                "image_count": inst["installed_count"],
            })

        updated = ge_db.list_series(exam_info["exam_id"])
        uids = set(s["series_uid"] for s in imported)
        verified = [s for s in updated if s.get("series_uid") in uids]
        elapsed = time.time() - t0
        _prog(1.0, "Complete! Imported {0} QIBA MSK series ({1:.1f}s)".format(len(verified), elapsed))
        return {
            "app_id": "qiba-msk",
            "exam_id": exam_info["exam_id"],
            "imported_series": imported,
            "verified_db_series": verified,
            "elapsed_seconds": elapsed,
        }
    finally:
        if not keep_workdir:
            shutil.rmtree(work_dir, ignore_errors=True)
