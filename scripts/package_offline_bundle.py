#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Build and verify self-contained offline linux-x64 release bundles for GE SIGNAWorks.

Produces:
  <out-dir>/neurodesk-gedataapps-<app>-<tag>-linux-x64.tar.gz
  <out-dir>/neurodesk-gedataapps-<app>-<tag>-linux-x64.tar.gz.sha256
  <out-dir>/BUNDLE-METADATA-<app>.json

Each tarball is 100% self-contained for GE SIGNAWorks workstations and includes:
  - install.sh (offline merge installer + GE Nuevo Browser registration + offline self-check)
  - uninstall.sh (removes one app or the full suite + unregisters from GE Nuevo Browser)
  - ge_dataapps/ (zero-pip Python 3.6+ runtime framework)
  - apps/<app>/ (declarative manifest + sidecars)
  - bundles/<app>/ (SHA-256-verified Linux x64 binaries, ONNX/WASM weights, and dcm2niix)
  - run_ge_dataapp (and run_qsmxt_dataapp for qsmxt)
  - BUNDLE-MANIFEST.json
"""

import argparse
import datetime
import hashlib
import json
import os
import shutil
import stat
import subprocess
import sys
import tarfile
import tempfile

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)

from ge_dataapps import manifest as mmod


def _sha256_file(path):
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        while True:
            chunk = fh.read(1024 * 1024)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest().lower()


def _git_commit_sha():
    try:
        out = subprocess.check_output(
            ["git", "-C", REPO_ROOT, "rev-parse", "HEAD"],
            stderr=subprocess.DEVNULL,
            universal_newlines=True,
        )
        return out.strip()
    except Exception:
        return os.environ.get("GITHUB_SHA", "unknown")


def _write_lf(path, content, executable=False):
    with open(path, "wb") as fh:
        fh.write(content.replace("\r\n", "\n").encode("utf-8"))
    if executable:
        os.chmod(path, 0o755)


def _copy_lf_file(src, dst, executable=False):
    with open(src, "rb") as fh:
        data = fh.read().replace(b"\r\n", b"\n")
    with open(dst, "wb") as fh:
        fh.write(data)
    if executable:
        os.chmod(dst, 0o755)


def _render_offline_installer(app_id, ge_name, ge_desc):
    wrapper_name = "run_" + app_id.replace("-", "_")
    return """#!/bin/bash
# Self-contained offline installer for Neurodesk GE SIGNAWorks Data App: {app_id}
# Zero internet access required. Safely merges with any already-installed Neurodesk apps.
#
# Usage (as root on the GE SIGNAWorks workstation/VM):
#   sudo ./install.sh [--install-dir /opt/gehc/mr_neurodesk_dataapps] [--skip-ge-register]
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
APP_ID="{app_id}"
GE_APP_NAME="{ge_name}"
GE_APP_DESC="{ge_desc}"
WRAPPER_NAME="{wrapper_name}"
INSTALL_DIR="/opt/gehc/mr_neurodesk_dataapps"
SKIP_GE_REGISTER=0

while [ $# -gt 0 ]; do
  case "$1" in
    --install-dir)
      INSTALL_DIR="$2"
      shift 2
      ;;
    --skip-ge-register)
      SKIP_GE_REGISTER=1
      shift
      ;;
    *)
      echo "Unknown option: $1" >&2
      exit 1
      ;;
  esac
done

LAUNCHER="${{INSTALL_DIR}}/run_ge_dataapp"
echo "Installing offline Neurodesk GE Data App '${{APP_ID}}' (${{GE_APP_NAME}}) into ${{INSTALL_DIR}}..."

mkdir -p "${{INSTALL_DIR}}/apps" "${{INSTALL_DIR}}/bundles" "${{INSTALL_DIR}}/bin" "${{INSTALL_DIR}}/logs"

# Update shared runtime framework & launcher (non-destructive to other installed apps)
rm -rf "${{INSTALL_DIR}}/ge_dataapps"
cp -a "${{SCRIPT_DIR}}/ge_dataapps" "${{INSTALL_DIR}}/"
cp -a "${{SCRIPT_DIR}}/run_ge_dataapp" "${{LAUNCHER}}"
chmod 755 "${{LAUNCHER}}"

if [ -f "${{SCRIPT_DIR}}/uninstall.sh" ]; then
  cp -a "${{SCRIPT_DIR}}/uninstall.sh" "${{INSTALL_DIR}}/uninstall.sh"
  chmod 755 "${{INSTALL_DIR}}/uninstall.sh"
