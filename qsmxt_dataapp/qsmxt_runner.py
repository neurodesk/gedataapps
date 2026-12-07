#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""QSMxT execution and DICOM round-trip pipeline for the GE SIGNAWorks Data App.

Takes Magnitude and Phase DICOM series from the GE Image Database, converts them
to BIDS with dcm2niix, runs QSMxT with --export-dicom, validates/normalizes the
exported DICOM headers for GE dbExpressInstall compatibility, and imports the
resulting QSM series back into the same Exam in the GE database.
"""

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

from . import ge_db

QSMXT_BIN = os.environ.get("QSMXT_BIN", "/usr/local/bin/qsmxt")
DCM2NIIX_BIN = os.environ.get("DCM2NIIX_BIN", "/usr/local/bin/dcm2niix")

STAGE_PROGRESS = [
    ("Loading NIfTI metadata", 0.18, "Loading NIfTI metadata..."),
    ("Rescaling phase", 0.24, "Rescaling phase to radians..."),
    ("Creating mask", 0.30, "Computing brain mask..."),
    ("Brain mask complete", 0.38, "Brain mask complete"),
    ("Phase unwrapping", 0.45, "Unwrapping phase (ROMEO)..."),
    ("Field map complete", 0.52, "Field map complete"),
    ("Background field removal", 0.58, "Removing background field..."),
    ("Background-field removal complete", 0.70, "Background removal complete"),
    ("Dipole inversion", 0.74, "Running dipole inversion..."),
    ("Dipole inversion complete", 0.86, "Dipole inversion complete"),
    ("Exporting DICOM", 0.89, "Exporting QSM DICOMs..."),
    ("DICOM export", 0.91, "DICOM export complete"),
]


def _find_binary(preferred, fallbacks):
    if preferred and os.path.isfile(preferred) and os.access(preferred, os.X_OK):
        return preferred
    for cand in fallbacks:
        if cand and os.path.isfile(cand) and os.access(cand, os.X_OK):
            return cand
    found = shutil.which(os.path.basename(preferred))
    if found:
        return found
    raise FileNotFoundError("Required binary not found: {0}".format(preferred))


def _link_or_copy(src, dst):
    try:
        os.symlink(src, dst)
    except OSError:
        shutil.copy2(src, dst)


def _run_dcm2niix(dicom_dir, out_dir, prefix, log_cb=None):
    dcm2niix = _find_binary(
        DCM2NIIX_BIN,
        [
            "/usr/local/bin/dcm2niix",
            os.path.expanduser("~/.qsmxt/bin/dcm2niix"),
            "/export/home/sdc/.qsmxt/bin/dcm2niix",
        ],
    )
    os.makedirs(out_dir, exist_ok=True)
    cmd = [dcm2niix, "-z", "n", "-b", "y", "-f", prefix, "-o", out_dir, dicom_dir]
    if log_cb:
        log_cb("Running: {0}".format(" ".join(cmd)))
    proc = subprocess.Popen(
        cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        universal_newlines=True,
    )
    stdout, _ = proc.communicate(timeout=180)
    if log_cb:
        for line in stdout.splitlines():
            if line.strip():
                log_cb("  [dcm2niix] " + line)
    if proc.returncode != 0:
        raise RuntimeError("dcm2niix failed (rc={0}):\n{1}".format(proc.returncode, stdout))

    pairs = []
    for nii in sorted(glob.glob(os.path.join(out_dir, "*.nii"))):
        base = nii[:-4]
        js = base + ".json"
        meta = {}
        if os.path.isfile(js):
            with open(js, "r", encoding="utf-8") as fh:
                meta = json.load(fh)
        echo_time = float(meta.get("EchoTime", 0.0) or 0.0)
        echo_num = int(meta.get("EchoNumber", 0) or 0)
        pairs.append((echo_num, echo_time, nii, js, meta))

    pairs.sort(key=lambda x: (x[1], x[0], x[2]))
    if not pairs:
        raise RuntimeError("dcm2niix produced no NIfTI files for {0}".format(dicom_dir))
    return pairs


def _extract_study_metadata(sample_dicom_path):
    ds = pydicom.dcmread(sample_dicom_path, stop_before_pixels=True)
    info = {}
    for attr in [
        "PatientName",
        "PatientID",
        "PatientBirthDate",
        "PatientSex",
        "StudyInstanceUID",
        "StudyID",
        "StudyDate",
        "StudyTime",
        "StudyDescription",
        "AccessionNumber",
        "FrameOfReferenceUID",
        "SeriesDescription",
        "InstitutionName",
        "Manufacturer",
        "ManufacturerModelName",
    ]:
        val = getattr(ds, attr, None)
        if val is not None and str(val) != "":
            info[attr] = str(val)
    return info, ds


def _build_bids_dataset(mag_files, phase_files, work_dir, log_cb=None):
    """Stage DICOMs, run dcm2niix, and assemble a valid BIDS dataset for QSMxT."""
    dicoms_dir = os.path.join(work_dir, "dicoms")
    mag_dcm_dir = os.path.join(dicoms_dir, "mag")
    phs_dcm_dir = os.path.join(dicoms_dir, "phase")
    os.makedirs(mag_dcm_dir, exist_ok=True)
    os.makedirs(phs_dcm_dir, exist_ok=True)

    for idx, src in enumerate(mag_files, 1):
        _link_or_copy(src, os.path.join(mag_dcm_dir, "mag_{0:05d}.dcm".format(idx)))
    for idx, src in enumerate(phase_files, 1):
        _link_or_copy(src, os.path.join(phs_dcm_dir, "phase_{0:05d}.dcm".format(idx)))

    study_meta, ref_ds = _extract_study_metadata(mag_files[0])

    mag_pairs = _run_dcm2niix(mag_dcm_dir, os.path.join(work_dir, "nifti_mag"), "mag", log_cb)
    phs_pairs = _run_dcm2niix(phs_dcm_dir, os.path.join(work_dir, "nifti_phase"), "phase", log_cb)

    if len(mag_pairs) != len(phs_pairs):
        if log_cb:
            log_cb(
                "Warning: echo count mismatch (mag={0}, phase={1}); pairing min count.".format(
                    len(mag_pairs), len(phs_pairs)
                )
            )

    n_echoes = min(len(mag_pairs), len(phs_pairs))
    bids_dir = os.path.join(work_dir, "bids")
    anat_dir = os.path.join(bids_dir, "sub-01", "anat")
    os.makedirs(anat_dir, exist_ok=True)

    with open(os.path.join(bids_dir, "dataset_description.json"), "w", encoding="utf-8") as fh:
        json.dump(
            {
                "Name": "GE SIGNAWorks QSMxT Data App",
                "BIDSVersion": "1.8.0",
                "DatasetType": "raw",
            },
            fh,
            indent=2,
        )

    def _write_bids_pair(src_nii, meta, dst_stem, is_phase):
        shutil.copy2(src_nii, os.path.join(anat_dir, dst_stem + ".nii"))
        sidecar = dict(meta)
        # Preserve original DICOM study/geometry UIDs so QSMxT DICOM export files into the same Study
        for k in ("StudyInstanceUID", "FrameOfReferenceUID", "StudyDate", "StudyTime"):
            if k in study_meta and k not in sidecar:
                sidecar[k] = study_meta[k]
        # Ensure ImageType clearly marks M vs P if missing
        img_type = sidecar.get("ImageType", [])
        if isinstance(img_type, list):
            upper = [str(t).upper() for t in img_type]
            if is_phase and "P" not in upper and "PHASE" not in upper:
                sidecar["ImageType"] = img_type + ["P"]
            elif not is_phase and "M" not in upper and "MAGNITUDE" not in upper:
                sidecar["ImageType"] = img_type + ["M"]
        with open(os.path.join(anat_dir, dst_stem + ".json"), "w", encoding="utf-8") as fh:
            json.dump(sidecar, fh, indent=2)

    for echo_idx in range(n_echoes):
        _, _, mag_nii, _, mag_meta = mag_pairs[echo_idx]
        _, _, phs_nii, _, phs_meta = phs_pairs[echo_idx]
        if n_echoes == 1:
            mag_stem = "sub-01_part-mag_T2starw"
            phs_stem = "sub-01_part-phase_T2starw"
        else:
            mag_stem = "sub-01_echo-{0}_part-mag_MEGRE".format(echo_idx + 1)
            phs_stem = "sub-01_echo-{0}_part-phase_MEGRE".format(echo_idx + 1)
        _write_bids_pair(mag_nii, mag_meta, mag_stem, is_phase=False)
        _write_bids_pair(phs_nii, phs_meta, phs_stem, is_phase=True)

    if log_cb:
        log_cb("Assembled BIDS dataset ({0} echo(es)) at {1}".format(n_echoes, bids_dir))

    return bids_dir, dicoms_dir, study_meta, ref_ds


def _find_exported_dicom_dirs(out_dir):
    """Find directories containing DICOM files generated by qsmxt --export-dicom."""
    found_dirs = []
    for root, _, files in os.walk(out_dir):
        dcm_files = [
            os.path.join(root, f)
            for f in sorted(files)
            if f.lower().endswith(".dcm") or f.lower().endswith(".ima")
        ]
        if dcm_files:
            found_dirs.append((root, dcm_files))
    return found_dirs


def _prepare_dicoms_for_ge_db(
    dicom_files,
    dest_dir,
    ref_ds,
    series_number,
    series_description,
    log_cb=None,
):
    """Copy and normalize exported DICOMs so GE dbExpressInstall installs them cleanly into the original Exam."""
    os.makedirs(dest_dir, exist_ok=True)
    new_series_uid = generate_uid()
    study_uid = str(getattr(ref_ds, "StudyInstanceUID", ""))
    frame_uid = str(getattr(ref_ds, "FrameOfReferenceUID", ""))
    patient_name = getattr(ref_ds, "PatientName", None)
    patient_id = getattr(ref_ds, "PatientID", None)
    study_id = getattr(ref_ds, "StudyID", None)
    study_date = getattr(ref_ds, "StudyDate", None)
    study_time = getattr(ref_ds, "StudyTime", None)
    study_desc = getattr(ref_ds, "StudyDescription", None)
    accession = getattr(ref_ds, "AccessionNumber", None)
    patient_dob = getattr(ref_ds, "PatientBirthDate", None)
    patient_sex = getattr(ref_ds, "PatientSex", None)

    out_files = []
    for idx, src in enumerate(dicom_files, 1):
        ds = pydicom.dcmread(src)

        # Guarantee exact match to original Study & Patient so GE puts it under the same Exam
        if study_uid:
            ds.StudyInstanceUID = study_uid
        if frame_uid and not getattr(ds, "FrameOfReferenceUID", None):
            ds.FrameOfReferenceUID = frame_uid
        if patient_name is not None:
            ds.PatientName = patient_name
        if patient_id is not None:
            ds.PatientID = patient_id
        if study_id is not None:
            ds.StudyID = study_id
        if study_date is not None:
            ds.StudyDate = study_date
        if study_time is not None:
            ds.StudyTime = study_time
        if study_desc is not None and not getattr(ds, "StudyDescription", None):
            ds.StudyDescription = study_desc
        if accession is not None and not getattr(ds, "AccessionNumber", None):
            ds.AccessionNumber = accession
        if patient_dob is not None and not getattr(ds, "PatientBirthDate", None):
            ds.PatientBirthDate = patient_dob
        if patient_sex is not None and not getattr(ds, "PatientSex", None):
            ds.PatientSex = patient_sex

        ds.SeriesInstanceUID = new_series_uid
        ds.SeriesNumber = int(series_number)
        ds.SeriesDescription = series_description
        if not getattr(ds, "Modality", None):
            ds.Modality = "MR"

        # Normalize QSM (chi map in ppm) pixel scaling and clinical windowing for GE Browser & Viewer:
        # Store as 12-bit-in-16-bit unsigned integers representing ppb (ppm * 1000) offset by +2048
        # so RescaleSlope=1, RescaleIntercept=-2048, WindowCenter=0, WindowWidth=300 (-0.15 to +0.15 ppm).
        if "qsm" in series_description.lower() or "chi" in series_description.lower():
            try:
                raw = ds.pixel_array.astype(np.float64)
                slope = float(getattr(ds, "RescaleSlope", 1.0))
                intercept = float(getattr(ds, "RescaleIntercept", 0.0))
                ppm = raw * slope + intercept
                ppb_u16 = np.clip(np.rint(ppm * 1000.0) + 2048.0, 0.0, 4095.0).astype(np.uint16)
                ds.PixelData = ppb_u16.tobytes()
                ds.BitsAllocated = 16
                ds.BitsStored = 12
                ds.HighBit = 11
                ds.PixelRepresentation = 0
                ds.PhotometricInterpretation = "MONOCHROME2"
                ds.RescaleSlope = "1"
                ds.RescaleIntercept = "-2048"
                ds.RescaleType = "PPB"
                ds.WindowCenter = "0"
                ds.WindowWidth = "300"
                ds.add_new((0x0028, 0x0106), "US", int(ppb_u16.min()))
                ds.add_new((0x0028, 0x0107), "US", int(ppb_u16.max()))
            except Exception:
                pass

        # Fresh unique SOPInstanceUID so re-running never collides in dbexpress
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

        dst = os.path.join(dest_dir, "qsm_{0:05d}.dcm".format(idx))
        ds.save_as(dst, write_like_original=False)
        out_files.append(dst)

    if log_cb:
        log_cb(
            "Prepared {0} GE-compatible DICOMs (Series #{1}: '{2}', StudyUID={3})".format(
                len(out_files), series_number, series_description, study_uid
            )
        )
    return new_series_uid, out_files


def run_qsmxt_pipeline(
    exam_info,
    mag_series,
    phase_series,
    pipeline="qsmxt-defaults",
    qsm_algorithm="rts",
    dicom_outputs="chimap",
    series_desc_prefix="QSMxT",
    n_procs=4,
    fft_padding=False,
    keep_workdir=False,
    log_cb=None,
    progress_cb=None,
    cancel_event=None,
):
    """End-to-end pipeline: GE DB -> dcm2niix -> BIDS -> QSMxT -> DICOM -> GE DB.

    Returns a summary dict with imported series metadata and timing.
    """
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

    qsmxt_bin = _find_binary(
        QSMXT_BIN,
        ["/usr/local/bin/qsmxt", os.path.expanduser("~/.local/bin/qsmxt")],
    )

    _prog(0.03, "Reading Magnitude & Phase DICOM paths from GE database...")
    mag_files = ge_db.get_series_dicom_files(mag_series)
    phase_files = ge_db.get_series_dicom_files(phase_series)
    if not mag_files:
        raise RuntimeError(
            "No DICOM files found in GE image pool for Magnitude series {0}".format(
                mag_series.get("dcm_series_id")
            )
        )
    if not phase_files:
        raise RuntimeError(
            "No DICOM files found in GE image pool for Phase series {0}".format(
                phase_series.get("dcm_series_id")
            )
        )

    _log(
        "Exam {0} ({1}): Magnitude Series #{2} ({3} files), Phase Series #{4} ({5} files)".format(
            exam_info.get("dcm_exam_id"),
            exam_info.get("patient_name"),
            mag_series.get("dcm_series_id"),
            len(mag_files),
            phase_series.get("dcm_series_id"),
            len(phase_files),
        )
    )

    work_dir = tempfile.mkdtemp(prefix="qsmxt_dataapp_")
    _log("Working directory: {0}".format(work_dir))

    try:
        _check_cancel()
        _prog(0.08, "Converting Magnitude & Phase DICOMs to BIDS (dcm2niix)...")
        bids_dir, dicoms_dir, study_meta, ref_ds = _build_bids_dataset(
            mag_files, phase_files, work_dir, log_cb=_log
        )

        _check_cancel()
        out_dir = os.path.join(work_dir, "out")
        events_file = os.path.join(work_dir, "events.jsonl")
        os.makedirs(out_dir, exist_ok=True)

        cmd = [
            qsmxt_bin,
            "run",
            bids_dir,
            out_dir,
            "--export-dicom",
            "--source-dicom",
            dicoms_dir,
            "--dicom-outputs",
            dicom_outputs,
            "--events",
            events_file,
            "--n-procs",
            str(int(n_procs)),
        ]
        if pipeline and pipeline != "qsmxt-defaults":
            cmd.extend(["--pipeline", pipeline])
        if qsm_algorithm and qsm_algorithm != "default":
            cmd.extend(["--qsm-algorithm", qsm_algorithm])
        if fft_padding:
            cmd.append("--fft-padding")

        _prog(0.15, "Running QSMxT reconstruction...")
        _log("Running: {0}".format(" ".join(cmd)))

        env = os.environ.copy()
        env["PATH"] = "/usr/local/bin:/export/home/sdc/.qsmxt/bin:" + env.get("PATH", "")

        proc = subprocess.Popen(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            env=env,
            universal_newlines=True,
            bufsize=1,
        )

        current_prog = 0.15
        for raw_line in iter(proc.stdout.readline, ""):
            if cancel_event is not None and cancel_event.is_set():
                proc.terminate()
                try:
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    proc.kill()
                raise RuntimeError("Cancelled by user.")
            line = raw_line.rstrip("\r\n")
            if line:
                _log("  [qsmxt] " + line)
                if "qsmxt::commands::recommend" not in line:
                    for needle, frac, label in STAGE_PROGRESS:
                        if needle in line and frac > current_prog:
                            current_prog = frac
                            _prog(current_prog, label)
                            break

        proc.stdout.close()
        rc = proc.wait()
        if rc != 0:
            raise RuntimeError("qsmxt run exited with code {0}".format(rc))

        _check_cancel()
        _prog(0.92, "Validating exported QSM DICOMs for GE database...")
        exported_dirs = _find_exported_dicom_dirs(out_dir)
        if not exported_dirs:
            raise RuntimeError("QSMxT completed but no exported DICOM files were found under " + out_dir)

        existing_series = ge_db.list_series(exam_info["exam_id"])
        next_ser_num = ge_db.next_series_number(existing_series, base=900)

        imported_series = []
        for idx, (src_dir, dcm_files) in enumerate(exported_dirs):
            folder_label = os.path.basename(src_dir)
            # Build clean clinical SeriesDescription
            if "chimap" in folder_label.lower() or "qsm" in folder_label.lower() or len(exported_dirs) == 1:
                suffix = "QSM"
            elif "minip" in folder_label.lower():
                suffix = "SWI mIP"
            elif "swi" in folder_label.lower():
                suffix = "SWI"
            else:
                suffix = folder_label[:24]

            base_desc = mag_series.get("series_description", "").strip()
            if base_desc:
                desc = "{0} {1} ({2})".format(series_desc_prefix, suffix, base_desc)[:64]
            else:
                desc = "{0} {1}".format(series_desc_prefix, suffix)[:64]

            ser_num = next_ser_num + idx
            ge_import_dir = os.path.join(work_dir, "ge_import", "series_{0}".format(ser_num))
            new_series_uid, prepared = _prepare_dicoms_for_ge_db(
                dcm_files, ge_import_dir, ref_ds, ser_num, desc, log_cb=_log
            )

            _prog(0.95, "Importing {0} ({1} images) into GE database...".format(desc, len(prepared)))
            install_res = ge_db.install_dicom_dir(ge_import_dir, log_cb=_log)
            imported_series.append({
                "series_number": ser_num,
                "series_description": desc,
                "series_uid": new_series_uid,
                "image_count": install_res["installed_count"],
                "source_dir": src_dir,
            })

        # Verify in dbexpress
        updated_series = ge_db.list_series(exam_info["exam_id"])
        imported_uids = set(s["series_uid"] for s in imported_series)
        verified = [s for s in updated_series if s.get("series_uid") in imported_uids]

        elapsed = time.time() - t0
        _prog(1.0, "Complete! Imported {0} series into GE database ({1:.1f}s)".format(len(verified), elapsed))
        _log("Verified {0} new series in GE dbexpress (total elapsed: {1:.1f}s).".format(len(verified), elapsed))

        return {
            "exam_id": exam_info["exam_id"],
            "dcm_exam_id": exam_info["dcm_exam_id"],
            "patient_name": exam_info["patient_name"],
            "imported_series": imported_series,
            "verified_db_series": verified,
            "elapsed_seconds": elapsed,
            "work_dir": work_dir if keep_workdir else None,
        }
    finally:
        if not keep_workdir:
            shutil.rmtree(work_dir, ignore_errors=True)
