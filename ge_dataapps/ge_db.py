#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""GE SIGNAWorks / Nuevo Image Database (dbexpress) interface for all Neurodesk Data Apps.

Compatible with Python 3.6+ on GE SignaWorksSDK MR31.0 (SUSE Linux Enterprise).
"""

import glob
import os
import re
import shlex
import shutil
import subprocess
import time
import uuid

try:
    import pydicom
except ImportError:
    pydicom = None

NUEVO_HOME = os.environ.get("NUEVO_HOME", "/export/home/sdc/nuevo")
SDC_HOME = os.environ.get("SDCHOME", "/export/home/sdc")
SDC_IMAGE_POOL = os.environ.get("SDC_IMAGE_POOL", "/export/home1/sdc_image_pool")
SDC_IMPORT_DIR = os.environ.get("SDC_IMPORT_DIR", os.path.join(SDC_IMAGE_POOL, "import"))
EXECUTE_QUERY = os.path.join(NUEVO_HOME, "scripts", "util", "executequery.sh")
DB_EXPRESS_INSTALL = os.path.join(NUEVO_HOME, "bin", "dbExpressInstall")
PATH_EXTRACT_CANDIDATES = (
    "/usr/g/service/cclass/pathExtract",
    "/export/home/service/cclass/pathExtract",
)
PATH_EXTRACT = PATH_EXTRACT_CANDIDATES[0]
IMPORT_MODE_DEFAULT = os.environ.get("GE_DATAAPPS_IMPORT_MODE", "auto").strip().lower()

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
        encoding="utf-8",
        errors="replace",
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
            "patient_id": int(cols[1] or 0),
            "dcm_exam_id": cols[2],
            "patient_name": cols[3],
            "patient_dcm_id": cols[4],
            "exam_uid": cols[5],
            "exam_date": cols[6],
            "exam_description": cols[7],
            "image_count": int(cols[8] or 0),
        })
    return exams


def _inspect_dicom_component(ds):
    """Identify MR signal component ('magnitude', 'phase', 'real', 'imaginary') from a DICOM header."""
    img_type = [str(x).strip().upper() for x in getattr(ds, "ImageType", [])]
    if "R" in img_type or "REAL" in img_type:
        return "real"
    if "I" in img_type or "IMAGINARY" in img_type:
        return "imaginary"
    if "P" in img_type or "PHASE" in img_type or "PHASE MAP" in img_type:
        return "phase"
    if "M" in img_type or "MAGNITUDE" in img_type:
        return "magnitude"

    # GE private tag (0043,102F) Image Type: 0=Magnitude, 1=Phase, 2=Real, 3=Imaginary
    ge_img_type = ds.get((0x0043, 0x102F), None)
    if ge_img_type is not None:
        val = ge_img_type.value
        if isinstance(val, bytes) and len(val) >= 2:
            val = int.from_bytes(val[:2], byteorder="little")
        ge_code = int(val)
        if ge_code == 0:
            return "magnitude"
        if ge_code == 1:
            return "phase"
        if ge_code == 2:
            return "real"
        if ge_code == 3:
            return "imaginary"
    return None


def _sample_pool_files(pool_dir, max_samples=12):
    """Select a small representative sample of DICOM paths from a GE pool directory.

    Samples both leading slices (detects interleaved GE SWAN M/R/I series) and
    evenly spaced slices across the directory (detects block-ordered series).
    """
    if not pool_dir or not os.path.isdir(pool_dir):
        return []
    files = []
    for name in sorted(os.listdir(pool_dir)):
        fp = os.path.join(pool_dir, name)
        if os.path.isfile(fp):
            files.append(fp)
    n = len(files)
    if n <= max_samples:
        return files

    idxs = [0, 1, 2, 3]
    rem = max(1, max_samples - len(idxs))
    for k in range(1, rem + 1):
        idx = int(round((n - 1) * float(k) / float(rem)))
        if idx not in idxs:
            idxs.append(idx)
    return [files[i] for i in sorted(set(idxs)) if 0 <= i < n]


def _detect_series_components(sample_paths):
    """Return sorted list of detected MR signal components across sampled DICOM slices."""
    if pydicom is None or not sample_paths:
        return []
    parts = set()
    for fp in sample_paths:
        if not fp or not os.path.isfile(fp):
            continue
        try:
            ds = pydicom.dcmread(fp, stop_before_pixels=True)
            comp = _inspect_dicom_component(ds)
            if comp:
                parts.add(comp)
        except Exception:
            continue
    return sorted(parts)


def _classify_series_role(
    image_type,
    series_desc,
    sample_dicom_path=None,
    sample_dicom_paths=None,
    components=None,
):
    """Classify a series for quick UI display ('magnitude', 'phase', 'real', 'imaginary', 'complex', 'derived', 'mr', etc.)."""
    desc_l = (series_desc or "").lower()
    it_tokens = [t.strip().upper() for t in (image_type or "").replace("/", "\\").split("\\") if t.strip()]

    if "DERIVED" in it_tokens:
        if "QC_REPORT" in it_tokens:
            return "qc_report"
        if "SEGMENTATION" in it_tokens:
            return "segmentation"
        if re.search(r"\bqc\b", desc_l):
            return "qc_report"
        if any(
            k in desc_l for k in ("label", "mask", "seg", "parcellation", "lesion", "muscle", "tumour")
        ):
            return "segmentation"
        if "report" in desc_l:
            return "qc_report"
        if any(k in desc_l for k in ("qsmxt", "qsm ppb", "qsm (", "suscept", "chimap")):
            return "qsm"
        return "derived"

    if components is None:
        paths = list(sample_dicom_paths) if sample_dicom_paths else ([sample_dicom_path] if sample_dicom_path else [])
        components = _detect_series_components(paths)
    if components:
        comp_set = set(components)
        if ("real" in comp_set and "imaginary" in comp_set) or ("magnitude" in comp_set and "phase" in comp_set):
            return "complex"
        if len(comp_set) == 1:
            return components[0]

    if "R" in it_tokens or "REAL" in it_tokens:
        return "real"
    if "I" in it_tokens or "IMAGINARY" in it_tokens:
        return "imaginary"
    if "P" in it_tokens or "PHASE" in it_tokens or "PHASE MAP" in it_tokens:
        return "phase"
    if "M" in it_tokens or "MAGNITUDE" in it_tokens:
        return "magnitude"

    if any(k in desc_l for k in ("phase", "_phs", " phs", "_p_")):
        return "phase"
    if any(k in desc_l for k in ("imaginary", "_imag", " imag", "_im_")):
        return "imaginary"
    if any(k in desc_l for k in ("_real", " real", "_re_")) or desc_l.startswith("real"):
        return "real"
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
        sample_paths = _sample_pool_files(pool_dir)
        components = _detect_series_components(sample_paths)
        if components:
            item["components"] = components
        item["role"] = _classify_series_role(
            item["image_type"],
            item["series_description"],
            components=components,
        )
        series_list.append(item)
    return series_list


def _find_path_extract():
    """Locate GE's read-only `pathExtract` utility."""
    for cand in PATH_EXTRACT_CANDIDATES:
        if cand and os.path.isfile(cand):
            return cand
    return shutil.which("pathExtract")