fi

if [ -f "${{SCRIPT_DIR}}/run_qsmxt_dataapp" ]; then
  cp -a "${{SCRIPT_DIR}}/run_qsmxt_dataapp" "${{INSTALL_DIR}}/run_qsmxt_dataapp"
  chmod 755 "${{INSTALL_DIR}}/run_qsmxt_dataapp"
fi

# Install/replace this app's manifest and pre-verified offline bundle
rm -rf "${{INSTALL_DIR}}/apps/${{APP_ID}}" "${{INSTALL_DIR}}/bundles/${{APP_ID}}"
if [ -d "${{SCRIPT_DIR}}/apps/${{APP_ID}}" ]; then
  cp -a "${{SCRIPT_DIR}}/apps/${{APP_ID}}" "${{INSTALL_DIR}}/apps/"
fi
if [ -d "${{SCRIPT_DIR}}/bundles/${{APP_ID}}" ]; then
  cp -a "${{SCRIPT_DIR}}/bundles/${{APP_ID}}" "${{INSTALL_DIR}}/bundles/"
fi

# Generate clean argument-free wrapper executable for GE Nuevo addApp2System --verify
WRAPPER_PATH="${{INSTALL_DIR}}/bin/${{WRAPPER_NAME}}"
cat > "${{WRAPPER_PATH}}" << EOF
#!/bin/bash
exec "${{INSTALL_DIR}}/run_ge_dataapp" --app ${{APP_ID}} "\\$@"
EOF
chmod 755 "${{WRAPPER_PATH}}"

# Mark directory as a Neurodesk GE Data Apps installation (verified by uninstall.sh)
touch "${{INSTALL_DIR}}/.neurodesk_install"
chmod 644 "${{INSTALL_DIR}}/.neurodesk_install"

# Keep installation root, code, and uninstall.sh root-owned (read/exec by sdc) so sdc cannot
# modify scripts invoked via sudo; grant sdc write access only to bundles/ and logs/.
# Explicitly set go+rX on shared code/manifests/wrappers so restrictive root umasks (027/077)
# do not block sdc, without altering 0600 permissions on existing files inside logs/.
chmod 755 "${{INSTALL_DIR}}"
chmod -R u+rwX,go+rX,go-w "${{INSTALL_DIR}}/ge_dataapps" "${{INSTALL_DIR}}/apps" "${{INSTALL_DIR}}/bin"
if [ "$(id -u)" -eq 0 ] && id -u sdc >/dev/null 2>&1; then
  GRP="informix"
  getent group informix >/dev/null 2>&1 || GRP="$(id -gn sdc)"
  chown -R root:root "${{INSTALL_DIR}}"
  chown -R "sdc:${{GRP}}" "${{INSTALL_DIR}}/bundles" "${{INSTALL_DIR}}/logs"
  chmod 750 "${{INSTALL_DIR}}/logs"
  if [ "${{APP_ID}}" = "qsmxt" ] && [ -f "${{INSTALL_DIR}}/run_qsmxt_dataapp" ]; then
    mkdir -p /opt/gehc/mr_qsmxt_dataapp
    cp -a "${{INSTALL_DIR}}/run_qsmxt_dataapp" /opt/gehc/mr_qsmxt_dataapp/run_qsmxt_dataapp
    chmod 755 /opt/gehc/mr_qsmxt_dataapp /opt/gehc/mr_qsmxt_dataapp/run_qsmxt_dataapp
    chown -R root:root /opt/gehc/mr_qsmxt_dataapp
  fi
fi

# Register in GE Nuevo Browser if available
ADD_APP="/export/home/sdc/nuevo/scripts/install/addApp2System"
if [ "${{SKIP_GE_REGISTER}}" -eq 0 ] && [ -x "${{ADD_APP}}" ]; then
  register_ge_app() {{
    local name="$1"
    local exe="$2"
    local desc="$3"
    sudo -u sdc env \\
      HOME=/export/home/sdc \\
      NUEVO_HOME=/export/home/sdc/nuevo \\
      "${{ADD_APP}}" \\
        --description="${{desc}}" \\
        --instances=ONE_INST_ONLY \\
        --mode=FLOAT \\
        --selection=SELECTED \\
        --verify \\
        "${{name}}" \\
        "${{exe}}"
    if [ -x /export/home/sdc/scripts/add_application ]; then
      sudo -u sdc env \\
        HOME=/export/home/sdc \\
        SDC_APP_FILE=/export/home/sdc/Prefs/SdCApplications \\
        /export/home/sdc/scripts/add_application \\
          "${{name}}" \\
          "${{exe}}" \\
          1 1 "${{desc}}" || true
    fi
  }}

  echo "Registering 'Neurodesk Apps' and '${{GE_APP_NAME}}' in GE Nuevo Browser..."
  register_ge_app "Neurodesk Apps" "${{LAUNCHER}}" "Neurodesk MRI Processing Suite"
  register_ge_app "${{GE_APP_NAME}}" "${{WRAPPER_PATH}}" "${{GE_APP_DESC}}"
