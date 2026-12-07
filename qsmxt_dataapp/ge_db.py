#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""GE SIGNAWorks / Nuevo Image Database (dbexpress) interface.

Compatible with Python 3.6+ on GE SignaWorksSDK MR31.0 (SUSE Linux Enterprise).
"""

import glob
import os
import re
import shlex
import subprocess

import pydicom

NUEVO_HOME = os.environ.get("NUEVO_HOME", "/export/home/sdc/nuevo")
SDC_HOME = os.environ.get("SDCHOME", "/export/home/sdc")
SDC_IMAGE_POOL = os.environ.get("SDC_IMAGE_POOL", "/export/home1/sdc_image_pool")
EXECUTE_QUERY = os.path.join(NUEVO_HOME, "scripts", "util", "executequery.sh")
DB_EXPRESS_INSTALL = os.path.join(NUEVO_HOME, "bin", "dbExpressInstall")
PATH_EXTRACT = "/export/home/service/cclass/pathExtract"

_ROW_PREFIX = "QSMXT_ROW::"
_FIELD_SEP = "::QSMXT_SEP::"


def _sdc_env():
    env = os.environ.copy()
    env.setdefault("HOME", SDC_HOME)
    env.setdefault("SDCHOME", SDC_HOME)
    env.setdefault("SDCUSER", "sdc")
    env.setdefault("NUEVO_HOME", NUEVO_HOME)
    env.setdefault("SDC_IMAGE_POOL", SDC_IMAGE_POOL)
    env.setdefault("SdC_IMAGE_POOL", SDC_IMAGE_POOL)
    env.setdefault("TERM", "vt100")
    extra_paths = [
        os.path.join(NUEVO_HOME, "scripts", "util"),
        os.path.join(NUEVO_HOME, "bin"),
        "/usr/local/bin",
        "/usr/bin",
        "/bin",
    ]
    current_path = env.get("PATH", "")
    for p in reversed(extra_paths):
        if p not in current_path.split(":"):
            current_path = p + ":" + current_path if current_path else p
    env["PATH"] = current_path
    return env


def run_sql_rows(sql):
    """Execute a SELECT returning single-column rows prefixed with _ROW_PREFIX."""
    env = _sdc_env()
    cmd = [EXECUTE_QUERY, "-c", sql]
    proc = subprocess.Popen(
        cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env=env,
        universal_newlines=True,
    )
    stdout, stderr = proc.communicate(timeout=60)
    if proc.returncode != 0:
        raise RuntimeError(
            "GE dbexpress query failed (rc={0}): {1}".format(
                proc.returncode, stderr.strip() or stdout.strip()
            )
        )
    rows = []
    for line in stdout.splitlines():
        stripped = line.strip()
        if stripped.startswith(_ROW_PREFIX):
            payload = stripped[len(_ROW_PREFIX):]
            rows.append(payload.split(_FIELD_SEP))
    return rows


def list_exams():
    """Return all exams from GE dbexpress v_exam."""
    sql = (
        "SELECT '{p}' "
        "|| coalesce(exam_id::text, '') || '{s}' "
        "|| coalesce(patient_id::text, '') || '{s}' "
        "|| coalesce(dcm_exam_id_unicode, '') || '{s}' "
        "|| coalesce(patient_name_unicode, '') || '{s}' "
        "|| coalesce(dcm_patient_id_unicode, '') || '{s}' "
        "|| coalesce(exam_uid, '') || '{s}' "
        "|| coalesce(exam_date::text, '') || '{s}' "
        "|| coalesce(exam_description_unicode, '') || '{s}' "
        "|| coalesce(image_count::text, '0') "
        "FROM v_exam ORDER BY exam_id DESC;"
    ).format(p=_ROW_PREFIX, s=_FIELD_SEP)

    exams = []
    for cols in run_sql_rows(sql):
        if len(cols) < 9:
            continue
        exams.append({
            "exam_id": int(cols[0]),
            "patient_id": int(cols[1]),
            "dcm_exam_id": cols[2],
            "patient_name": cols[3],
            "patient_dcm_id": cols[4],
            "exam_uid": cols[5],
            "exam_date": cols[6],
            "exam_description": cols[7],
            "image_count": int(cols[8] or 0),
        })
    return exams


def _classify_series_role(image_type, series_desc, sample_dicom_path=None):
    """Classify a series as 'magnitude', 'phase', 'qsm', or 'other'."""
    desc_l = (series_desc or "").lower()
    it_tokens = [t.strip().upper() for t in (image_type or "").replace("/", "\\").split("\\") if t.strip()]

    if "qsm" in desc_l and ("chi" in desc_l or "qsmxt" in desc_l or "suscept" in desc_l or "DERIVED" in it_tokens):
        return "qsm"
    if "swi" in desc_l and "DERIVED" in it_tokens:
        return "qsm"

    # Standard DICOM ImageType tokens (Siemens/Philips/GE): M or MAGNITUDE vs P or PHASE
    if "P" in it_tokens or "PHASE" in it_tokens or "PHASE MAP" in it_tokens:
        return "phase"
    if "M" in it_tokens or "MAGNITUDE" in it_tokens:
        return "magnitude"

    # Inspect a sample DICOM header for GE private tag (0043,102f) or ImageType/Rescale
    if sample_dicom_path and os.path.isfile(sample_dicom_path):
        try:
            ds = pydicom.dcmread(sample_dicom_path, stop_before_pixels=True)
            img_type = [str(x).upper() for x in getattr(ds, "ImageType", [])]
            if "P" in img_type or "PHASE" in img_type:
                return "phase"
            if "M" in img_type or "MAGNITUDE" in img_type:
                return "magnitude"
            # GE private tag (0043,102f): 0=Magnitude, 1=Phase, 2=Real, 3=Imaginary
            ge_img_type = ds.get((0x0043, 0x102F), None)
            if ge_img_type is not None:
                val = ge_img_type.value
                if isinstance(val, bytes) and len(val) >= 2:
                    val = int.from_bytes(val[:2], byteorder="little")
                if int(val) == 0:
                    return "magnitude"
                if int(val) == 1:
                    return "phase"
        except Exception:
            pass

    if any(k in desc_l for k in ("phase", "_phs", " phs", "_p_")):
        return "phase"
    if any(k in desc_l for k in ("mag", "_m_", "magnitude")):
        return "magnitude"
    return "other"


def list_series(exam_id):
    """Return all series for a given internal GE exam_id."""
    sql = (
        "SELECT '{p}' "
        "|| coalesce(image_set_id::text, '') || '{s}' "
        "|| coalesce(exam_id::text, '') || '{s}' "
        "|| coalesce(patient_id::text, '') || '{s}' "
        "|| coalesce(dcm_series_id, '') || '{s}' "
        "|| coalesce(series_uid, '') || '{s}' "
        "|| coalesce(modality, '') || '{s}' "
        "|| coalesce(image_type, '') || '{s}' "
        "|| coalesce(convert_from(series_description, 'UTF8'), '') || '{s}' "
        "|| coalesce(image_count::text, '0') || '{s}' "
        "|| coalesce(dcm_exam_id_unicode, '') "
        "FROM v_series WHERE exam_id = {eid} "
        "ORDER BY CASE WHEN dcm_series_id ~ '^[0-9]+$' THEN dcm_series_id::int ELSE 999999 END, image_set_id;"
    ).format(p=_ROW_PREFIX, s=_FIELD_SEP, eid=int(exam_id))

    series_list = []
    for cols in run_sql_rows(sql):
        if len(cols) < 10:
            continue
        item = {
            "image_set_id": int(cols[0]),
            "exam_id": int(cols[1]),
            "patient_id": int(cols[2]),
            "dcm_series_id": cols[3],
            "series_uid": cols[4],
            "modality": cols[5],
            "image_type": cols[6],
            "series_description": cols[7],
            "image_count": int(cols[8] or 0),
            "dcm_exam_id": cols[9],
        }
        pool_dir = get_series_pool_dir(item["patient_id"], item["exam_id"], item["image_set_id"])
        item["pool_dir"] = pool_dir
        sample_path = None
        if os.path.isdir(pool_dir):
            entries = sorted(os.listdir(pool_dir))
            for e in entries:
                fp = os.path.join(pool_dir, e)
                if os.path.isfile(fp):
                    sample_path = fp
                    break
        item["role"] = _classify_series_role(item["image_type"], item["series_description"], sample_path)
        series_list.append(item)
    return series_list


def get_series_pool_dir(patient_id, exam_id, image_set_id):
    """Return the GE image pool directory for (patient_id, exam_id, image_set_id)."""
    return os.path.join(
        SDC_IMAGE_POOL,
        "images",
        "p{0}".format(int(patient_id)),
        "e{0}".format(int(exam_id)),
        "s{0}".format(int(image_set_id)),
    )


def get_series_dicom_files(series_info):
    """Return sorted list of DICOM file paths in the GE image pool for a series."""
    # Primary: direct uniquely-keyed GE image pool path p<pid>/e<eid>/s<sid>
    pool_dir = series_info.get("pool_dir") or get_series_pool_dir(
        series_info["patient_id"], series_info["exam_id"], series_info["image_set_id"]
    )
    files = []
    if os.path.isdir(pool_dir):
        for name in os.listdir(pool_dir):
            fp = os.path.join(pool_dir, name)
            if os.path.isfile(fp):
                files.append(fp)

    # Fallback: GE pathExtract utility
    if not files and os.path.isfile(PATH_EXTRACT):
        dcm_exam_id = series_info.get("dcm_exam_id", "")
        dcm_series_id = series_info.get("dcm_series_id", "")
        if dcm_exam_id and dcm_series_id:
            csh_cmd = "source {0}/.cshrc; {1} {2} {3}".format(
                shlex.quote(SDC_HOME),
                shlex.quote(PATH_EXTRACT),
                shlex.quote(str(dcm_exam_id)),
                shlex.quote(str(dcm_series_id)),
            )
            proc = subprocess.Popen(
                ["/bin/csh", "-c", csh_cmd],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                env=_sdc_env(),
                universal_newlines=True,
            )
            stdout, _ = proc.communicate(timeout=60)
            for line in stdout.splitlines():
                line = line.strip()
                if line.startswith(SDC_IMAGE_POOL) and os.path.isfile(line):
                    files.append(line)

    def _sort_key(path):
        parts = os.path.basename(path).split(".")
        try:
            return (0, int(parts[-1]), path)
        except ValueError:
            return (1, 0, path)

    files.sort(key=_sort_key)
    return files


def parse_selection_file(selection_file=None):
    """Parse GE Nuevo Browser $SDC_SELECTION_FILE and return detected exam/series IDs.

    Returns dict: {"paths": [...], "exam_id": int|None, "image_set_ids": [int, ...], "study_uid": str|None}
    """
    if selection_file is None:
        selection_file = os.environ.get("SDC_SELECTION_FILE", "/usr/tmp/sdc_selection")
    result = {
        "selection_file": selection_file,
        "paths": [],
        "exam_id": None,
        "image_set_ids": [],
        "study_uid": None,
    }
    if not selection_file or not os.path.isfile(selection_file):
        return result

    pool_re = re.compile(r"/images/p(\d+)/e(\d+)/s(\d+)(?:/|$)")
    seen_series = set()
    with open(selection_file, "r", encoding="utf-8", errors="replace") as fh:
        for raw_line in fh:
            line = raw_line.strip()
            if not line:
                continue
            token = line.split()[0]
            if not os.path.exists(token):
                continue
            result["paths"].append(token)
            m = pool_re.search(token)
            if m:
                eid = int(m.group(2))
                sid = int(m.group(3))
                if result["exam_id"] is None:
                    result["exam_id"] = eid
                if sid not in seen_series:
                    seen_series.add(sid)
                    result["image_set_ids"].append(sid)

    # Also read StudyInstanceUID from first DICOM if available
    for p in result["paths"]:
        if os.path.isfile(p):
            try:
                ds = pydicom.dcmread(p, stop_before_pixels=True)
                result["study_uid"] = str(getattr(ds, "StudyInstanceUID", "")) or None
                break
            except Exception:
                continue

    return result


def auto_select_mag_phase(series_list, preferred_series_ids=None):
    """Choose best (mag_series, phase_series) pair from an exam's series list."""
    preferred = set(preferred_series_ids or [])
    mags = [s for s in series_list if s.get("role") == "magnitude"]
    phases = [s for s in series_list if s.get("role") == "phase"]

    def _pick(candidates):
        if not candidates:
            return None
        for c in candidates:
            if c["image_set_id"] in preferred:
                return c
        return candidates[0]

    mag = _pick(mags)
    phase = _pick(phases)

    # Prefer a mag/phase pair with matching SeriesDescription or image_count
    if mag and len(phases) > 1 and (not phase or phase["image_set_id"] not in preferred):
        for p in phases:
            if p["series_description"] == mag["series_description"] and p["image_count"] == mag["image_count"]:
                phase = p
                break
    elif phase and len(mags) > 1 and (not mag or mag["image_set_id"] not in preferred):
        for m in mags:
            if m["series_description"] == phase["series_description"] and m["image_count"] == phase["image_count"]:
                mag = m
                break

    return mag, phase


