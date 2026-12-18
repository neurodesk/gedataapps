#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Host-owned scanner utility binaries (single pinned dcm2niix capability)."""

import hashlib
import os
import shutil
import tempfile
import urllib.request
import zipfile

DCM2NIIX_VERSION = "v1.0.20261029"
DCM2NIIX_LINUX_URL = (
    "https://github.com/rordenlab/dcm2niix/releases/download/"
    "v1.0.20261029/dcm2niix_lnx.zip"
)
DCM2NIIX_LINUX_SHA256 = "decc03fe9c08e696700876bd0e28fbc1dda5be11979905dfa5a5e01063cdf758"

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
HOST_TOOLS_DIR = os.environ.get(
    "GE_DATAAPPS_HOST_TOOLS_DIR",
    os.path.join(REPO_ROOT, "host_tools"),
)


def _sha256_file(path):
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        while True:
            chunk = fh.read(1024 * 1024)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest().lower()


def find_dcm2niix(host_tools_dir=None, bundles_dir=None, include_system_fallbacks=True):
    """Locate the shared host dcm2niix binary (installed once per GE adapter)."""
    candidates = [
        os.path.join(host_tools_dir or HOST_TOOLS_DIR, "dcm2niix"),
        os.path.join(REPO_ROOT, "host_tools", "dcm2niix"),
        os.path.join(REPO_ROOT, "bin", "dcm2niix"),
    ]
    if bundles_dir and os.path.isdir(bundles_dir):
        candidates.append(os.path.join(bundles_dir, "dcm2niix"))
    if include_system_fallbacks:
        candidates.extend([
            "/usr/local/bin/dcm2niix",
            "/export/home/sdc/.qsmxt/bin/dcm2niix",
            os.path.expanduser("~/.qsmxt/bin/dcm2niix"),
        ])
    for cand in candidates:
        if cand and os.path.isfile(cand):
            return cand
    if include_system_fallbacks:
        return shutil.which("dcm2niix")
    return None


def install_dcm2niix(host_tools_dir=None, force=False, log_cb=None):
    """Download, SHA-256 verify, and install the pinned Linux x64 dcm2niix once."""
    target_dir = host_tools_dir or HOST_TOOLS_DIR
    os.makedirs(target_dir, exist_ok=True)
    dst = os.path.join(target_dir, "dcm2niix")
    if os.path.isfile(dst) and not force:
        return dst

    tmp_dir = tempfile.mkdtemp(prefix="gedataapps_dcm2niix_")
    try:
        zip_path = os.path.join(tmp_dir, "dcm2niix_lnx.zip")
        if log_cb:
            log_cb("Downloading pinned dcm2niix {0}...".format(DCM2NIIX_VERSION))
        req = urllib.request.Request(DCM2NIIX_LINUX_URL, headers={"User-Agent": "neurodesk-gedataapps/2.0"})
        with urllib.request.urlopen(req, timeout=300) as resp, open(zip_path, "wb") as out_fh:
            shutil.copyfileobj(resp, out_fh)
        got = _sha256_file(zip_path)
        if got != DCM2NIIX_LINUX_SHA256:
            raise RuntimeError(
                "dcm2niix SHA-256 mismatch: expected {0}, got {1}".format(DCM2NIIX_LINUX_SHA256, got)
            )
        with zipfile.ZipFile(zip_path, "r") as zf:
            member = next((m for m in zf.namelist() if os.path.basename(m) == "dcm2niix"), None)
            if not member:
                raise RuntimeError("dcm2niix binary not found in archive")
            with zf.open(member) as src_fh, open(dst, "wb") as out_fh:
                shutil.copyfileobj(src_fh, out_fh)
        os.chmod(dst, 0o755)
        return dst
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)
