#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Single-file air-gapped USB site-kit packer for GE SIGNAWorks.

Concatenates the app-agnostic GE adapter + pinned dcm2niix + chosen UNTOUCHED
neurodesk/webapps linux-x64 CLI archives + signed scanner-catalog.json into one
offline transfer tarball without rebuilding or modifying any webapps archive.
"""

import argparse
import hashlib
import os
import shutil
import tarfile
import tempfile

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _sha256_file(path):
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        while True:
            chunk = fh.read(1024 * 1024)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest().lower()


def _install_site_kit_script():
    return """#!/bin/bash
set -euo pipefail
KIT_DIR="$(cd "$(dirname "$0")" && pwd)"
INSTALL_DIR="/opt/gehc/mr_neurodesk_dataapps"
TRUSTED_PUBKEY=""

while [ $# -gt 0 ]; do
  case "$1" in
    --install-dir) INSTALL_DIR="$2"; shift 2 ;;
    --trusted-pubkey) TRUSTED_PUBKEY="$2"; shift 2 ;;
    *) INSTALL_DIR="$1"; shift ;;
  esac
done

mkdir -p "${INSTALL_DIR}/bundles" "${INSTALL_DIR}/bin" "${INSTALL_DIR}/host_tools" "${INSTALL_DIR}/logs"
rm -rf "${INSTALL_DIR}/ge_dataapps"
cp -r "${KIT_DIR}/adapter/ge_dataapps" "${INSTALL_DIR}/"
cp "${KIT_DIR}/adapter/run_ge_dataapp" "${INSTALL_DIR}/run_ge_dataapp"
chmod 755 "${INSTALL_DIR}/run_ge_dataapp"

if [ -f "${KIT_DIR}/host_tools/dcm2niix" ]; then
  cp "${KIT_DIR}/host_tools/dcm2niix" "${INSTALL_DIR}/host_tools/dcm2niix"
  chmod 755 "${INSTALL_DIR}/host_tools/dcm2niix"
fi

if [ -f "${KIT_DIR}/site-config.json" ] && [ ! -f "${INSTALL_DIR}/site-config.json" ]; then
  cp "${KIT_DIR}/site-config.json" "${INSTALL_DIR}/site-config.json"
fi

chmod -R a+rX "${INSTALL_DIR}"
chmod 700 "${INSTALL_DIR}/logs"

for archive in "${KIT_DIR}/archives/"*.tar.gz; do
  [ -f "${archive}" ] || continue
  echo "Installing webapps archive: $(basename "${archive}")"
  pubkey_args=()
  if [ -n "${TRUSTED_PUBKEY}" ]; then
    pubkey_args=(--pubkey "${TRUSTED_PUBKEY}")
  fi
  bash "${INSTALL_DIR}/run_ge_dataapp" \\
    --bundles-dir "${INSTALL_DIR}/bundles" \\
    --install-archive "${archive}" \\
    --catalog "${KIT_DIR}/catalog/scanner-catalog.json" \\
    --catalog-sig "${KIT_DIR}/catalog/scanner-catalog.json.sig" \\
    "${pubkey_args[@]}" \\
    --register
done

chmod -R a+rX "${INSTALL_DIR}/bundles"
echo "Site kit installed to ${INSTALL_DIR}."
"""


def pack_site_kit(archives, catalog_path, sig_path, pubkey_path, out_path, dcm2niix_path=None, site_config=None):
    stage = tempfile.mkdtemp(prefix="ge_site_kit_")
    try:
        kit_name = os.path.basename(out_path)
        if kit_name.endswith(".tar.gz"):
            kit_name = kit_name[:-7]
        kit_root = os.path.join(stage, kit_name)
        os.makedirs(os.path.join(kit_root, "adapter"), exist_ok=True)
        os.makedirs(os.path.join(kit_root, "archives"), exist_ok=True)
        os.makedirs(os.path.join(kit_root, "catalog"), exist_ok=True)

        shutil.copytree(
            os.path.join(REPO_ROOT, "ge_dataapps"),
            os.path.join(kit_root, "adapter", "ge_dataapps"),
            ignore=shutil.ignore_patterns("__pycache__", "*.pyc"),
        )
        shutil.copy2(os.path.join(REPO_ROOT, "run_ge_dataapp"), os.path.join(kit_root, "adapter", "run_ge_dataapp"))

        shutil.copy2(catalog_path, os.path.join(kit_root, "catalog", "scanner-catalog.json"))
        shutil.copy2(sig_path, os.path.join(kit_root, "catalog", "scanner-catalog.json.sig"))
        if pubkey_path and os.path.isfile(pubkey_path):
            shutil.copy2(pubkey_path, os.path.join(kit_root, "catalog", "scanner-catalog.pub.pem"))

        for arc in archives:
            shutil.copy2(arc, os.path.join(kit_root, "archives", os.path.basename(arc)))

        if dcm2niix_path and os.path.isfile(dcm2niix_path):
            os.makedirs(os.path.join(kit_root, "host_tools"), exist_ok=True)
            shutil.copy2(dcm2niix_path, os.path.join(kit_root, "host_tools", "dcm2niix"))

        if site_config and os.path.isfile(site_config):
            shutil.copy2(site_config, os.path.join(kit_root, "site-config.json"))

        inst_sh = os.path.join(kit_root, "install-site-kit.sh")
        with open(inst_sh, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(_install_site_kit_script())
        os.chmod(inst_sh, 0o755)

        os.makedirs(os.path.dirname(os.path.abspath(out_path)), exist_ok=True)
        with tarfile.open(out_path, "w:gz") as tf:
            tf.add(kit_root, arcname=kit_name)
        sha = _sha256_file(out_path)
        with open(out_path + ".sha256", "w", encoding="ascii", newline="\n") as fh:
            fh.write("{0}  {1}\n".format(sha, os.path.basename(out_path)))
        return out_path, sha
    finally:
        shutil.rmtree(stage, ignore_errors=True)


def main():
    parser = argparse.ArgumentParser(description="Pack a single-file air-gapped GE SIGNAWorks site kit.")
    parser.add_argument("--archive", action="append", required=True, help="Untouched webapps linux-x64 .tar.gz archive (repeatable).")
    parser.add_argument("--catalog", required=True, help="Path to scanner-catalog.json.")
    parser.add_argument("--catalog-sig", required=True, help="Path to scanner-catalog.json.sig.")
    parser.add_argument("--pubkey", default=None, help="Optional reference Ed25519 public key PEM (installer defaults to pinned neurodesk-scanner-2026 key).")
    parser.add_argument("--dcm2niix", default=None, help="Optional pinned Linux dcm2niix binary.")
    parser.add_argument("--site-config", default=None, help="Optional site-config.json.")
    parser.add_argument("--out", required=True, help="Output .tar.gz path.")
    args = parser.parse_args()
    out, sha = pack_site_kit(
        archives=args.archive,
        catalog_path=args.catalog,
        sig_path=args.catalog_sig,
        pubkey_path=args.pubkey,
        out_path=args.out,
        dcm2niix_path=args.dcm2niix,
        site_config=args.site_config,
    )
    print("Packed site kit: {0} (sha256={1})".format(out, sha))


if __name__ == "__main__":
    main()