def _parse_pathextract_output(stdout, pool_root=None):
    """Parse `pathExtract <Ex#> <Se#>` output into existing read-only DICOM file paths.

    Handles both per-file lines (standard MR31.0 output) and directory lines.
    """
    root = pool_root or SDC_IMAGE_POOL
    files = []
    seen = set()
    for raw_line in (stdout or "").splitlines():
        line = raw_line.strip()
        if not line or not line.startswith("/"):
            continue
        if root and not line.startswith(root):
            continue
        if os.path.isfile(line):
            if line not in seen:
                seen.add(line)
                files.append(line)
        elif os.path.isdir(line):
            for name in sorted(os.listdir(line)):
                fp = os.path.join(line, name)
                if os.path.isfile(fp) and fp not in seen:
                    seen.add(fp)
                    files.append(fp)
    return files


def extract_series_paths_via_pathextract(dcm_exam_id, dcm_series_id):
    """Run GE's read-only `pathExtract <Ex#> <Se#>` to resolve DICOM file paths."""
    pe_bin = _find_path_extract()
    if not pe_bin or not dcm_exam_id or not dcm_series_id:
        return []
    csh_cmd = "source {0}/.cshrc; {1} {2} {3}".format(
        shlex.quote(SDC_HOME),
        shlex.quote(pe_bin),
        shlex.quote(str(dcm_exam_id)),
        shlex.quote(str(dcm_series_id)),
    )
    proc = subprocess.Popen(
        ["/bin/csh", "-c", csh_cmd],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env=_sdc_env(),
        universal_newlines=True,
        encoding="utf-8",
        errors="replace",
    )
    stdout, _ = proc.communicate(timeout=60)
    return _parse_pathextract_output(stdout, pool_root=SDC_IMAGE_POOL)


