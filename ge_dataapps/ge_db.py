#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""GE SIGNAWorks / Nuevo Image Database (dbexpress) interface for all Neurodesk Data Apps.

Compatible with Python 3.6+ on GE SignaWorksSDK MR31.0 (SUSE Linux Enterprise).
"""

import glob
import os
import re
import shlex
import subprocess

try:
    import pydicom
except ImportError:
    pydicom = None

NUEVO_HOME = os.environ.get("NUEVO_HOME", "/export/home/sdc/nuevo")
SDC_HOME = os.environ.get("SDCHOME", "/export/home/sdc")
SDC_IMAGE_POOL = os.environ.get("SDC_IMAGE_POOL", "/export/home1/sdc_image_pool")
EXECUTE_QUERY = os.path.join(NUEVO_HOME, "scripts", "util", "executequery.sh")
DB_EXPRESS_INSTALL = os.path.join(NUEVO_HOME, "bin", "dbExpressInstall")
PATH_EXTRACT = "/export/home/service/cclass/pathExtract"

_ROW_PREFIX = "GEDATA_ROW::"
_FIELD_SEP = "::GEDATA_SEP::"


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
    """Classify a series for quick UI display ('magnitude', 'phase', 'derived', 'mr', etc.)."""
    desc_l = (series_desc or "").lower()
    it_tokens = [t.strip().upper() for t in (image_type or "").replace("/", "\\").split("\\") if t.strip()]

    if "DERIVED" in it_tokens:
        if "QC_REPORT" in it_tokens or "qc" in desc_l or "report" in desc_l:
            return "qc_report"
        if "SEGMENTATION" in it_tokens or any(
            k in desc_l for k in ("label", "mask", "seg", "parcellation", "lesion", "muscle", "tumour")
        ):
            return "segmentation"
        if any(k in desc_l for k in ("qsmxt", "qsm ppb", "qsm (", "suscept", "chimap")):
            return "qsm"
        return "derived"

    if "P" in it_tokens or "PHASE" in it_tokens or "PHASE MAP" in it_tokens:
        return "phase"
    if "M" in it_tokens or "MAGNITUDE" in it_tokens:
        return "magnitude"

    if pydicom is not None and sample_dicom_path and os.path.isfile(sample_dicom_path):
        try:
            ds = pydicom.dcmread(sample_dicom_path, stop_before_pixels=True)
            img_type = [str(x).upper() for x in getattr(ds, "ImageType", [])]
            if "P" in img_type or "PHASE" in img_type:
                return "phase"
            if "M" in img_type or "MAGNITUDE" in img_type:
                return "magnitude"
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
    if "flair" in desc_l or "dark_fluid" in desc_l or "dark-fluid" in desc_l:
        return "flair"
    if any(k in desc_l for k in ("dwi", "dti", "diff", "tensor")):
        return "dwi"
    if any(k in desc_l for k in ("t1", "mprage", "bravo", "fspgr")):
        return "t1w"
    return "mr"


def get_series_pool_dir(patient_id, exam_id, image_set_id):
    return os.path.join(
        SDC_IMAGE_POOL,
        "images",
        "p{0}".format(int(patient_id)),
        "e{0}".format(int(exam_id)),
        "s{0}".format(int(image_set_id)),
    )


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
            for e in sorted(os.listdir(pool_dir)):
                fp = os.path.join(pool_dir, e)
                if os.path.isfile(fp):
                    sample_path = fp
                    break
        item["role"] = _classify_series_role(item["image_type"], item["series_description"], sample_path)
        series_list.append(item)
    return series_list


def get_series_dicom_files(series_info):
    """Return sorted list of DICOM file paths in the GE image pool for a series."""
    pool_dir = series_info.get("pool_dir") or get_series_pool_dir(
        series_info["patient_id"], series_info["exam_id"], series_info["image_set_id"]
    )
    files = []
    if os.path.isdir(pool_dir):
        for name in os.listdir(pool_dir):
            fp = os.path.join(pool_dir, name)
            if os.path.isfile(fp):
                files.append(fp)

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
    """Parse GE Nuevo Browser $SDC_SELECTION_FILE and return detected exam/series IDs."""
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
            for token in raw_line.strip().split():
                if not token.startswith("/"):
                    continue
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

    if pydicom is not None:
        for p in result["paths"]:
            if os.path.isfile(p):
                try:
                    ds = pydicom.dcmread(p, stop_before_pixels=True)
                    result["study_uid"] = str(getattr(ds, "StudyInstanceUID", "")) or None
                    break
                except Exception:
                    continue

    return result


def auto_assign_roles(manifest, series_list, preferred_series_ids=None):
    """Auto-assign GE database series to a manifest's declared [[inputs.roles]].

    Returns Ordered dict {role_id: series_dict_or_None}.
    """
    preferred = list(preferred_series_ids or [])
    roles = manifest.get("inputs", {}).get("roles", [])
    if not roles:
        roles = [{"id": "primary", "required": True}]

    # Filter out derived/QC series as primary inputs unless no original series exist
    orig = [s for s in series_list if s.get("role") not in ("qsm", "segmentation", "qc_report", "derived")]
    pool = orig if orig else list(series_list)

    assigned = {}
    used_ids = set()

    # Special fast-path for QSMxT magnitude + phase pairing
    role_ids = [r["id"] for r in roles]
    if "magnitude" in role_ids and "phase" in role_ids:
        mag, phs = auto_select_mag_phase(series_list, preferred)
        assigned["magnitude"] = mag
        assigned["phase"] = phs
        return assigned

    for role in roles:
        rid = role["id"]
        hints = [h.lower() for h in role.get("description_hints", [])]
        excludes = [e.lower() for e in role.get("exclude_hints", [])]
        required = bool(role.get("required", True))

        def _score(s):
            if s["image_set_id"] in used_ids:
                return -1000
            desc = (s.get("series_description") or "").lower()
            srole = (s.get("role") or "").lower()
            # Exclude phase images for structural/intensity apps unless explicitly requested
            if srole == "phase" and rid not in ("phase",):
                return -500
            if any(ex in desc for ex in excludes):
                return -200
            score = 0
            if s["image_set_id"] in preferred:
                score += 50
            if hints:
                if any(h in desc or h == srole for h in hints):
                    score += 100
                elif not required:
                    return -100  # Don't auto-bind optional role without a hint match
            elif rid in ("t1", "t1w") and (srole == "t1w" or any(k in desc for k in ("t1", "mprage", "bravo", "fspgr"))):
                score += 80
            elif rid in ("flair", "dwi", "t2", "t2w") and (rid in desc or rid == srole):
                score += 80
            if srole == "magnitude":
                score += 15
            return score

        ranked = sorted(pool, key=_score, reverse=True)
        best = ranked[0] if ranked and _score(ranked[0]) > -100 else None
        if best is None and required:
            # Fallback to first unused series in pool
            best = next((s for s in pool if s["image_set_id"] not in used_ids), None)
        assigned[rid] = best
        if best is not None:
            used_ids.add(best["image_set_id"])

    return assigned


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
    """Install a directory of DICOM files into the GE Image Database via dbExpressInstall."""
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