else
  echo "Skipping GE Nuevo Browser registration (addApp2System not present or --skip-ge-register set)."
fi

echo "Running offline self-check for '${{APP_ID}}'..."
if [ "$(id -u)" -eq 0 ] && id -u sdc >/dev/null 2>&1; then
  sudo -u sdc "${{LAUNCHER}}" --self-check "${{APP_ID}}"
else
  "${{LAUNCHER}}" --self-check "${{APP_ID}}"
fi

echo "Done! Offline app '${{APP_ID}}' installed at ${{INSTALL_DIR}}."
echo "Processing logs: ${{INSTALL_DIR}}/logs"
if [ "${{INSTALL_DIR}}" = "/opt/gehc/mr_neurodesk_dataapps" ]; then
  echo "To uninstall:    sudo ${{INSTALL_DIR}}/uninstall.sh [--app ${{APP_ID}}] [--keep-logs]"
else
  echo "To uninstall:    sudo ${{INSTALL_DIR}}/uninstall.sh --install-dir \"${{INSTALL_DIR}}\" [--app ${{APP_ID}}] [--keep-logs]"
fi
""".format(
        app_id=app_id,
        ge_name=ge_name.replace('"', '\\"'),
        ge_desc=ge_desc.replace('"', '\\"'),
        wrapper_name=wrapper_name,
    )


def _copy_ge_dataapps(dst_dir):
    def _ignore(_src, names):
        return [n for n in names if n == "__pycache__" or n.endswith(".pyc") or n.endswith(".pyo")]

    shutil.copytree(os.path.join(REPO_ROOT, "ge_dataapps"), dst_dir, ignore=_ignore)
    # Normalize CRLF -> LF on all Python files so archives built on Windows or Linux are clean UNIX LF
    for root, _, files in os.walk(dst_dir):
        for fn in files:
            if fn.endswith(".py"):
                p = os.path.join(root, fn)
                _copy_lf_file(p, p, executable=False)


def _verify_offline_tarball(tar_path, sha_path, app_id, expected_tag):
    """Extract the generated tarball into a clean temp dir and verify 100% offline self-containment."""
    print("[verify] Checking SHA-256 sidecar for {0}...".format(os.path.basename(tar_path)), flush=True)
    with open(sha_path, "r", encoding="utf-8") as fh:
        line = fh.read().strip()
    parts = line.split()
    if len(parts) < 2:
        raise RuntimeError("Malformed sha256 sidecar: " + line)
    expected_sha, recorded_name = parts[0].lower(), parts[-1]
    if recorded_name != os.path.basename(tar_path):
        raise RuntimeError("SHA-256 sidecar filename mismatch: {0} != {1}".format(recorded_name, os.path.basename(tar_path)))
    actual_sha = _sha256_file(tar_path)
    if actual_sha != expected_sha:
        raise RuntimeError("SHA-256 mismatch on {0}: {1} != {2}".format(tar_path, actual_sha, expected_sha))

    verify_tmp = tempfile.mkdtemp(prefix="verify_gedataapps_" + app_id + "_")
    try:
        with tarfile.open(tar_path, "r:gz") as tf:
            tf.extractall(verify_tmp)

        top_name = "neurodesk-gedataapps-{0}-{1}-linux-x64".format(app_id, expected_tag)
        root_dir = os.path.join(verify_tmp, top_name)
        if not os.path.isdir(root_dir):
            raise RuntimeError("Expected top-level directory {0} inside tarball".format(top_name))

        req_files = ["install.sh", "uninstall.sh", "run_ge_dataapp", "BUNDLE-MANIFEST.json"]
        if app_id != "probe":
            req_files.append(os.path.join("apps", app_id, "app.toml"))
        for req in req_files:
            p = os.path.join(root_dir, req)
            if not os.path.isfile(p):
                raise RuntimeError("Missing required file in bundle: " + req)

        # Verify all declared assets are physically present INSIDE the bundle (zero system fallbacks)
        ext_apps = os.path.join(root_dir, "apps")
        ext_bundles = os.path.join(root_dir, "bundles")
        m = mmod.load_manifest(app_id, apps_dir=ext_apps)
        for asset in m.get("assets", []):
            aid = asset["id"]
            p = mmod.find_asset_path(m, aid, bundles_dir=ext_bundles, include_system_fallbacks=False)
            if not p or not os.path.isfile(p):
                raise RuntimeError("Offline bundle for '{0}' is missing asset '{1}' ({2})".format(app_id, aid, asset["relative_path"]))
            exp_fsha = (asset.get("file_sha256") or "").lower()
            if exp_fsha:
                got_fsha = _sha256_file(p)
                if got_fsha != exp_fsha:
                    raise RuntimeError("Asset '{0}' file_sha256 mismatch: {1} != {2}".format(aid, got_fsha, exp_fsha))

        # Syntax check extracted Python code
        py_files = []
        for r, _, fs in os.walk(os.path.join(root_dir, "ge_dataapps")):
            for fn in fs:
                if fn.endswith(".py"):
                    py_files.append(os.path.join(r, fn))
        subprocess.check_call([sys.executable, "-m", "py_compile"] + py_files)

        # Run offline self-check with restricted PATH and dummy proxy (proves zero network / zero host-tool dependency)
        env = {
            "PATH": "/usr/bin:/bin",
            "HOME": verify_tmp,
            "GE_DATAAPPS_APPS_DIR": ext_apps,
            "GE_DATAAPPS_BUNDLES_DIR": ext_bundles,
            "ORT_DISABLE_TELEMETRY": "1",
            "HTTP_PROXY": "http://127.0.0.1:1",
            "HTTPS_PROXY": "http://127.0.0.1:1",
        }
        launcher = os.path.join(root_dir, "run_ge_dataapp")
        print("[verify] Running isolated offline --self-check {0}...".format(app_id), flush=True)
        proc = subprocess.Popen(
            [launcher, "--self-check", app_id],
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            env=env,
            universal_newlines=True,
        )
        out, _ = proc.communicate(timeout=180)
        print(out.strip(), flush=True)
        if proc.returncode != 0:
            raise RuntimeError("Offline self-check failed for '{0}' (rc={1})".format(app_id, proc.returncode))

        # Smoke test offline install.sh into a temporary target dir (without GE registration or env overrides)
        install_target = os.path.join(verify_tmp, "installed_target")
        install_env = {
            "PATH": "/usr/bin:/bin",
            "HOME": verify_tmp,
            "ORT_DISABLE_TELEMETRY": "1",
            "HTTP_PROXY": "http://127.0.0.1:1",
            "HTTPS_PROXY": "http://127.0.0.1:1",
        }
        print("[verify] Smoke-testing offline install.sh -> {0}...".format(install_target), flush=True)
        proc2 = subprocess.Popen(
            ["/bin/bash", os.path.join(root_dir, "install.sh"), "--install-dir", install_target, "--skip-ge-register"],
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            env=install_env,
            universal_newlines=True,
        )
        out2, _ = proc2.communicate(timeout=180)
        print(out2.strip(), flush=True)
        if proc2.returncode != 0:
            raise RuntimeError("Offline install.sh smoke test failed for '{0}' (rc={1})".format(app_id, proc2.returncode))
        if not os.path.isdir(os.path.join(install_target, "logs")):
            raise RuntimeError("install.sh did not create logs directory in " + install_target)
        installed_uninstall = os.path.join(install_target, "uninstall.sh")
        if not os.path.isfile(installed_uninstall):
            raise RuntimeError("install.sh did not install uninstall.sh into " + install_target)

        print("[verify] Smoke-testing offline uninstall.sh -> {0}...".format(install_target), flush=True)
        proc3 = subprocess.Popen(
            ["/bin/bash", installed_uninstall, "--install-dir", install_target, "--skip-ge-unregister"],
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            env=install_env,
            universal_newlines=True,
        )
        out3, _ = proc3.communicate(timeout=60)
        print(out3.strip(), flush=True)
        if proc3.returncode != 0:
            raise RuntimeError("Offline uninstall.sh smoke test failed for '{0}' (rc={1})".format(app_id, proc3.returncode))
        if os.path.exists(install_target):
            raise RuntimeError("uninstall.sh did not remove install target directory: " + install_target)

        print("[verify] PASSED offline verification for '{0}'!".format(app_id), flush=True)
    finally:
        shutil.rmtree(verify_tmp, ignore_errors=True)


def package_app(app_id, tag, out_dir, verify=True, cache_dir=None):
    os.makedirs(out_dir, exist_ok=True)
    m = mmod.load_manifest(app_id)
    commit_sha = _git_commit_sha()

    top_name = "neurodesk-gedataapps-{0}-{1}-linux-x64".format(app_id, tag)
    stage_parent = tempfile.mkdtemp(prefix="stage_gedataapps_" + app_id + "_")
    stage_root = os.path.join(stage_parent, top_name)
    os.makedirs(stage_root, exist_ok=True)

    try:
        print("=== Packaging offline linux-x64 bundle: {0} ({1}) ===".format(app_id, tag), flush=True)

        # 1. Runtime framework + launchers
        _copy_ge_dataapps(os.path.join(stage_root, "ge_dataapps"))
        _copy_lf_file(os.path.join(REPO_ROOT, "run_ge_dataapp"), os.path.join(stage_root, "run_ge_dataapp"), executable=True)
        if app_id == "qsmxt":
            _copy_lf_file(
                os.path.join(REPO_ROOT, "run_qsmxt_dataapp"),
                os.path.join(stage_root, "run_qsmxt_dataapp"),
                executable=True,
            )

        # 2. App manifest + sidecars (skipped for built-in commands like probe)
        src_app_dir = os.path.join(REPO_ROOT, "apps", app_id)
        if os.path.isdir(src_app_dir):
            dst_app_dir = os.path.join(stage_root, "apps", app_id)
            shutil.copytree(src_app_dir, dst_app_dir)
            for fn in os.listdir(dst_app_dir):
                if fn.endswith(".toml") or fn.endswith(".json") or fn.endswith(".LICENSE"):
                    p = os.path.join(dst_app_dir, fn)
                    if os.path.isfile(p):
                        _copy_lf_file(p, p, executable=False)

        # 3. Stage all declared assets self-contained into bundles/<app_id>/
        bundles_root = os.path.join(stage_root, "bundles")
        os.makedirs(bundles_root, exist_ok=True)
        if m.get("assets"):
            if cache_dir and os.path.isdir(os.path.join(cache_dir, app_id)):
                shutil.copytree(os.path.join(cache_dir, app_id), os.path.join(bundles_root, app_id), symlinks=True)
            mmod.install_bundle(
                app_id,
                bundles_dir=bundles_root,
                apps_dir=os.path.join(stage_root, "apps"),
                force=False,
                self_contained=True,
            )

        # 4. Write offline install.sh & uninstall.sh
        install_sh = _render_offline_installer(app_id, m["ge"]["app_name"], m["ge"]["description"])
        _write_lf(os.path.join(stage_root, "install.sh"), install_sh, executable=True)
        _copy_lf_file(
            os.path.join(REPO_ROOT, "scripts", "uninstall_on_ge_vm.sh"),
            os.path.join(stage_root, "uninstall.sh"),
            executable=True,
        )

        # 5. Record verified asset SHAs & build metadata
        staged_assets = []
        ext_m = mmod.load_manifest(app_id, apps_dir=os.path.join(stage_root, "apps"))
        for asset in ext_m.get("assets", []):
            p = mmod.find_asset_path(ext_m, asset["id"], bundles_dir=bundles_root, include_system_fallbacks=False)
            if not p or not os.path.isfile(p):
                raise RuntimeError("Asset '{0}' missing after staging for app '{1}'".format(asset["id"], app_id))
            staged_assets.append({
                "id": asset["id"],
                "relative_path": asset["relative_path"],
                "size_bytes": os.path.getsize(p),
                "sha256": _sha256_file(p),
                "source_url": asset.get("source_url", ""),
            })

        bundle_manifest = {
            "app_id": app_id,
            "app_version": m["version"],
            "ge_app_name": m["ge"]["app_name"],
            "description": m["ge"]["description"],
            "release_tag": tag,
            "commit_sha": commit_sha,
            "platform": "linux-x64",
            "built_at_utc": datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "assets": staged_assets,
        }
        _write_lf(os.path.join(stage_root, "BUNDLE-MANIFEST.json"), json.dumps(bundle_manifest, indent=2) + "\n")

        # 6. Create .tar.gz archive (preserving symlinks & POSIX executable bits)
        tar_name = top_name + ".tar.gz"
        tar_path = os.path.join(out_dir, tar_name)
        print("[pack] Writing {0}...".format(tar_path), flush=True)
        with tarfile.open(tar_path, "w:gz", compresslevel=6) as tf:
            tf.add(stage_root, arcname=top_name, recursive=True)

        tar_sha = _sha256_file(tar_path)
        sha_path = tar_path + ".sha256"
        _write_lf(sha_path, "{0}  {1}\n".format(tar_sha, tar_name))

        size_mib = os.path.getsize(tar_path) / (1024.0 * 1024.0)
        print("[pack] Created {0} ({1:.2f} MiB, sha256={2}...)".format(tar_name, size_mib, tar_sha[:16]), flush=True)

        # 7. Write per-app release verification metadata file (for publish job gate)
        meta_out = dict(bundle_manifest)
        meta_out["archive_name"] = tar_name
        meta_out["archive_sha256"] = tar_sha
        meta_out["archive_size_bytes"] = os.path.getsize(tar_path)
        meta_path = os.path.join(out_dir, "BUNDLE-METADATA-{0}.json".format(app_id))
        _write_lf(meta_path, json.dumps(meta_out, indent=2) + "\n")

        # 8. Strict offline post-package verification
        if verify:
            _verify_offline_tarball(tar_path, sha_path, app_id, tag)

        return {"tar_path": tar_path, "sha_path": sha_path, "meta_path": meta_path}
    finally:
        shutil.rmtree(stage_parent, ignore_errors=True)


def _render_adapter_installer():
    return """#!/bin/bash