def get_series_dicom_files(series_info):
    """Return sorted list of read-only DICOM file paths in the GE image pool for a series.

    Prefers GE's sanctioned `pathExtract <Ex#> <Se#>` command first, falling back to
    the dbexpress image-pool directory if `pathExtract` is unavailable or returns no files.
    NEVER modifies files in the image pool.
    """
    pool_dir = series_info.get("pool_dir") or get_series_pool_dir(
        series_info["patient_id"], series_info["exam_id"], series_info["image_set_id"]
    )
    files = []

    dcm_exam_id = str(series_info.get("dcm_exam_id") or "").strip()
    dcm_series_id = str(series_info.get("dcm_series_id") or "").strip()
    if dcm_exam_id and dcm_series_id:
        try:
            pe_files = extract_series_paths_via_pathextract(dcm_exam_id, dcm_series_id)
            if pe_files:
                # If multiple image_set_ids share a series number in an exam, narrow to pool_dir when present
                if pool_dir and os.path.isdir(pool_dir):
                    prefix = os.path.abspath(pool_dir) + os.sep
                    narrowed = [p for p in pe_files if os.path.abspath(p).startswith(prefix)]
                    files = narrowed if narrowed else pe_files
                else:
                    files = pe_files
        except Exception:
            files = []

    if not files and os.path.isdir(pool_dir):
        for name in os.listdir(pool_dir):
            fp = os.path.join(pool_dir, name)
            if os.path.isfile(fp):
                files.append(fp)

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

    # Special fast-path for QSMxT (supports Mag+Phase, Real+Imag, and combined GE SWAN/Complex series)
    role_ids = [r["id"] for r in roles]
    if manifest.get("id") == "qsmxt" and "magnitude" in role_ids and "phase" in role_ids:
        qsm_map = auto_select_qsm_roles(series_list, preferred)
        for rid in role_ids:
            assigned[rid] = qsm_map.get(rid)
        return assigned

    def _hint_matches(text, hint):
        if len(hint) <= 3:
            return re.search(r"(?:^|[^a-z0-9])" + re.escape(hint) + r"(?:[^a-z0-9]|$)", text) is not None
        return hint in text

    for role in roles:
        rid = role["id"]
        hints = [h.lower() for h in role.get("description_hints", [])]
        excludes = [e.lower() for e in role.get("exclude_hints", [])]
        required = bool(role.get("required", True))
        strict_directional = bool(hints and excludes and len(roles) > 1)

        def _score(s):
            if s["image_set_id"] in used_ids:
                return -1000
            desc = (s.get("series_description") or "").lower()
            srole = (s.get("role") or "").lower()
            # Exclude phase/real/imaginary images for structural/intensity apps unless explicitly requested
            if srole in ("phase", "real", "imaginary") and rid not in ("phase", "real", "imaginary"):
                return -500
            if any(_hint_matches(desc, ex) for ex in excludes):
                return -200
            score = 0
            if s["image_set_id"] in preferred:
                score += 50
            if hints:
                if any(_hint_matches(desc, h) or h == srole for h in hints):
                    score += 100
                elif not required or strict_directional:
                    return -100  # Don't auto-bind optional or mutually-exclusive multi-series roles without a hint match
            elif rid in ("t1", "t1w") and (srole == "t1w" or any(_hint_matches(desc, k) for k in ("t1", "mprage", "bravo", "fspgr"))):
                score += 80
            elif rid in ("flair", "dwi", "t2", "t2w") and (_hint_matches(desc, rid) or rid == srole):
                score += 80
            elif not required:
                return -100  # Never auto-bind optional roles without an explicit hint or contrast match
            if srole == "magnitude":
                score += 15
            return score

        ranked = sorted(pool, key=_score, reverse=True)
        best = ranked[0] if ranked and _score(ranked[0]) > -100 else None
        if best is None and required and not strict_directional:
            # Fallback to first unused series in pool for single-role / generic apps only
            best = next((s for s in pool if s["image_set_id"] not in used_ids), None)
        assigned[rid] = best
        if best is not None:
            used_ids.add(best["image_set_id"])

    return assigned


