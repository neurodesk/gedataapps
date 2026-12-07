#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Native GE DICOM Tag & Geometry Probe engine (Phase 0 scanner commissioning)."""

import json
import os
import tempfile
import time

import pydicom

from .. import ge_db


def _safe_float_list(val):
    if val is None:
        return None
    try:
        return [float(x) for x in val]
    except Exception:
        try:
            return [float(val)]
        except Exception:
            return None


def probe_series(series_info):
    files = ge_db.get_series_dicom_files(series_info)
    echo_times = set()
    trigger_times = set()
    inversion_times = set()
    rescale_pairs = set()
    sop_classes = set()
    image_types = set()
    frame_of_ref_uids = set()
    ge_img_types = set()
    rows = cols = bits_stored = pixel_rep = None
    pixel_spacing = slice_thickness = manufacturer = model = None

    for fp in files:
        ds = pydicom.dcmread(fp, stop_before_pixels=True)
        sop_classes.add(str(getattr(ds, "SOPClassUID", "")))
        if hasattr(ds, "EchoTime") and ds.EchoTime is not None:
            echo_times.add(round(float(ds.EchoTime), 4))
        if hasattr(ds, "TriggerTime") and ds.TriggerTime is not None:
            trigger_times.add(round(float(ds.TriggerTime), 4))
        if hasattr(ds, "InversionTime") and ds.InversionTime is not None:
            inversion_times.add(round(float(ds.InversionTime), 4))
        if hasattr(ds, "RescaleSlope") or hasattr(ds, "RescaleIntercept"):
            rescale_pairs.add((
                str(getattr(ds, "RescaleSlope", "")),
                str(getattr(ds, "RescaleIntercept", "")),
            ))
        if hasattr(ds, "ImageType"):
            image_types.add("\\".join(str(x) for x in ds.ImageType))
        if hasattr(ds, "FrameOfReferenceUID"):
            frame_of_ref_uids.add(str(ds.FrameOfReferenceUID))
        ge_tag = ds.get((0x0043, 0x102F), None)
        if ge_tag is not None:
            val = ge_tag.value
            if isinstance(val, bytes) and len(val) >= 2:
                val = int.from_bytes(val[:2], byteorder="little")
            ge_img_types.add(str(val))
        if rows is None:
            rows = int(getattr(ds, "Rows", 0) or 0)
            cols = int(getattr(ds, "Columns", 0) or 0)
            bits_stored = int(getattr(ds, "BitsStored", 0) or 0)
            pixel_rep = int(getattr(ds, "PixelRepresentation", 0) or 0)
            pixel_spacing = _safe_float_list(getattr(ds, "PixelSpacing", None))
            slice_thickness = float(getattr(ds, "SliceThickness", 0) or 0)
            manufacturer = str(getattr(ds, "Manufacturer", ""))
            model = str(getattr(ds, "ManufacturerModelName", ""))

    return {
        "image_set_id": series_info["image_set_id"],
        "series_number": series_info["dcm_series_id"],
        "detected_role": series_info.get("role"),
        "image_count": len(files),
        "sop_classes": sorted(sop_classes),
        "storage_kind": "enhanced-mr" if any("1.2.840.10008.5.1.4.1.1.4.1" in s for s in sop_classes) else "classic-mr",
        "matrix": [rows, cols],
        "bits_stored": bits_stored,
        "pixel_representation": pixel_rep,
        "pixel_spacing_mm": pixel_spacing,
        "slice_thickness_mm": slice_thickness,
        "manufacturer": manufacturer,
        "model": model,
        "image_types": sorted(image_types),
        "ge_private_0043_102f": sorted(ge_img_types),
        "echo_times_ms": sorted(echo_times),
        "trigger_times_ms": sorted(trigger_times),
        "inversion_times_ms": sorted(inversion_times),
        "distinct_rescale_pairs": [list(p) for p in sorted(rescale_pairs)],
        "frame_of_reference_count": len(frame_of_ref_uids),
    }


def run(
    manifest,
    exam_info,
    role_series_map,
    resolved_options,
    log_cb=None,
    progress_cb=None,
):
    """Run de-identified GE DICOM probe across all series in the selected exam."""
    t0 = time.time()

    def _log(msg):
        if log_cb:
            log_cb(msg)

    def _prog(frac, msg):
        if progress_cb:
            progress_cb(frac, msg)

    _prog(0.1, "Inspecting DICOM metadata across Exam {0}...".format(exam_info["dcm_exam_id"]))
    all_series = ge_db.list_series(exam_info["exam_id"])
    probed = []
    for idx, s in enumerate(all_series):
        _prog(0.15 + 0.75 * ((idx + 1) / max(1, len(all_series))), "Probing Series #{0}...".format(s["dcm_series_id"]))
        entry = probe_series(s)
        probed.append(entry)
        _log("Series #{num}: {kind} | {cnt} imgs | {mat} | TE={te}ms | {it}".format(
            num=entry["series_number"],
            kind=entry["storage_kind"],
            cnt=entry["image_count"],
            mat=entry["matrix"],
            te=entry["echo_times_ms"],
            it=entry["image_types"],
        ))

    report = {
        "probe_version": manifest["version"],
        "exam_id": exam_info["exam_id"],
        "dcm_exam_id": exam_info["dcm_exam_id"],
        "series_count": len(probed),
        "series": probed,
    }

    out_dir = os.path.join(tempfile.gettempdir(), "ge_neurodesk_probes")
    os.makedirs(out_dir, exist_ok=True)
    probe_path = os.path.join(out_dir, "dicom-probe-exam{0}.json".format(exam_info["exam_id"]))
    with open(probe_path, "w", encoding="utf-8") as fh:
        json.dump(report, fh, indent=2)

    elapsed = time.time() - t0
    _log("De-identified GE DICOM probe written to: " + probe_path)
    _prog(1.0, "Probe complete ({0} series, {1:.1f}s)".format(len(probed), elapsed))

    return {
        "app_id": "probe",
        "exam_id": exam_info["exam_id"],
        "dcm_exam_id": exam_info["dcm_exam_id"],
        "probe_json_path": probe_path,
        "report": report,
        "imported_series": [],
        "verified_db_series": [],
        "elapsed_seconds": elapsed,
    }
