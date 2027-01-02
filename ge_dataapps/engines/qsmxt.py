#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""QSMxT engine for the unified GE SIGNAWorks Data Apps framework."""

import glob
import json
import os
import shutil
import subprocess
import tempfile
import time

import numpy as np
import pydicom
from pydicom.uid import ExplicitVRLittleEndian, generate_uid

from .. import ge_db, host_tools, manifest as manifest_mod, nifti_dicom

STAGE_PROGRESS = [
    ("Loading NIfTI metadata", 0.18, "Loading NIfTI metadata..."),
    ("Converting real/imaginary", 0.21, "Converting Real/Imaginary to Magnitude/Phase..."),
    ("Rescaling phase", 0.24, "Rescaling phase to radians..."),
    ("Complex to magnitude/phase complete", 0.26, "Complex to Magnitude/Phase complete"),
    ("Correcting the magnitude for inhomogeneity", 0.28, "Correcting magnitude inhomogeneity..."),
    ("Creating mask", 0.30, "Computing brain mask..."),
    ("Brain mask complete", 0.38, "Brain mask complete"),
    ("Computing SWI", 0.40, "Computing CLEAR-SWI..."),
    ("SWI complete", 0.42, "SWI complete"),
    ("Computing R2*/T2* maps", 0.43, "Computing T2*/R2* maps (ARLO)..."),
    ("T2* and R2* complete", 0.44, "T2*/R2* maps complete"),
    ("Phase unwrapping", 0.45, "Unwrapping phase (ROMEO)..."),
    ("Field map complete", 0.52, "Field map complete"),
    ("Background field removal", 0.58, "Removing background field..."),
    ("Background-field removal complete", 0.70, "Background removal complete"),
    ("TGV-QSM reconstruction", 0.65, "Running single-step TGV-QSM..."),
    ("TGV-QSM complete", 0.86, "TGV-QSM complete"),
    ("Dipole inversion", 0.74, "Running dipole inversion..."),
    ("Dipole inversion complete", 0.86, "Dipole inversion complete"),
    ("Exporting DICOM", 0.89, "Exporting QSM DICOMs..."),
    ("DICOM export", 0.91, "DICOM export complete"),
]


def _link_or_copy(src, dst):
    """Physically copy source DICOM out of GE's image pool (strict read-only isolation)."""
    shutil.copy2(src, dst)


def _run_dcm2niix(dcm2niix, dicom_dir, out_dir, prefix, log_cb=None):
    os.makedirs(out_dir, exist_ok=True)
    cmd = [dcm2niix, "-z", "n", "-b", "y", "-f", prefix, "-o", out_dir, dicom_dir]
    if log_cb:
        log_cb("Running: " + " ".join(cmd))
    proc = subprocess.Popen(
        cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        universal_newlines=True,
        encoding="utf-8",
        errors="replace",
    )
    stdout, _ = proc.communicate(timeout=600)
    if log_cb:
        for line in stdout.splitlines():
            if line.strip():
                log_cb("  [dcm2niix] " + line)
    if proc.returncode != 0:
        raise RuntimeError("dcm2niix failed (rc={0}):\n{1}".format(proc.returncode, stdout))

    pairs = []
    for nii in sorted(glob.glob(os.path.join(out_dir, "*.nii"))):
        js = nii[:-4] + ".json"
        meta = {}
        if os.path.isfile(js):
            with open(js, "r", encoding="utf-8") as fh:
                meta = json.load(fh)
        pairs.append((int(meta.get("EchoNumber", 0) or 0), float(meta.get("EchoTime", 0.0) or 0.0), nii, js, meta))
    pairs.sort(key=lambda x: (x[1], x[0], x[2]))
    if not pairs:
        raise RuntimeError("dcm2niix produced no NIfTI files for " + dicom_dir)
    return pairs