# Self-contained offline installer for the app-agnostic Neurodesk GE SIGNAWorks Adapter.
# Installs the host adapter, built-in Neurodesk Probe, and host dcm2niix once.
# Afterwards, drop in untouched neurodesk/webapps linux-x64 CLI archives via:
#   /opt/gehc/mr_neurodesk_dataapps/run_ge_dataapp --install-archive <app.tar.gz> --catalog <scanner-catalog.json> --register
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
INSTALL_DIR="/opt/gehc/mr_neurodesk_dataapps"
SKIP_GE_REGISTER=0

while [ $# -gt 0 ]; do
  case "$1" in
    --install-dir)
      INSTALL_DIR="$2"
      shift 2
      ;;
    --skip-ge-register)
      SKIP_GE_REGISTER=1
      shift
      ;;
    *)
      echo "Unknown option: $1" >&2
      exit 1
      ;;
  esac
done

LAUNCHER="${INSTALL_DIR}/run_ge_dataapp"
echo "Installing Neurodesk GE SIGNAWorks Adapter into ${INSTALL_DIR}..."
mkdir -p "${INSTALL_DIR}/apps" "${INSTALL_DIR}/bundles" "${INSTALL_DIR}/bin" "${INSTALL_DIR}/logs" "${INSTALL_DIR}/host_tools" "${INSTALL_DIR}/scripts"