def next_series_number(series_list, base=900):
    """Return an unused DICOM SeriesNumber >= base for the given exam."""
    used = set()
    for s in series_list:
        try:
            used.add(int(s.get("dcm_series_id", 0)))
        except (ValueError, TypeError):
            pass
    candidate = base
    while candidate in used:
        candidate += 1
    return candidate


def install_dicom_dir(dicom_dir, log_cb=None):
    """Install a directory of DICOM files into the GE Image Database via dbExpressInstall.

    Must be executed as user `sdc` (or inside an `sdc` Nuevo session).
    Returns dict: {"installed_count": int, "output": str}
    """
    if not os.path.isdir(dicom_dir):
        raise ValueError("DICOM directory does not exist: {0}".format(dicom_dir))

    dicom_files = [
        f for f in glob.glob(os.path.join(dicom_dir, "*")) if os.path.isfile(f)
    ]
    if not dicom_files:
        raise ValueError("No DICOM files found in: {0}".format(dicom_dir))

    csh_cmd = "source {0}/.cshrc; {1} -d {2}".format(
        shlex.quote(SDC_HOME),
        shlex.quote(DB_EXPRESS_INSTALL),
        shlex.quote(os.path.abspath(dicom_dir)),
    )
    if log_cb:
        log_cb("Running GE dbExpressInstall on {0} ({1} files)...".format(dicom_dir, len(dicom_files)))

    proc = subprocess.Popen(
        ["/bin/csh", "-c", csh_cmd],
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        env=_sdc_env(),
        universal_newlines=True,
    )
    output, _ = proc.communicate(timeout=300)
    normalized = output.replace("\r", "\n")
    installed = sum(1 for line in normalized.splitlines() if line.strip().startswith("Installing"))

    if proc.returncode != 0 or installed == 0:
        raise RuntimeError(
            "dbExpressInstall failed (rc={0}, installed={1}):\n{2}".format(
                proc.returncode, installed, normalized[-2000:]
            )
        )

    if log_cb:
        log_cb("GE dbExpressInstall succeeded: {0} images installed into database.".format(installed))

    return {"installed_count": installed, "output": normalized}