def _classify_nifti_part(nii_path, meta, fallback_role=None):
    """Classify a dcm2niix NIfTI volume as 'mag', 'phase', 'real', or 'imag'."""
    img_type = meta.get("ImageType", [])
    if isinstance(img_type, str):
        tokens = [t.strip().upper() for t in img_type.replace("/", "\\").split("\\") if t.strip()]
    elif isinstance(img_type, list):
        tokens = [str(t).strip().upper() for t in img_type if str(t).strip()]
    else:
        tokens = []

    if "REAL" in tokens or "R" in tokens:
        return "real"
    if "IMAGINARY" in tokens or "I" in tokens:
        return "imag"
    if "PHASE" in tokens or "P" in tokens or "PHASE MAP" in tokens:
        return "phase"
    if "MAGNITUDE" in tokens or "M" in tokens:
        return "mag"

    stem = os.path.basename(nii_path).lower()
    if stem.endswith(".nii"):
        stem = stem[:-4]
    if stem.endswith("_real") or "_real_" in stem:
        return "real"
    if stem.endswith("_imaginary") or stem.endswith("_imag") or "_imaginary_" in stem:
        return "imag"
    if stem.endswith("_ph") or stem.endswith("_phase") or "_phase_" in stem:
        return "phase"

    role_map = {
        "real": "real",
        "imaginary": "imag",
        "phase": "phase",
        "magnitude": "mag",
    }
    if fallback_role in role_map:
        return role_map[fallback_role]
    return "mag"


def _pair_echoes(list_a, list_b):
    """Align multi-echo tuples between two MR signal parts (e.g. real/imag or mag/phase)."""
    sorted_a = sorted(list_a, key=lambda x: (x[1], x[0], x[2]))
    sorted_b = sorted(list_b, key=lambda x: (x[1], x[0], x[2]))

    a_nums = [x[0] for x in sorted_a]
    b_nums = [x[0] for x in sorted_b]
    if (
        all(n > 0 for n in a_nums)
        and all(n > 0 for n in b_nums)
        and len(set(a_nums)) == len(a_nums)
        and len(set(b_nums)) == len(b_nums)
    ):
        a_by_num = {x[0]: x for x in sorted_a}
        b_by_num = {x[0]: x for x in sorted_b}
        common = sorted(set(a_by_num.keys()) & set(b_by_num.keys()), key=lambda n: (a_by_num[n][1], n))
        if common:
            return [(a_by_num[n], b_by_num[n]) for n in common]

    n_echoes = min(len(sorted_a), len(sorted_b))
    return [(sorted_a[i], sorted_b[i]) for i in range(n_echoes)]


def _write_bids_volume(src_nii, meta, ref_ds, anat_dir, stem, part_kind):
    """Copy a NIfTI and write a BIDS JSON sidecar with preserved study UIDs and ImageType part token."""
    shutil.copy2(src_nii, os.path.join(anat_dir, stem + ".nii"))
    sc = dict(meta)
    for k in ("StudyInstanceUID", "FrameOfReferenceUID", "StudyDate", "StudyTime"):
        val = getattr(ref_ds, k, None)
        if val and k not in sc:
            sc[k] = str(val)
    it = sc.get("ImageType", [])
    if isinstance(it, list):
        up = [str(t).upper() for t in it]
        if part_kind == "phase" and "P" not in up and "PHASE" not in up:
            sc["ImageType"] = it + ["P"]
        elif part_kind == "mag" and "M" not in up and "MAGNITUDE" not in up:
            sc["ImageType"] = it + ["M"]
        elif part_kind == "real" and "R" not in up and "REAL" not in up:
            sc["ImageType"] = it + ["REAL"]
        elif part_kind == "imag" and "I" not in up and "IMAGINARY" not in up:
            sc["ImageType"] = it + ["IMAGINARY"]
    with open(os.path.join(anat_dir, stem + ".json"), "w", encoding="utf-8") as fh:
        json.dump(sc, fh, indent=2)


def _classify_exported_output(dir_name):
    """Classify a QSMxT exported DICOM directory ('chimap', 'swi', 'minip', 't2starmap', 'r2starmap', 'other')."""
    fl = os.path.basename(dir_name).lower()
    if "minip" in fl:
        return "minip"
    if "swi" in fl:
        return "swi"
    if "t2star" in fl:
        return "t2starmap"
    if "r2star" in fl:
        return "r2starmap"
    if "chimap" in fl or "qsm" in fl:
        return "chimap"
    return "other"


