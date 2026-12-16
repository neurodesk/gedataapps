#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Universal declarative [webapp] NIfTI engine for GE SIGNAWorks Data Apps.

Powers all 12 neurodesk/webapps Linux x64 CLI apps purely from `apps/<app>/app.toml`:
  bison, brain-extraction, brainchop, degibbs, dwidenoise, flames, musclemap,
  n4, synthseg, synthsr, totalsegmentator, tumour-report.
"""

import glob
import os
import re
import shutil
import subprocess
import tempfile
import time

from .. import ge_db, manifest as manifest_mod, nifti_dicom


def _strip_nifti_ext(filename):
    low = filename.lower()
    if low.endswith(".nii.gz"):
        return filename[:-7]
    if low.endswith(".nii"):
        return filename[:-4]
    return os.path.splitext(filename)[0]


def _stage_and_convert_role(dcm2niix_bin, role_id, dicom_files, work_dir, allow_4d_dwi=False, log_cb=None):
    dcm_dir = os.path.join(work_dir, "dicoms", role_id)
    nii_dir = os.path.join(work_dir, "nifti", role_id)
    os.makedirs(dcm_dir, exist_ok=True)
    os.makedirs(nii_dir, exist_ok=True)

    # Physically copy DICOMs out of GE's image pool into /tmp (strict read-only isolation — never symlink)
    for idx, src in enumerate(dicom_files, 1):
        dst = os.path.join(dcm_dir, "IM_{0:05d}.dcm".format(idx))
        shutil.copy2(src, dst)

    cmd = [dcm2niix_bin, "-g", "i", "-z", "i", "-b", "y", "-f", "input", "-o", nii_dir, dcm_dir]
    if log_cb:
        log_cb("Converting role '{0}' ({1} DICOMs) with dcm2niix...".format(role_id, len(dicom_files)))
    proc = subprocess.Popen(
        cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        universal_newlines=True,
        encoding="utf-8",
        errors="replace",
    )
    out, _ = proc.communicate(timeout=300)
    if log_cb:
        for ln in out.splitlines():
            if ln.strip():
                log_cb("  [dcm2niix] " + ln)
    if proc.returncode != 0:
        raise RuntimeError("dcm2niix failed for role '{0}' (rc={1}):\n{2}".format(role_id, proc.returncode, out))

    niftis = sorted(
        glob.glob(os.path.join(nii_dir, "*.nii.gz")) + glob.glob(os.path.join(nii_dir, "*.nii"))
    )
    if not niftis:
        raise RuntimeError("dcm2niix produced no NIfTI output for role '{0}'".format(role_id))
    # Prefer exact input.nii(.gz) if multiple
    nifti_path = next((p for p in niftis if _strip_nifti_ext(os.path.basename(p)) == "input"), niftis[0])

    bval_path = None
    if allow_4d_dwi:
        bvals = sorted(glob.glob(os.path.join(nii_dir, "*.bval")))
        if not bvals:
            raise RuntimeError("4D DWI app requires a .bval sidecar from dcm2niix, none found in " + nii_dir)
        bval_path = bvals[0]

    return nifti_path, bval_path


def _expand_args(webapp, role_niftis, primary_nifti, bval_path, out_dir, out_file, resolved_options):
    args = []

    def _expand_token(tok):
        if tok == "{input}":
            return primary_nifti
        if tok == "{input_bval}":
            if not bval_path:
                raise RuntimeError("Manifest requires {input_bval} but no .bval file was produced")
            return bval_path
        if tok == "{output_dir}":
            return out_dir
        if tok == "{output_file}":
            if not out_file:
                raise RuntimeError("Manifest requires {output_file} but webapp.output is not kind='file'")
            return out_file
        m_role = re.match(r"^\{input:([A-Za-z0-9_]+)\}$", tok)
        if m_role:
            rid = m_role.group(1)
            if rid not in role_niftis:
                raise RuntimeError("Missing required input role '{0}'".format(rid))
            return role_niftis[rid]
        return manifest_mod.expand_template(tok, resolved_options)

    for tok in webapp.get("args", []):
        args.append(_expand_token(tok))

    opt_role_args = webapp.get("optional_role_args", {})
    for rid, extra_tokens in opt_role_args.items():
        if rid in role_niftis and role_niftis[rid]:
            for tok in extra_tokens:
                args.append(_expand_token(tok))

    return args


def _resolve_output_nifti(input_nifti, out_dir, selector, resolved_options):
    kind = selector["kind"]
    stem = _strip_nifti_ext(os.path.basename(input_nifti))

    candidates = []
    if kind == "file":
        candidates.append(os.path.join(out_dir, selector["filename"]))
    elif kind == "directory-bids-derivative":
        desc = selector["desc"]
        for ext in (".nii.gz", ".nii"):
            candidates.append(os.path.join(out_dir, "{0}_desc-{1}{2}".format(stem, desc, ext)))
            candidates.append(os.path.join(out_dir, "{0}_{1}{2}".format(stem, desc, ext)))
    elif kind == "directory-stem-suffix":
        sfx = selector["suffix"]
        candidates.append(os.path.join(out_dir, stem + sfx))
        if sfx.endswith(".nii"):
            candidates.append(os.path.join(out_dir, stem + sfx + ".gz"))
        elif sfx.endswith(".nii.gz"):
            candidates.append(os.path.join(out_dir, stem + sfx[:-3]))
    elif kind == "directory-stem-option-suffix":
        opt_val = str(resolved_options[selector["option"]])
        sfx = selector.get("suffix", "")
        ext = selector.get("extension", ".nii")
        for e in (ext, ext + ".gz" if ext == ".nii" else ext[:-3]):
            candidates.append(os.path.join(out_dir, "{0}_{1}{2}{3}".format(stem, opt_val, sfx, e)))
            candidates.append(os.path.join(out_dir, "{0}_{1}{2}{3}".format(stem, opt_val.replace("-", "_"), sfx, e)))
    else:
        raise ValueError("Unsupported webapp.output kind: {0}".format(kind))

    for cand in candidates:
        if os.path.isfile(cand):
            return cand

    # Fallback: scan out_dir for matching NIfTI if naming differs slightly (e.g., BIDS entity ordering)
    all_niis = []
    for root, _, files in os.walk(out_dir):
        for fn in sorted(files):
            if fn.lower().endswith(".nii") or fn.lower().endswith(".nii.gz"):
                all_niis.append(os.path.join(root, fn))
    if len(all_niis) == 1:
        return all_niis[0]

    # Match by suffix/keyword if multiple NIfTIs exist
    needle = selector.get("suffix") or selector.get("desc") or selector.get("filename") or ""
    needle_stem = _strip_nifti_ext(needle).lstrip("_").lower()
    if needle_stem:
        hits = [p for p in all_niis if needle_stem in os.path.basename(p).lower()]
        if len(hits) == 1:
            return hits[0]

    raise FileNotFoundError(
        "Expected output NIfTI not found in {0} (tried: {1}; found: {2})".format(
            out_dir, candidates[:3], [os.path.basename(x) for x in all_niis]
        )
    )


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
    """Execute any declarative [webapp] app against GE Image Database series."""
    t0 = time.time()
    app_id = manifest["id"]
    webapp = manifest["webapp"]

    def _log(msg):
        if log_cb:
            log_cb(msg)

    def _prog(frac, msg):
        if progress_cb:
            progress_cb(frac, msg)

    def _check_cancel():
        if cancel_event is not None and cancel_event.is_set():
            raise RuntimeError("Cancelled by user.")

    cli_bin = manifest_mod.find_asset_path(manifest, webapp["cli_asset_id"], bundles_dir=bundles_dir)
    if not cli_bin:
        raise FileNotFoundError(
            "Bundle for '{0}' is not installed. Run: run_ge_dataapp --install-bundle {0}".format(app_id)
        )
    dcm2niix_bin = manifest_mod.find_asset_path(
        manifest, webapp.get("dcm2niix_asset_id", "dcm2niix"), bundles_dir=bundles_dir
    )
    if not dcm2niix_bin:
        raise FileNotFoundError("Required binary 'dcm2niix' not found.")

    # Determine primary role and validate required roles
    declared_roles = manifest.get("inputs", {}).get("roles", [])
    if not declared_roles:
        declared_roles = [{"id": "primary", "required": True}]

    primary_role = next((r["id"] for r in declared_roles if r.get("required", True)), declared_roles[0]["id"])
    active_roles = []
    for r in declared_roles:
        rid = r["id"]
        s = role_series_map.get(rid)
        if s is None:
            if r.get("required", True):
                raise RuntimeError("Required input role '{0}' is not selected for app '{1}'.".format(rid, app_id))
            continue
        active_roles.append((rid, s))

    work_dir = tempfile.mkdtemp(prefix="gedataapp_{0}_".format(app_id))
    _log("App '{0}' ({1}) | Working directory: {2}".format(app_id, manifest["ge"]["app_name"], work_dir))

    try:
        _check_cancel()
        _prog(0.08, "Extracting DICOMs from GE database and converting to NIfTI...")
        role_niftis = {}
        role_dicom_files = {}
        bval_path = None
        allow_4d_dwi = bool(webapp.get("allow_4d_dwi", False))

        for rid, s_info in active_roles:
            files = ge_db.get_series_dicom_files(s_info)
            if not files:
                raise RuntimeError(
                    "No DICOM files found in GE image pool for role '{0}' (Series #{1}).".format(
                        rid, s_info.get("dcm_series_id")
                    )
                )
            role_dicom_files[rid] = files
            nii_path, bv = _stage_and_convert_role(
                dcm2niix_bin, rid, files, work_dir, allow_4d_dwi=allow_4d_dwi, log_cb=_log
            )
            role_niftis[rid] = nii_path
            if bv:
                bval_path = bv

        primary_nifti = role_niftis[primary_role]
        primary_dicoms = role_dicom_files[primary_role]
        primary_series = role_series_map[primary_role]

        out_dir = os.path.join(work_dir, "webapp_output")
        child_tmp = os.path.join(work_dir, "tmp")
        os.makedirs(out_dir, exist_ok=True)
        os.makedirs(child_tmp, exist_ok=True)

        out_file = None
        if webapp["output"]["kind"] == "file":
            out_file = os.path.join(out_dir, webapp["output"]["filename"])

        cli_args = _expand_args(webapp, role_niftis, primary_nifti, bval_path, out_dir, out_file, resolved_options)
        cmd = [cli_bin] + cli_args

        _check_cancel()
        _prog(0.22, "Running {0}...".format(manifest["ge"]["app_name"]))
        _log("Running: " + " ".join(cmd))

        env = os.environ.copy()
        env["ORT_DISABLE_TELEMETRY"] = "1"
        env["TEMP"] = child_tmp
        env["TMP"] = child_tmp
        env["TMPDIR"] = child_tmp

        proc = subprocess.Popen(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            env=env,
            universal_newlines=True,
            encoding="utf-8",
            errors="replace",
            bufsize=1,
        )
        for raw_line in iter(proc.stdout.readline, ""):
            if cancel_event is not None and cancel_event.is_set():
                proc.terminate()
                try:
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    proc.kill()
                raise RuntimeError("Cancelled by user.")
            ln = raw_line.rstrip("\r\n")
            if ln:
                _log("  [{0}] {1}".format(app_id, ln))
        proc.stdout.close()
        rc = proc.wait()
        if rc != 0:
            raise RuntimeError("'{0}' CLI exited with code {1}".format(app_id, rc))

        _check_cancel()
        _prog(0.75, "Converting output NIfTI volume(s) to GE Classic MR DICOM...")

        outputs_spec = manifest.get("outputs", [])
        volume_jobs = [{
            "out_spec": outputs_spec[0],
            "selector": webapp["output"],
            "image_type": webapp.get("image_type", "DERIVED\\PRIMARY\\OTHER"),
            "derivation": webapp.get("derivation_description", ""),
            "require_nonzero": bool(webapp.get("require_nonzero_voxels", True)),
        }]
        for idx, extra in enumerate(webapp.get("extra_outputs", [])):
            volume_jobs.append({
                "out_spec": outputs_spec[idx + 1],
                "selector": extra["output"],
                "image_type": extra.get("image_type", "DERIVED\\PRIMARY\\OTHER"),
                "derivation": extra.get("derivation_description", ""),
                "require_nonzero": bool(extra.get("require_nonzero_voxels", True)),
            })

        existing_series = ge_db.list_series(exam_info["exam_id"])
        total_out = len(volume_jobs) + (1 if webapp.get("emit_qc_report") else 0)
        allocated_snums = ge_db.allocate_series_numbers(existing_series, count=total_out)
        grid_mode = webapp.get("grid_mode", "source-slices")
        min_cov = float(webapp.get("min_in_bounds_percent", 50))
        base_desc = (primary_series.get("series_description") or "").strip()

        imported_series = []
        qc_source = None

        for idx, job in enumerate(volume_jobs):
            out_spec = job["out_spec"]
            out_nii = _resolve_output_nifti(primary_nifti, out_dir, job["selector"], resolved_options)
            _log("Located output '{0}': {1}".format(out_spec["id"], out_nii))

            deriv_desc = manifest_mod.expand_template(job["derivation"], resolved_options)
            ser_num = allocated_snums[idx]
            sdesc = out_spec["series_description"]
            if base_desc and len(sdesc) + len(base_desc) + 3 <= 64:
                sdesc = "{0} ({1})".format(sdesc, base_desc)

            ge_import_dir = os.path.join(work_dir, "ge_import", "series_{0}".format(ser_num))
            conv = nifti_dicom.write_nifti_to_classic_dicoms(
                nifti_path=out_nii,
                reference_dicom_files=primary_dicoms,
                dest_dir=ge_import_dir,
                series_number=ser_num,
                series_description=sdesc,
                encoding=out_spec.get("encoding", "intensity-image"),
                grid_mode=grid_mode,
                image_type=job["image_type"],
                derivation_description=deriv_desc,
                fixed_slope=out_spec.get("fixed_slope"),
                ucum_unit=out_spec.get("ucum_unit"),
                min_in_bounds_percent=min_cov,
                require_nonzero_voxels=job["require_nonzero"],
            )
            if out_spec.get("encoding") == "label-map" and qc_source is None:
                qc_source = (conv["nifti_data"], conv["nifti_zooms"])

            _prog(0.85 + 0.08 * (idx / max(1, len(volume_jobs))), "Importing '{0}' into GE database...".format(sdesc))
            inst = ge_db.install_dicom_dir(
                ge_import_dir,
                log_cb=_log,
                exam_id=exam_info["exam_id"],
                expected_series_uid=conv["series_uid"],
            )
            imported_series.append({
                "output_id": out_spec["id"],
                "series_number": ser_num,
                "series_description": sdesc,
                "series_uid": conv["series_uid"],
                "image_count": inst["installed_count"],
                "coverage_percent": round(conv["coverage_percent"], 2),
                "nonzero_voxels": conv["nonzero_voxels"],
            })

        # Optional derived-pixels-only 512x512 burned-in QC summary report
        if webapp.get("emit_qc_report") and qc_source is not None:
            qc_spec = outputs_spec[-1]
            qc_ser_num = allocated_snums[len(volume_jobs)]
            qc_dir = os.path.join(work_dir, "ge_import", "series_{0}".format(qc_ser_num))
            qc_res = nifti_dicom.write_burned_in_qc_report(
                label_volume=qc_source[0],
                zooms=qc_source[1],
                reference_dicom_file=primary_dicoms[0],
                dest_dir=qc_dir,
                series_number=qc_ser_num,
                series_description=qc_spec["series_description"],
                title_text="{0} QC SUMMARY".format(manifest["ge"]["app_name"]),
            )
            inst = ge_db.install_dicom_dir(
                qc_dir,
                log_cb=_log,
                exam_id=exam_info["exam_id"],
                expected_series_uid=qc_res["series_uid"],
            )
            imported_series.append({
                "output_id": qc_spec["id"],
                "series_number": qc_ser_num,
                "series_description": qc_spec["series_description"],
                "series_uid": qc_res["series_uid"],
                "image_count": inst["installed_count"],
            })

        updated_series = ge_db.list_series(exam_info["exam_id"])
        imported_uids = set(s["series_uid"] for s in imported_series)
        verified = [s for s in updated_series if s.get("series_uid") in imported_uids]

        elapsed = time.time() - t0
        _prog(1.0, "Complete! Imported {0} series into GE database ({1:.1f}s)".format(len(verified), elapsed))
        _log("Verified {0} new series in GE dbexpress (total elapsed: {1:.1f}s).".format(len(verified), elapsed))

        return {
            "app_id": app_id,
            "exam_id": exam_info["exam_id"],
            "dcm_exam_id": exam_info["dcm_exam_id"],
            "patient_name": exam_info["patient_name"],
            "options": resolved_options,
            "imported_series": imported_series,
            "verified_db_series": verified,
            "elapsed_seconds": elapsed,
            "work_dir": work_dir if keep_workdir else None,
        }
    finally:
        if not keep_workdir:
            shutil.rmtree(work_dir, ignore_errors=True)