def _pick_series(candidates, preferred_set):
    if not candidates:
        return None
    for c in candidates:
        if c["image_set_id"] in preferred_set:
            return c
    return candidates[0]


def _pair_by_desc_and_count(primary, others, preferred_set):
    chosen = _pick_series(others, preferred_set)
    if primary and len(others) > 1 and (not chosen or chosen["image_set_id"] not in preferred_set):
        for cand in others:
            if (
                cand.get("series_description") == primary.get("series_description")
                and cand.get("image_count") == primary.get("image_count")
            ):
                return cand
    return chosen


def auto_select_mag_phase(series_list, preferred_series_ids=None):
    """Choose best (mag_series, phase_series) pair from an exam's series list."""
    preferred = set(preferred_series_ids or [])
    mags = [s for s in series_list if s.get("role") == "magnitude"]
    phases = [s for s in series_list if s.get("role") == "phase"]

    mag = _pick_series(mags, preferred)
    phase = _pair_by_desc_and_count(mag, phases, preferred)
    if phase and not (mag and mag["image_set_id"] in preferred):
        mag = _pair_by_desc_and_count(phase, mags, preferred) or mag

    return mag, phase


def auto_select_qsm_roles(series_list, preferred_series_ids=None):
    """Choose best QSMxT input role mapping across Mag+Phase, Real+Imag, or combined GE SWAN/Complex series."""
    preferred = set(preferred_series_ids or [])
    complexes = [s for s in series_list if s.get("role") == "complex"]
    mags = [s for s in series_list if s.get("role") == "magnitude"]
    phases = [s for s in series_list if s.get("role") == "phase"]
    reals = [s for s in series_list if s.get("role") == "real"]
    imags = [s for s in series_list if s.get("role") == "imaginary"]

    pref_complex = next((s for s in complexes if s["image_set_id"] in preferred), None)
    pref_ri = any(s["image_set_id"] in preferred for s in reals + imags)
    pref_mp = any(s["image_set_id"] in preferred for s in phases)

    # 1. User explicitly selected a combined complex series (e.g., GE SWAN Mag+Real+Imag)
    if pref_complex is not None:
        return {"complex": pref_complex, "magnitude": None, "phase": None, "real": None, "imaginary": None}

    # 2. Separate Real + Imaginary pair (preferred by selection, or when no Mag+Phase pair exists)
    if reals and imags and (pref_ri or not (mags and phases)):
        real_s = _pick_series(reals, preferred)
        imag_s = _pair_by_desc_and_count(real_s, imags, preferred)
        if imag_s and not (real_s and real_s["image_set_id"] in preferred):
            real_s = _pair_by_desc_and_count(imag_s, reals, preferred) or real_s
        # Optional matching magnitude series if same image_count or explicitly preferred
        matched_mag = next((m for m in mags if m["image_set_id"] in preferred), None)
        if matched_mag is None and real_s is not None:
            matched_mag = next(
                (m for m in mags if m.get("image_count") == real_s.get("image_count")),
                None,
            )
        return {"complex": None, "magnitude": matched_mag, "phase": None, "real": real_s, "imaginary": imag_s}

    # 3. Standard separate Magnitude + Phase pair
    if mags and phases and (pref_mp or not complexes):
        mag, phs = auto_select_mag_phase(series_list, preferred)
        return {"complex": None, "magnitude": mag, "phase": phs, "real": None, "imaginary": None}

    # 4. Combined single-series GE SWAN / Complex series (Mag+Real+Imag, Real+Imag, or Mag+Phase)
    if complexes:
        return {"complex": complexes[0], "magnitude": None, "phase": None, "real": None, "imaginary": None}

    # 5. Partial fallback
    mag, phs = auto_select_mag_phase(series_list, preferred)
    real_s = _pick_series(reals, preferred)
    imag_s = _pick_series(imags, preferred)
    return {"complex": None, "magnitude": mag, "phase": phs, "real": real_s, "imaginary": imag_s}