def _find_matching_nifti(out_dir, output_kind):
    """Locate the unquantized float32 NIfTI produced by QSMxT for quantitative maps (T2*/R2*)."""
    suffixes = {
        "t2starmap": ("_t2starmap.nii", "_t2starmap.nii.gz"),
        "r2starmap": ("_r2starmap.nii", "_r2starmap.nii.gz"),
    }.get(output_kind)
    if not suffixes or not out_dir or not os.path.isdir(out_dir):
        return None
    for root, _, files in os.walk(out_dir):
        for fname in sorted(files):
            fl = fname.lower()
            if any(fl.endswith(sfx) for sfx in suffixes):
                return os.path.join(root, fname)
    return None


def _prepare_dicoms_for_ge_db(
    dicom_files,
    dest_dir,
    ref_ds,
    series_number,
    series_description,
    log_cb=None,
    output_kind=None,
    source_nifti_path=None,
):
    os.makedirs(dest_dir, exist_ok=True)
    new_series_uid = generate_uid()
    copy_attrs = [
        "StudyInstanceUID", "FrameOfReferenceUID", "PatientName", "PatientID",
        "StudyID", "StudyDate", "StudyTime", "StudyDescription",
        "AccessionNumber", "PatientBirthDate", "PatientSex", "PatientPosition",
    ]
    kind = output_kind
    if kind is None:
        dl = (series_description or "").lower()
        if "minip" in dl:
            kind = "minip"
        elif "swi" in dl:
            kind = "swi"
        elif "t2*" in dl or "t2star" in dl:
            kind = "t2starmap"
        elif "r2*" in dl or "r2star" in dl:
            kind = "r2starmap"
        elif "ppb" in dl or "chi" in dl or "suscept" in dl:
            kind = "chimap"
        else:
            kind = "other"

    # Pre-scan volume statistics for consistent 3D scaling/windowing of SWI, minIP, and T2*/R2* maps.
    # For T2*/R2* maps, prefer the unquantized float32 NIfTI when available because upstream
    # `qsmxt --export-dicom` maps [0, vol.max()] into uint16, where extreme 1/R2* background
    # outliers (>1e5 s) can crush normal brain T2* values (0.02..0.10 s) to zero.
    nii_vol = None
    nii_inv_affine = None
    if source_nifti_path and os.path.isfile(source_nifti_path) and kind in ("t2starmap", "r2starmap"):
        try:
            nii_info = nifti_dicom.read_nifti(source_nifti_path)
            nii_vol = nii_info["data"]
            if nii_vol.ndim == 4:
                nii_vol = nii_vol[..., 0]
            nii_inv_affine = np.linalg.inv(nii_info["affine"])
            if log_cb:
                log_cb("Reading unquantized float values for {0} from {1}".format(kind, os.path.basename(source_nifti_path)))
        except Exception:
            nii_vol = None
            nii_inv_affine = None

    datasets = []
    rescaled_slices = []
    for src in dicom_files:
        ds = pydicom.dcmread(src)
        datasets.append(ds)
        # Resample unquantized float NIfTI FIRST using ds's original upstream IOP/IPP (avoid double-flip)
        if nii_vol is not None and nii_inv_affine is not None and hasattr(ds, "ImagePositionPatient") and hasattr(ds, "ImageOrientationPatient"):
            arr, _, _ = nifti_dicom._resample_volume_to_dicom_slice(nii_vol, nii_inv_affine, ds, order=0)
        else:
            raw = ds.pixel_array.astype(np.float64)
            slope = float(getattr(ds, "RescaleSlope", 1.0))
            intercept = float(getattr(ds, "RescaleIntercept", 0.0))
            arr = raw * slope + intercept
        arr = np.where(np.isfinite(arr), arr, 0.0)
        rescaled_slices.append(arr)

    vol_scale = None
    vol_wc = None
    vol_ww = None
    t2star_scale_to_ms = 1000.0
    if kind in ("swi", "minip"):
        valid = [a for a in rescaled_slices if a is not None]
        if valid:
            stack = np.stack(valid, axis=0)
            vmax = float(np.max(stack))
            vol_scale = (4095.0 / vmax) if vmax > 0.0 else 1.0
            u16_stack = np.clip(np.rint(stack * vol_scale), 0.0, 4095.0)
            nz = u16_stack[u16_stack > 40.0]
            if nz.size == 0:
                nz = u16_stack[u16_stack > 0.0]
            if nz.size > 0:
                p2 = float(np.percentile(nz, 2))
                p98 = float(np.percentile(nz, 98))
                vol_wc = str(int(round(0.5 * (p2 + p98))))
                vol_ww = str(max(1, int(round(p98 - p2))))
            else:
                vol_wc, vol_ww = "2048", "4095"
    elif kind == "t2starmap":
        valid = [a for a in rescaled_slices if a is not None]
        if valid:
            stack = np.stack(valid, axis=0)
            nz = stack[stack > 0.0]
            if nz.size > 0 and float(np.median(nz)) > 5.0:
                t2star_scale_to_ms = 1.0  # already in milliseconds

    src_iop = getattr(ref_ds, "ImageOrientationPatient", None)
    out_files = []
    for idx, (ds, val) in enumerate(zip(datasets, rescaled_slices), 1):
        for attr in copy_attrs:
            v = getattr(ref_ds, attr, None)
            if v is not None and (attr in ("StudyInstanceUID", "PatientName", "PatientID", "StudyID", "StudyDate", "StudyTime") or not getattr(ds, attr, None)):
                setattr(ds, attr, v)

        ds.SeriesInstanceUID = new_series_uid
        ds.SeriesNumber = int(series_number)
        ds.SeriesDescription = series_description[:64]
        if not getattr(ds, "Modality", None):
            ds.Modality = "MR"

        # Compute encoded pixel array and aligned geometry atomically so headers & pixels never diverge
        reencode_meta = None
        if kind == "chimap":
            # Store QSM chi maps in 12-bit-in-16-bit unsigned ppb (ppm*1000 + 2048) with W=300 L=0
            px_out = np.clip(np.rint(val * 1000.0) + 2048.0, 0.0, 4095.0).astype(np.uint16)
            reencode_meta = ("1", "-2048", "PPB", "0", "300")
        elif kind == "t2starmap":
            # Store T2* in 12-bit unsigned at 0.1 ms precision (0..409.5 ms), clinical window 0..100 ms
            t2s_ms = np.clip(val * t2star_scale_to_ms, 0.0, 409.5)
            px_out = np.clip(np.rint(t2s_ms * 10.0), 0.0, 4095.0).astype(np.uint16)
            reencode_meta = ("0.1", "0", "MS", "50", "100")
        elif kind == "r2starmap":
            # Store R2* in 12-bit unsigned at 0.1 Hz precision (0..409.5 Hz), clinical window 0..70 Hz
            r2s_hz = np.clip(val, 0.0, 409.5)
            px_out = np.clip(np.rint(r2s_hz * 10.0), 0.0, 4095.0).astype(np.uint16)
            reencode_meta = ("0.1", "0", "HZ", "35", "70")
        elif kind in ("swi", "minip"):
            # Store SWI / minIP in 12-bit unsigned with consistent 3D volume-wide scaling & windowing
            px_out = np.clip(np.rint(val * (vol_scale or 1.0)), 0.0, 4095.0).astype(np.uint16)
            reencode_meta = ("1", "0", "US", vol_wc or "2048", vol_ww or "4095")
        else:
            px_out = np.asarray(ds.pixel_array)

        new_geom = None
        if (
            src_iop is not None
            and hasattr(ds, "ImageOrientationPatient")
            and hasattr(ds, "ImagePositionPatient")
            and hasattr(ds, "PixelSpacing")
        ):
            px_out, new_iop, new_ipp, new_ps = nifti_dicom.align_slice_orientation(
                px_out,
                ds.ImageOrientationPatient,
                ds.ImagePositionPatient,
                ds.PixelSpacing,
                src_iop=src_iop,
            )
            new_geom = (new_iop, new_ipp, new_ps)

        ds.PixelData = np.ascontiguousarray(px_out).tobytes()
        ds.Rows = int(px_out.shape[0])
        ds.Columns = int(px_out.shape[1])
        if new_geom is not None:
            new_iop, new_ipp, new_ps = new_geom
            ds.ImageOrientationPatient = ["{0:.6f}".format(float(x)) for x in new_iop]
            ds.ImagePositionPatient = ["{0:.6f}".format(float(x)) for x in new_ipp]
            ds.PixelSpacing = ["{0:.6f}".format(float(new_ps[0])), "{0:.6f}".format(float(new_ps[1]))]

        if reencode_meta is not None:
            r_slope, r_int, r_type, wc, ww = reencode_meta
            ds.BitsAllocated = 16
            ds.BitsStored = 12
            ds.HighBit = 11
            ds.PixelRepresentation = 0
            ds.PhotometricInterpretation = "MONOCHROME2"
            ds.RescaleSlope = r_slope
            ds.RescaleIntercept = r_int
            ds.RescaleType = r_type
            ds.WindowCenter = wc
            ds.WindowWidth = ww
            ds.add_new((0x0028, 0x0106), "US", int(px_out.min()))
            ds.add_new((0x0028, 0x0107), "US", int(px_out.max()))

        new_sop_uid = generate_uid()
        ds.SOPInstanceUID = new_sop_uid
        if not hasattr(ds, "file_meta") or ds.file_meta is None:
            ds.file_meta = pydicom.dataset.FileMetaDataset()
        ds.file_meta.MediaStorageSOPClassUID = ds.SOPClassUID
        ds.file_meta.MediaStorageSOPInstanceUID = new_sop_uid
        if not getattr(ds.file_meta, "TransferSyntaxUID", None):
            ds.file_meta.TransferSyntaxUID = ExplicitVRLittleEndian
        if not getattr(ds.file_meta, "ImplementationClassUID", None):
            ds.file_meta.ImplementationClassUID = pydicom.uid.PYDICOM_IMPLEMENTATION_UID
        ds.is_little_endian = True
        ds.is_implicit_VR = (ds.file_meta.TransferSyntaxUID == pydicom.uid.ImplicitVRLittleEndian)

        dst = os.path.join(dest_dir, "{0}_{1:05d}.dcm".format(kind, idx))
        ds.save_as(dst, write_like_original=False)
        out_files.append(dst)

    if log_cb:
        log_cb("Prepared {0} GE-compatible DICOMs (Series #{1}: '{2}')".format(len(out_files), series_number, series_description))
    return new_series_uid, out_files