rm -rf "${INSTALL_DIR}/ge_dataapps"
cp -a "${SCRIPT_DIR}/ge_dataapps" "${INSTALL_DIR}/"
cp -a "${SCRIPT_DIR}/run_ge_dataapp" "${LAUNCHER}"
chmod 755 "${LAUNCHER}"

if [ -f "${SCRIPT_DIR}/uninstall.sh" ]; then
  cp -a "${SCRIPT_DIR}/uninstall.sh" "${INSTALL_DIR}/uninstall.sh"
  chmod 755 "${INSTALL_DIR}/uninstall.sh"
fi
if [ -f "${SCRIPT_DIR}/scripts/pack_site_kit.py" ]; then
  cp -a "${SCRIPT_DIR}/scripts/pack_site_kit.py" "${INSTALL_DIR}/scripts/pack_site_kit.py"
  chmod 755 "${INSTALL_DIR}/scripts/pack_site_kit.py"
fi
if [ -d "${SCRIPT_DIR}/host_tools" ]; then
  cp -a "${SCRIPT_DIR}/host_tools/." "${INSTALL_DIR}/host_tools/"
  chmod -R u+rwX,go+rX,go-w "${INSTALL_DIR}/host_tools"
fi

cat > "${INSTALL_DIR}/bin/run_probe" << EOF
#!/bin/bash
exec "${INSTALL_DIR}/run_ge_dataapp" --app probe "\\$@"
EOF
chmod 755 "${INSTALL_DIR}/bin/run_probe"