def default_series_base():
    """Return default starting SeriesNumber for derived outputs (default 500, overridable via GE_DATAAPPS_SERIES_BASE)."""
    raw = os.environ.get("GE_DATAAPPS_SERIES_BASE", "").strip()
    if raw:
        try:
            val = int(raw)
            if val > 0:
                return val
        except ValueError:
            pass
    return 500


def allocate_series_numbers(series_list, count=1, base=None):
    """Allocate `count` contiguous free SeriesNumbers >= base with zero gap collisions."""
    n = max(1, int(count))
    start = default_series_base() if base is None else max(1, int(base))
    used = set()
    for s in series_list:
        try:
            used.add(int(s.get("dcm_series_id", 0)))
        except (ValueError, TypeError):
            pass
    candidate = start
    while any((candidate + i) in used for i in range(n)):
        candidate += 1
    return [candidate + i for i in range(n)]


def next_series_number(series_list, base=None):
    return allocate_series_numbers(series_list, count=1, base=base)[0]


def _install_via_sdcopen(
    dicom_dir,
    dicom_files,
    import_dir=None,
    exam_id=None,
    expected_series_uid=None,
    timeout_secs=45.0,
    log_cb=None,
):
    """Import DICOMs using GE's two-step `.sdcopen` hot-folder convention (`moveDICOM`).

    1. Copy directory into `/export/home1/sdc_image_pool/import/<job_name>` (safe across partitions).
    2. Atomically rename `<job_name>` -> `<job_name>.sdcopen` so GE's `ImageImporter` ingests it.
    3. Wait for GE's `ImageImporter` daemon to consume `<job_name>.sdcopen` (and appear in `v_series`).
    """
    target_import_dir = import_dir or SDC_IMPORT_DIR
    if not os.path.isdir(target_import_dir) or not os.access(target_import_dir, os.W_OK | os.X_OK):
        return None

    job_name = "neurodesk_{0}_{1}".format(int(time.time()), uuid.uuid4().hex[:8])
    staging_dir = os.path.join(target_import_dir, job_name)
    sdcopen_dir = staging_dir + ".sdcopen"

    if log_cb:
        log_cb(
            "Staging {0} DICOMs via GE hot-folder ({1})...".format(
                len(dicom_files), os.path.basename(sdcopen_dir)
            )
        )

    shutil.copytree(dicom_dir, staging_dir)
    # Ensure group-writable permissions so GE's sdc/informix ImageImporter can read and remove it
    try:
        os.chmod(staging_dir, 0o775)
        for root, dirs, files in os.walk(staging_dir):
            for d in dirs:
                os.chmod(os.path.join(root, d), 0o775)
            for fn in files:
                os.chmod(os.path.join(root, fn), 0o664)
    except OSError:
        pass

    # Atomic rename on the same filesystem triggers GE's ImageImporter daemon
    os.rename(staging_dir, sdcopen_dir)

    deadline = time.time() + float(timeout_secs)
    consumed = False
    verified_in_db = False
    while time.time() < deadline:
        if not os.path.exists(sdcopen_dir):
            consumed = True
            if exam_id is None or not expected_series_uid:
                break
            # Brief check for dbexpress commit visibility after daemon removes .sdcopen
            try:
                cur = list_series(exam_id)
                hit = next((s for s in cur if s.get("series_uid") == expected_series_uid), None)
                if hit and int(hit.get("image_count", 0)) >= len(dicom_files):
                    verified_in_db = True
                    break
            except Exception:
                break
        elif exam_id is not None and expected_series_uid:
            try:
                cur = list_series(exam_id)
                hit = next((s for s in cur if s.get("series_uid") == expected_series_uid), None)
                if hit and int(hit.get("image_count", 0)) >= len(dicom_files):
                    verified_in_db = True
                    consumed = True
                    break
            except Exception:
                pass
        time.sleep(0.5)

    if consumed:
        # Allow a tiny settle window if consumed but v_series wasn't queried
        if not verified_in_db and exam_id is not None and expected_series_uid:
            for _ in range(10):
                try:
                    cur = list_series(exam_id)
                    hit = next((s for s in cur if s.get("series_uid") == expected_series_uid), None)
                    if hit and int(hit.get("image_count", 0)) >= len(dicom_files):
                        verified_in_db = True
                        break
                except Exception:
                    break
                time.sleep(0.5)
        if log_cb:
            log_cb(
                "GE ImageImporter (.sdcopen) ingested {0} images cleanly.".format(len(dicom_files))
            )
        return {
            "method": "sdcopen",
            "installed_count": len(dicom_files),
            "verified_in_db": verified_in_db,
            "output": "Imported via {0}".format(sdcopen_dir),
        }

    # Not picked up before timeout — clean up untouched .sdcopen directory so we don't leave orphans
    shutil.rmtree(sdcopen_dir, ignore_errors=True)
    return None