def run(
    manifest,
    exam_info,
    role_series_map,
    resolved_options,
    n_procs=4,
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

    def _check_cancel():
        if cancel_event is not None and cancel_event.is_set():
            raise RuntimeError("Cancelled by user.")

    selected_roles = []
    for rid in ("complex", "magnitude", "phase", "real", "imaginary", "primary"):
        s = role_series_map.get(rid)
        if s is not None:
            selected_roles.append((rid, s))
    if not selected_roles:
        raise RuntimeError(
            "QSMxT requires either Magnitude + Phase series, Real + Imaginary series, "
            "or a combined GE complex/SWAN series."
        )

    # Deduplicate series by image_set_id (e.g. if a combined GE SWAN series was selected once or in multiple slots)
    unique_series = []
    seen_ids = {}
    for rid, s in selected_roles:
        sid = s.get("image_set_id")
        if sid in seen_ids:
            seen_ids[sid]["roles"].append(rid)
        else:
            entry = {"series": s, "roles": [rid]}
            seen_ids[sid] = entry
            unique_series.append(entry)

    primary_series = (
        role_series_map.get("complex")
        or role_series_map.get("magnitude")
        or role_series_map.get("real")
        or role_series_map.get("primary")
        or unique_series[0]["series"]
    )

    qsmxt_bin = manifest_mod.find_optional_asset_path(manifest, "qsmbly", bundles_dir=bundles_dir)
    using_qsmbly = bool(qsmxt_bin)
    if not qsmxt_bin:
        base = bundles_dir or manifest_mod.BUNDLES_DIR
        for rel in (os.path.join("qsmbly", "qsmbly"), os.path.join("qsmbly", "upstream", "qsmbly")):
            cand = os.path.join(base, rel)
            if os.path.isfile(cand) and os.access(cand, os.X_OK):
                qsmxt_bin = cand
                using_qsmbly = True
                break
    if not qsmxt_bin:
        qsmxt_bin = manifest_mod.find_optional_asset_path(manifest, "qsmxt", bundles_dir=bundles_dir)
    dcm2niix_bin = manifest_mod.find_optional_asset_path(manifest, "dcm2niix", bundles_dir=bundles_dir) or host_tools.find_dcm2niix(bundles_dir=bundles_dir)
    if not qsmxt_bin or not dcm2niix_bin:
        raise FileNotFoundError("QSMbly/QSMxT or dcm2niix binary not found. Install a qsmbly archive or run: run_ge_dataapp --install-bundle qsmxt")

    _prog(0.03, "Reading input DICOM paths from GE database...")
    for entry in unique_series:
        files = ge_db.get_series_dicom_files(entry["series"])
        if not files:
            raise RuntimeError(
                "Missing DICOM files in GE image pool for Series #{0} ({1}).".format(
                    entry["series"].get("dcm_series_id"), "/".join(entry["roles"])
                )
            )
        entry["files"] = files

    work_dir = tempfile.mkdtemp(prefix="gedataapp_qsmxt_")
    summary_parts = [
        "{0}=#{1} ({2} imgs)".format(
            "/".join(e["roles"]), e["series"].get("dcm_series_id"), len(e["files"])
        )
        for e in unique_series
    ]
    _log("Exam {0}: {1} | work={2}".format(
        exam_info.get("dcm_exam_id"),
        ", ".join(summary_parts), work_dir,
    ))

    try:
        _check_cancel()
        _prog(0.08, "Copying DICOMs & converting to NIfTI (dcm2niix)...")
        dicoms_dir = os.path.join(work_dir, "dicoms")
        # Keep a lightweight single-DICOM reference directory for qsmxt --export-dicom --source-dicom
        # so multi-echo SWAN inputs can be freed immediately after dcm2niix completes.
        source_dicom_ref_dir = os.path.join(work_dir, "source_dicom_ref")
        os.makedirs(source_dicom_ref_dir, exist_ok=True)
        parts = {"mag": [], "phase": [], "real": [], "imag": []}
        ref_dicom_path = None

        for idx, entry in enumerate(unique_series, 1):
            _check_cancel()
            s = entry["series"]
            roles = entry["roles"]
            tag = "s{0}_{1}".format(s.get("image_set_id", idx), roles[0])
            s_dicom_dir = os.path.join(dicoms_dir, tag)
            os.makedirs(s_dicom_dir, exist_ok=True)
            try:
                for i, src in enumerate(entry["files"], 1):
                    dst = os.path.join(s_dicom_dir, "img_{0:05d}.dcm".format(i))
                    _link_or_copy(src, dst)
                    if ref_dicom_path is None:
                        ref_dst = os.path.join(source_dicom_ref_dir, "ref_00001.dcm")
                        shutil.copy2(dst, ref_dst)
                        ref_dicom_path = ref_dst

                fallback_role = roles[0] if len(roles) == 1 and s.get("role") != "complex" else None
                nii_dir = os.path.join(work_dir, "nifti_" + tag)
                converted = _run_dcm2niix(dcm2niix_bin, s_dicom_dir, nii_dir, tag, _log)
                for tup in converted:
                    part = _classify_nifti_part(tup[2], tup[4], fallback_role=fallback_role)
                    parts[part].append(tup)
            finally:
                shutil.rmtree(s_dicom_dir, ignore_errors=True)

        ref_ds = pydicom.dcmread(ref_dicom_path, stop_before_pixels=True)

        _log("Detected NIfTI signal parts: mag={0}, phase={1}, real={2}, imag={3}".format(
            len(parts["mag"]), len(parts["phase"]), len(parts["real"]), len(parts["imag"])
        ))

        has_real_imag = bool(parts["real"] and parts["imag"])
        has_mag_phase = bool(parts["mag"] and parts["phase"])
        explicit_mag_phase = bool(
            role_series_map.get("phase") is not None
            and role_series_map.get("real") is None
            and role_series_map.get("imaginary") is None
        )

        bids_dir = os.path.join(work_dir, "bids")
        anat_dir = os.path.join(bids_dir, "sub-01", "anat")
        os.makedirs(anat_dir, exist_ok=True)
        with open(os.path.join(bids_dir, "dataset_description.json"), "w", encoding="utf-8") as fh:
            json.dump({"Name": "GE SIGNAWorks QSMxT", "BIDSVersion": "1.8.0", "DatasetType": "raw"}, fh, indent=2)

        if has_real_imag and not (explicit_mag_phase and has_mag_phase):
            echo_pairs = _pair_echoes(parts["real"], parts["imag"])
            n_echoes = len(echo_pairs)
            _log("Using Real/Imaginary BIDS input ({0} echo(es)) -> native QSMxT complex conversion (GE phase sign & slice-chopping aware)".format(n_echoes))
            for e_idx, (r_tup, i_tup) in enumerate(echo_pairs, 1):
                _, _, r_nii, _, r_meta = r_tup
                _, _, i_nii, _, i_meta = i_tup
                if n_echoes == 1:
                    r_stem, i_stem = "sub-01_part-real_T2starw", "sub-01_part-imag_T2starw"
                else:
                    r_stem = "sub-01_echo-{0}_part-real_MEGRE".format(e_idx)
                    i_stem = "sub-01_echo-{0}_part-imag_MEGRE".format(e_idx)
                _write_bids_volume(r_nii, r_meta, ref_ds, anat_dir, r_stem, "real")
                _write_bids_volume(i_nii, i_meta, ref_ds, anat_dir, i_stem, "imag")
        elif has_mag_phase:
            echo_pairs = _pair_echoes(parts["mag"], parts["phase"])
            n_echoes = len(echo_pairs)
            _log("Using Magnitude/Phase BIDS input ({0} echo(es))".format(n_echoes))
            for e_idx, (m_tup, p_tup) in enumerate(echo_pairs, 1):
                _, _, m_nii, _, m_meta = m_tup
                _, _, p_nii, _, p_meta = p_tup
                if n_echoes == 1:
                    m_stem, p_stem = "sub-01_part-mag_T2starw", "sub-01_part-phase_T2starw"
                else:
                    m_stem = "sub-01_echo-{0}_part-mag_MEGRE".format(e_idx)
                    p_stem = "sub-01_echo-{0}_part-phase_MEGRE".format(e_idx)
                _write_bids_volume(m_nii, m_meta, ref_ds, anat_dir, m_stem, "mag")
                _write_bids_volume(p_nii, p_meta, ref_ds, anat_dir, p_stem, "phase")
        else:
            found_summary = ", ".join("{0}={1}".format(k, len(v)) for k, v in parts.items() if v) or "none"
            raise RuntimeError(
                "QSMxT requires either Magnitude + Phase or Real + Imaginary volumes; found only: {0}.".format(
                    found_summary
                )
            )

        _check_cancel()
        out_dir = os.path.join(work_dir, "out")
        os.makedirs(out_dir, exist_ok=True)
        pipeline = resolved_options.get("pipeline", "qsmxt-defaults")
        qsm_alg = resolved_options.get("qsm_algorithm", "rts")
        fft_pad = str(resolved_options.get("fft_padding", "true")).lower() == "true"
        export_swi = str(resolved_options.get("export_swi", "false")).lower() == "true"
        export_t2star = str(resolved_options.get("export_t2star", "false")).lower() == "true"
        export_r2star = str(resolved_options.get("export_r2star", "false")).lower() == "true"

        output_list = ["chimap"]
        if export_swi:
            output_list.extend(["swi", "minip"])
        if export_t2star:
            output_list.append("t2starmap")
        if export_r2star:
            output_list.append("r2starmap")
        outputs = ",".join(output_list)

        cmd = [
            qsmxt_bin, "run", bids_dir, out_dir,
            "--export-dicom", "--source-dicom", source_dicom_ref_dir,
            "--dicom-outputs", outputs,
            "--n-procs", str(int(n_procs)),
        ]
        if using_qsmbly:
            cmd.extend(["--classical-only", "--report", os.path.join(work_dir, "qsmbly-report.json")])
        else:
            cmd.extend(["--events", os.path.join(work_dir, "events.jsonl")])
            if pipeline and pipeline != "qsmxt-defaults":
                cmd.extend(["--pipeline", pipeline])
        if qsm_alg and qsm_alg != "default":
            cmd.extend(["--qsm-algorithm", qsm_alg])
        if fft_pad and not using_qsmbly:
            cmd.append("--fft-padding")
        if export_swi:
            cmd.append("--do-swi")
        if export_t2star:
            cmd.append("--do-t2starmap")
        if export_r2star:
            cmd.append("--do-r2starmap")

        import signal

        _prog(0.15, "Running QSMxT reconstruction...")
        _log("Running: " + " ".join(cmd))
        proc = subprocess.Popen(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            universal_newlines=True,
            encoding="utf-8",
            errors="replace",
            bufsize=1,
            start_new_session=True,
        )
        cur_p = 0.15
        for raw_line in iter(proc.stdout.readline, ""):
            if cancel_event is not None and cancel_event.is_set():
                try:
                    os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
                except Exception:
                    proc.terminate()
                try:
                    proc.wait(timeout=3)
                except Exception:
                    try:
                        os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
                    except Exception:
                        proc.kill()
                raise RuntimeError("Cancelled by user.")
            ln = raw_line.rstrip("\r\n")
            if ln:
                _log("  [qsmxt] " + ln)
                if "qsmxt::commands::recommend" not in ln:
                    for needle, frac, label in STAGE_PROGRESS:
                        if needle in ln and frac > cur_p:
                            cur_p = frac
                            _prog(cur_p, label)
                            break
        proc.stdout.close()
        rc = proc.wait()
        if rc != 0:
            raise RuntimeError("qsmxt run exited with code {0}".format(rc))

        exported_dirs = []
        for root, _, files in os.walk(out_dir):
            dcms = [os.path.join(root, f) for f in sorted(files) if f.lower().endswith((".dcm", ".ima"))]
            if dcms:
                exported_dirs.append((root, dcms))
        if not exported_dirs:
            raise RuntimeError("QSMxT produced no exported DICOM files.")

        order_map = {"chimap": 0, "swi": 1, "minip": 2, "t2starmap": 3, "r2starmap": 4, "other": 5}
        exported_dirs.sort(key=lambda item: (order_map.get(_classify_exported_output(item[0]), 5), item[0]))

        existing = ge_db.list_series(exam_info["exam_id"])
        allocated_snums = ge_db.allocate_series_numbers(existing, count=len(exported_dirs))
        base_desc = (primary_series.get("series_description") or "").strip()
        alg_label = qsm_alg.upper() if (qsm_alg and qsm_alg != "default") else ""
        imported = []
        for idx, (src_dir, dcms) in enumerate(exported_dirs):
            kind = _classify_exported_output(src_dir)
            if kind == "chimap" or (kind == "other" and len(exported_dirs) == 1):
                kind = "chimap"
                sfx = "QSM {0} ppb".format(alg_label) if alg_label and alg_label != "RTS" else "QSM ppb"
            elif kind == "swi":
                sfx = "SWI"
            elif kind == "minip":
                sfx = "SWI minIP"
            elif kind == "t2starmap":
                sfx = "T2* ms"
            elif kind == "r2starmap":
                sfx = "R2* Hz"
            else:
                sfx = os.path.basename(src_dir)[:20]
            desc = "QSMxT {0} ({1})".format(sfx, base_desc)[:64] if base_desc else "QSMxT {0}".format(sfx)[:64]
            snum = allocated_snums[idx]
            ge_dir = os.path.join(work_dir, "ge_import", "series_{0}".format(snum))
            src_nii = _find_matching_nifti(out_dir, kind)
            suid, _ = _prepare_dicoms_for_ge_db(
                dcms, ge_dir, ref_ds, snum, desc, _log,
                output_kind=kind,
                source_nifti_path=src_nii,
            )
            _prog(0.95, "Importing {0} into GE database...".format(desc))
            inst = ge_db.install_dicom_dir(
                ge_dir,
                log_cb=_log,
                exam_id=exam_info["exam_id"],
                expected_series_uid=suid,
            )
            imported.append({
                "output_kind": kind,
                "series_number": snum,
                "series_description": desc,
                "series_uid": suid,
                "image_count": inst["installed_count"],
            })

        updated = ge_db.list_series(exam_info["exam_id"])
        uids = set(s["series_uid"] for s in imported)
        verified = [s for s in updated if s.get("series_uid") in uids]
        elapsed = time.time() - t0
        _prog(1.0, "Complete! Imported {0} series ({1:.1f}s)".format(len(verified), elapsed))
        return {
            "app_id": "qsmxt",
            "exam_id": exam_info["exam_id"],
            "dcm_exam_id": exam_info["dcm_exam_id"],
            "patient_name": exam_info["patient_name"],
            "options": resolved_options,
            "imported_series": imported,
            "verified_db_series": verified,
            "elapsed_seconds": elapsed,
            "work_dir": work_dir if keep_workdir else None,
        }
    finally:
        if not keep_workdir:
            shutil.rmtree(work_dir, ignore_errors=True)