touch "${INSTALL_DIR}/.neurodesk_install"
chmod 644 "${INSTALL_DIR}/.neurodesk_install"
chmod 755 "${INSTALL_DIR}"
chmod -R u+rwX,go+rX,go-w "${INSTALL_DIR}/ge_dataapps" "${INSTALL_DIR}/apps" "${INSTALL_DIR}/bin" "${INSTALL_DIR}/scripts"
if [ "$(id -u)" -eq 0 ] && id -u sdc >/dev/null 2>&1; then
  GRP="informix"
  getent group informix >/dev/null 2>&1 || GRP="$(id -gn sdc)"
  chown -R root:root "${INSTALL_DIR}"
  chown -R "sdc:${GRP}" "${INSTALL_DIR}/bundles" "${INSTALL_DIR}/logs"
  chmod 750 "${INSTALL_DIR}/logs"
fi

ADD_APP="/export/home/sdc/nuevo/scripts/install/addApp2System"
if [ "${SKIP_GE_REGISTER}" -eq 0 ] && [ -x "${ADD_APP}" ]; then
  register_ge_app() {
    local name="$1"
    local exe="$2"
    local desc="$3"
    sudo -u sdc env \\
      HOME=/export/home/sdc \\
      NUEVO_HOME=/export/home/sdc/nuevo \\
      "${ADD_APP}" \\
        --description="${desc}" \\
        --instances=ONE_INST_ONLY \\
        --mode=FLOAT \\
        --selection=SELECTED \\
        --verify \\
        "${name}" \\
        "${exe}"
  }
  register_ge_app "Neurodesk Apps" "${LAUNCHER}" "Neurodesk MRI Processing Suite"
  register_ge_app "Neurodesk Probe" "${INSTALL_DIR}/bin/run_probe" "Inspect GE DICOM headers, geometry, and private tags"
