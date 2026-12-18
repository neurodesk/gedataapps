#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Per-run processing log file writer for Neurodesk GE SIGNAWorks Data Apps.

Writes a timestamped, mode-0600 log file for every GUI or CLI processing run,
capturing run metadata (app, exam, input series, resolved options), all engine
log lines, progress updates, and final success/failure summary.

Compatible with Python 3.6+ (stdlib-only).
"""

import json
import os
import re
import socket
import stat
import sys
import tempfile
import threading
import time

from . import __version__

_PACKAGE_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_SAFE_TOKEN_RE = re.compile(r"[^A-Za-z0-9._-]+")


def _sanitize_token(value, fallback="unknown", max_len=32):
    raw = "" if value is None else str(value).strip()
    cleaned = _SAFE_TOKEN_RE.sub("_", raw).strip("._-")
    if not cleaned:
        return fallback
    return cleaned[:max_len]


def _ensure_writable_dir(path, mode=None):
    if not path:
        return None
    try:
        if mode is not None:
            os.makedirs(path, mode=mode, exist_ok=True)
            try:
                os.chmod(path, mode)
            except OSError:
                pass
        else:
            os.makedirs(path, exist_ok=True)
        if os.path.isdir(path) and os.access(path, os.W_OK | os.X_OK):
            return path
    except OSError:
        pass
    return None


def resolve_log_dir(log_dir=None):
    """Determine the target directory for per-run processing log files.

    Precedence:
      1. Explicit `log_dir` argument (`--log-dir`).
      2. `GE_DATAAPPS_LOG_DIR` environment variable.
      3. `<install_dir>/logs` (e.g. `/opt/gehc/mr_neurodesk_dataapps/logs`) if already
         created by the installer and writable.
      4. `~/.neurodesk_ge_dataapps/logs` (mode 0700).
      5. `<tmp>/neurodesk_ge_dataapps_logs_<uid>` (mode 0700).
    """
    if log_dir:
        resolved = _ensure_writable_dir(os.path.abspath(log_dir))
        if resolved:
            return resolved
        raise OSError("Requested log directory is not writable: {0}".format(log_dir))

    env_dir = os.environ.get("GE_DATAAPPS_LOG_DIR", "").strip()
    if env_dir:
        resolved = _ensure_writable_dir(os.path.abspath(env_dir))
        if resolved:
            return resolved

    install_logs = os.path.join(_PACKAGE_ROOT, "logs")
    if os.path.isdir(install_logs) and os.access(install_logs, os.W_OK | os.X_OK):
        return install_logs

    home_dir = os.path.expanduser("~")
    if home_dir and home_dir != "~" and os.path.isdir(home_dir):
        resolved = _ensure_writable_dir(os.path.join(home_dir, ".neurodesk_ge_dataapps", "logs"), mode=0o700)
        if resolved:
            return resolved

    uid = os.getuid() if hasattr(os, "getuid") else 0
    fallback = os.path.join(tempfile.gettempdir(), "neurodesk_ge_dataapps_logs_{0}".format(uid))
    resolved = _ensure_writable_dir(fallback, mode=0o700)
    if resolved:
        return resolved
    raise OSError("Unable to find a writable processing log directory.")


def build_log_filename(app_id, exam_info=None, role_series_map=None, timestamp=None):
    """Build a PHI-free, sortable log filename: YYYYMMDD_HHMMSS_<app>_exam<id>[_s<num>].log."""
    ts = timestamp or time.strftime("%Y%m%d_%H%M%S")
    parts = [ts, _sanitize_token(app_id, "app", max_len=24)]

    exam_tok = None
    if isinstance(exam_info, dict):
        exam_tok = exam_info.get("dcm_exam_id") or exam_info.get("exam_id")
    if exam_tok is not None and str(exam_tok).strip():
        parts.append("exam" + _sanitize_token(exam_tok, "0", max_len=16))

    if isinstance(role_series_map, dict):
        for s in role_series_map.values():
            if isinstance(s, dict):
                ser_tok = s.get("dcm_series_id") or s.get("image_set_id")
                if ser_tok is not None and str(ser_tok).strip():
                    parts.append("s" + _sanitize_token(ser_tok, "0", max_len=12))
                    break

    return "_".join(parts) + ".log"


def _open_mode_0600(path, exclusive=False):
    flags = os.O_WRONLY | os.O_CREAT
    flags |= os.O_EXCL if exclusive else os.O_APPEND
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    fd = os.open(path, flags, 0o600)
    try:
        st = os.fstat(fd)
        if stat.S_ISREG(st.st_mode):
            if hasattr(os, "fchmod"):
                os.fchmod(fd, 0o600)
            else:
                os.chmod(path, 0o600)
    except OSError:
        pass
    return os.fdopen(fd, "w", encoding="utf-8", errors="replace")


class RunLogger(object):
    """Thread-safe, line-flushed per-run processing log file."""

    def __init__(self, path, fh):
        self.path = path
        self._fh = fh
        self._lock = threading.Lock()
        self._closed = False

    @classmethod
    def create(cls, app_id, exam_info=None, role_series_map=None, log_dir=None, log_file=None):
        if log_file:
            target = os.path.abspath(log_file)
            parent = os.path.dirname(target)
            if parent:
                os.makedirs(parent, exist_ok=True)
            fh = _open_mode_0600(target, exclusive=False)
            return cls(target, fh)

        target_dir = resolve_log_dir(log_dir=log_dir)
        base_name = build_log_filename(app_id, exam_info=exam_info, role_series_map=role_series_map)
        stem, ext = os.path.splitext(base_name)
        pid = os.getpid()

        for attempt in range(100):
            if attempt == 0:
                cand = os.path.join(target_dir, base_name)
            else:
                cand = os.path.join(target_dir, "{0}_p{1}_{2}{3}".format(stem, pid, attempt, ext))
            try:
                fh = _open_mode_0600(cand, exclusive=True)
                return cls(cand, fh)
            except FileExistsError:
                continue
        raise RuntimeError("Could not allocate unique log file in " + target_dir)

    def _write_raw(self, text):
        with self._lock:
            if self._closed or self._fh is None:
                return
            try:
                self._fh.write(text)
                self._fh.flush()
            except OSError:
                pass

    def write_header(self, manifest, exam_info, role_series_map, resolved_options, n_procs=None, bundles_dir=None):
        host = ""
        try:
            host = socket.gethostname()
        except Exception:
            host = "unknown"

        lines = [
            "================================================================================",
            "Neurodesk GE SIGNAWorks Data App Processing Log",
            "Started        : {0} (UTC {1})".format(
                time.strftime("%Y-%m-%d %H:%M:%S %Z").strip(),
                time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            ),
            "Framework      : ge_dataapps v{0} (Python {1} on {2})".format(
                __version__, sys.version.split()[0], host
            ),
            "App            : {0} ({1}, manifest v{2})".format(
                manifest.get("id", "unknown"),
                manifest.get("ge", {}).get("app_name", ""),
                manifest.get("version", ""),
            ),
        ]
        if isinstance(exam_info, dict):
            lines.append(
                "Exam           : dcm_exam_id={0}, exam_id={1}".format(
                    exam_info.get("dcm_exam_id", ""), exam_info.get("exam_id", "")
                )
            )
        if isinstance(role_series_map, dict):
            role_parts = []
            for rid, s in role_series_map.items():
                if isinstance(s, dict):
                    role_parts.append(
                        "{0}=Series #{1} (id={2}, role={3}, {4} imgs, '{5}')".format(
                            rid,
                            s.get("dcm_series_id", ""),
                            s.get("image_set_id", ""),
                            s.get("role", ""),
                            s.get("image_count", ""),
                            s.get("series_description", ""),
                        )
                    )
            if role_parts:
                lines.append("Inputs         : " + "; ".join(role_parts))
        if resolved_options is not None:
            lines.append("Options        : " + json.dumps(resolved_options, sort_keys=True))
        if n_procs is not None:
            lines.append("Threads        : {0}".format(n_procs))
        if bundles_dir:
            lines.append("Bundles dir    : {0}".format(bundles_dir))
        lines.append("Log file       : {0}".format(self.path))
        lines.append("================================================================================")
        self._write_raw("\n".join(lines) + "\n")

    def log(self, msg):
        ts = time.strftime("%H:%M:%S")
        text = str(msg)
        if "\n" in text:
            formatted = "\n".join("[{0}] {1}".format(ts, ln) for ln in text.splitlines()) + "\n"
        else:
            formatted = "[{0}] {1}\n".format(ts, text)
        self._write_raw(formatted)

    def progress(self, frac, msg):
        ts = time.strftime("%H:%M:%S")
        try:
            pct = int(round(max(0.0, min(1.0, float(frac))) * 100.0))
        except Exception:
            pct = 0
        self._write_raw("[{0}] [{1:3d}%] {2}\n".format(ts, pct, msg))

    def write_success(self, result, elapsed_seconds):
        lines = [
            "--------------------------------------------------------------------------------",
            "Status         : SUCCESS",
            "Finished       : {0} (elapsed {1:.2f}s)".format(
                time.strftime("%Y-%m-%d %H:%M:%S %Z").strip(), float(elapsed_seconds)
            ),
        ]
        if isinstance(result, dict):
            imported = result.get("imported_series") or []
            if imported:
                lines.append("Imported series: {0}".format(len(imported)))
                for s in imported:
                    lines.append(
                        "  - Series #{0}: {1} ({2} imgs, uid={3})".format(
                            s.get("series_number", ""),
                            s.get("series_description", ""),
                            s.get("image_count", ""),
                            s.get("series_uid", ""),
                        )
                    )
            if result.get("probe_json_path"):
                lines.append("Probe report   : {0}".format(result["probe_json_path"]))
        lines.append("================================================================================")
        self._write_raw("\n".join(lines) + "\n")

    def write_error(self, exc, tb_text, elapsed_seconds, cancelled=False):
        status = "CANCELLED" if cancelled else "FAILED"
        lines = [
            "--------------------------------------------------------------------------------",
            "Status         : {0}".format(status),
            "Finished       : {0} (elapsed {1:.2f}s)".format(
                time.strftime("%Y-%m-%d %H:%M:%S %Z").strip(), float(elapsed_seconds)
            ),
            "Error          : {0}".format(exc if str(exc) else exc.__class__.__name__),
        ]
        if tb_text:
            lines.append("Traceback:\n" + tb_text.rstrip("\n"))
        lines.append("================================================================================")
        self._write_raw("\n".join(lines) + "\n")

    def close(self):
        with self._lock:
            if not self._closed and self._fh is not None:
                try:
                    self._fh.flush()
                    self._fh.close()
                except OSError:
                    pass
            self._closed = True