def _install_via_dbexpress(dicom_dir, dicom_files, log_cb=None):
    """Import a directory of DICOM files directly via GE's synchronous `dbExpressInstall`."""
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
        encoding="utf-8",
        errors="replace",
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

    return {"method": "dbexpress", "installed_count": installed, "output": normalized}


def install_dicom_dir(
    dicom_dir,
    log_cb=None,
    exam_id=None,
    expected_series_uid=None,
    import_mode=None,
    import_dir=None,
    sdcopen_timeout=45.0,
):
    """Install a directory of DICOM files into the GE Image Database.

    Import mode (`GE_DATAAPPS_IMPORT_MODE` or `import_mode` arg):
      - `auto` (default): Uses GE's `moveDICOM` hot-folder (`/export/home1/sdc_image_pool/import/*.sdcopen`)
        first so GE's native `ImageImporter` daemon ingests the series and refreshes the GE Browser UI,
        with automatic fallback to `dbExpressInstall -d <dir>` if the hot-folder daemon is inactive.
      - `sdcopen`: Requires `.sdcopen` hot-folder ingestion (no fallback).
      - `dbexpress`: Uses `dbExpressInstall -d <dir>` directly.
    """
    if not os.path.isdir(dicom_dir):
        raise ValueError("DICOM directory does not exist: {0}".format(dicom_dir))

    dicom_files = [
        f for f in glob.glob(os.path.join(dicom_dir, "*")) if os.path.isfile(f)
    ]
    if not dicom_files:
        raise ValueError("No DICOM files found in: {0}".format(dicom_dir))

    mode = (import_mode or os.environ.get("GE_DATAAPPS_IMPORT_MODE", IMPORT_MODE_DEFAULT) or "auto").strip().lower()
    if mode not in ("auto", "sdcopen", "dbexpress"):
        raise ValueError("Invalid GE import mode: {0!r} (expected auto, sdcopen, or dbexpress)".format(mode))

    if mode in ("auto", "sdcopen"):
        res = _install_via_sdcopen(
            dicom_dir,
            dicom_files,
            import_dir=import_dir,
            exam_id=exam_id,
            expected_series_uid=expected_series_uid,
            timeout_secs=sdcopen_timeout,
            log_cb=log_cb,
        )
        if res is not None:
            return res
        if mode == "sdcopen":
            raise RuntimeError(
                "GE ImageImporter did not consume .sdcopen directory in {0} within {1}s.".format(
                    import_dir or SDC_IMPORT_DIR, sdcopen_timeout
                )
            )
        if log_cb:
            log_cb("GE .sdcopen hot-folder inactive or timed out; falling back to dbExpressInstall...")

    return _install_via_dbexpress(dicom_dir, dicom_files, log_cb=log_cb)