fi

echo "Running offline self-check for built-in probe..."
if [ "$(id -u)" -eq 0 ] && id -u sdc >/dev/null 2>&1; then
  sudo -u sdc "${LAUNCHER}" --self-check probe
else
  "${LAUNCHER}" --self-check probe
fi
echo "Done! Neurodesk GE SIGNAWorks Adapter installed at ${INSTALL_DIR}."
"""


def package_adapter(tag, out_dir, verify=True, include_dcm2niix=True):
    """Build and verify the app-agnostic GE SIGNAWorks adapter tarball."""
    from ge_dataapps import host_tools

    os.makedirs(out_dir, exist_ok=True)
    commit_sha = _git_commit_sha()
    top_name = "neurodesk-gedataapps-adapter-{0}-linux-x64".format(tag)
    stage_parent = tempfile.mkdtemp(prefix="stage_gedataapps_adapter_")
    stage_root = os.path.join(stage_parent, top_name)
    os.makedirs(stage_root, exist_ok=True)
    try:
        print("=== Packaging app-agnostic GE SIGNAWorks adapter ({0}) ===".format(tag), flush=True)
        _copy_ge_dataapps(os.path.join(stage_root, "ge_dataapps"))
        _copy_lf_file(os.path.join(REPO_ROOT, "run_ge_dataapp"), os.path.join(stage_root, "run_ge_dataapp"), executable=True)
        os.makedirs(os.path.join(stage_root, "scripts"), exist_ok=True)
        _copy_lf_file(
            os.path.join(REPO_ROOT, "scripts", "pack_site_kit.py"),
            os.path.join(stage_root, "scripts", "pack_site_kit.py"),
            executable=True,
        )
        _write_lf(os.path.join(stage_root, "install.sh"), _render_adapter_installer(), executable=True)
        _copy_lf_file(
            os.path.join(REPO_ROOT, "scripts", "uninstall_on_ge_vm.sh"),
            os.path.join(stage_root, "uninstall.sh"),
            executable=True,
        )
        os.makedirs(os.path.join(stage_root, "bundles"), exist_ok=True)
        os.makedirs(os.path.join(stage_root, "apps"), exist_ok=True)

        host_tools_dir = os.path.join(stage_root, "host_tools")
        os.makedirs(host_tools_dir, exist_ok=True)
        dcm_info = None
        if include_dcm2niix:
            dcm_path = host_tools.install_dcm2niix(host_tools_dir=host_tools_dir)
            dcm_info = {
                "version": host_tools.DCM2NIIX_VERSION,
                "relative_path": "host_tools/dcm2niix",
                "sha256": _sha256_file(dcm_path),
                "size_bytes": os.path.getsize(dcm_path),
            }

        bundle_manifest = {
            "kind": "ge-signaworks-adapter",
            "release_tag": tag,
            "commit_sha": commit_sha,
            "platform": "linux-x64",
            "built_at_utc": datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "host_tools": {"dcm2niix": dcm_info} if dcm_info else {},
            "builtin_apps": ["probe"],
        }
        _write_lf(os.path.join(stage_root, "BUNDLE-MANIFEST.json"), json.dumps(bundle_manifest, indent=2) + "\n")

        tar_name = top_name + ".tar.gz"
        tar_path = os.path.join(out_dir, tar_name)
        with tarfile.open(tar_path, "w:gz", compresslevel=6) as tf:
            tf.add(stage_root, arcname=top_name, recursive=True)

        tar_sha = _sha256_file(tar_path)
        sha_path = tar_path + ".sha256"
        _write_lf(sha_path, "{0}  {1}\n".format(tar_sha, tar_name))

        meta_out = dict(bundle_manifest)
        meta_out["archive_name"] = tar_name
        meta_out["archive_sha256"] = tar_sha
        meta_out["archive_size_bytes"] = os.path.getsize(tar_path)
        meta_path = os.path.join(out_dir, "BUNDLE-METADATA-adapter.json")
        _write_lf(meta_path, json.dumps(meta_out, indent=2) + "\n")

        if verify:
            verify_tmp = tempfile.mkdtemp(prefix="verify_gedataapps_adapter_")
            try:
                with tarfile.open(tar_path, "r:gz") as tf:
                    tf.extractall(verify_tmp)
                root_dir = os.path.join(verify_tmp, top_name)
                install_target = os.path.join(verify_tmp, "installed_target")
                env = {
                    "PATH": "/usr/bin:/bin",
                    "HOME": verify_tmp,
                    "HTTP_PROXY": "http://127.0.0.1:1",
                    "HTTPS_PROXY": "http://127.0.0.1:1",
                }
                subprocess.check_call(
                    ["/bin/bash", os.path.join(root_dir, "install.sh"), "--install-dir", install_target, "--skip-ge-register"],
                    env=env,
                )
                subprocess.check_call(
                    ["/bin/bash", os.path.join(install_target, "uninstall.sh"), "--install-dir", install_target, "--skip-ge-unregister"],
                    env=env,
                )
                if os.path.exists(install_target):
                    raise RuntimeError("Adapter uninstall.sh did not remove " + install_target)
            finally:
                shutil.rmtree(verify_tmp, ignore_errors=True)
        return {"tar_path": tar_path, "sha_path": sha_path, "meta_path": meta_path}
    finally:
        shutil.rmtree(stage_parent, ignore_errors=True)


def main(argv=None):
    parser = argparse.ArgumentParser(description="Build offline linux-x64 GE Data App release bundle(s).")
    parser.add_argument("--app", default=None, help="App ID (e.g. qsmxt, probe) or 'all'.")
    parser.add_argument("--adapter", action="store_true", help="Build the app-agnostic GE SIGNAWorks adapter tarball.")
    parser.add_argument("--no-dcm2niix", action="store_true", help="Skip downloading host dcm2niix when building --adapter.")
    parser.add_argument("--tag", default="dev", help="Release tag (e.g. v0.2.0).")
    parser.add_argument("--out-dir", default=os.path.join(REPO_ROOT, "dist", "release"), help="Output directory.")
    parser.add_argument("--cache-dir", default=None, help="Optional local bundles cache directory.")
    parser.add_argument("--skip-verify", action="store_true", help="Skip post-package extraction & self-check verification.")
    args = parser.parse_args(argv)

    if not args.adapter and not args.app:
        parser.error("Specify --adapter or --app <id|all>")
    if args.adapter:
        package_adapter(tag=args.tag, out_dir=args.out_dir, verify=(not args.skip_verify), include_dcm2niix=(not args.no_dcm2niix))
    if args.app:
        targets = mmod.list_app_ids() if args.app == "all" else [a.strip() for a in args.app.split(",") if a.strip()]
        for aid in targets:
            package_app(aid, tag=args.tag, out_dir=args.out_dir, verify=(not args.skip_verify), cache_dir=args.cache_dir)
    return 0


if __name__ == "__main__":
    sys.exit(main())
