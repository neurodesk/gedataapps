#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Declarative app manifest loader, validator, and Linux x64 bundle manager."""

import hashlib
import os
import re
import shutil
import stat
import subprocess
import tarfile
import tempfile
import urllib.request
import zipfile

from . import host_tools, scanner_descriptor, toml_lite

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
APPS_DIR = os.environ.get("GE_DATAAPPS_APPS_DIR", os.path.join(REPO_ROOT, "apps"))
BUNDLES_DIR = os.environ.get(
    "GE_DATAAPPS_BUNDLES_DIR",
    os.path.join(REPO_ROOT, "bundles"),
)


_DRIVE_PREFIX_RE = re.compile(r"^[A-Za-z]:")


def _resolve_confined_member_path(member_name, dest_real, is_dir=False):
    """Validate an archive member path and return its confined destination path."""
    if not isinstance(member_name, str) or not member_name or "\x00" in member_name:
        raise ValueError("Archive contains invalid member name: {0!r}".format(member_name))
    norm = member_name.replace("\\", "/")
    if norm.startswith("/") or _DRIVE_PREFIX_RE.match(norm):
        raise ValueError("Archive contains absolute path: {0}".format(member_name))
    raw_parts = norm.strip("/").split("/") if is_dir else norm.split("/")
    if ".." in raw_parts:
        raise ValueError("Archive contains unsafe path traversal: {0}".format(member_name))
    parts = [p for p in raw_parts if p and p != "."]
    if not parts:
        if is_dir:
            return dest_real
        raise ValueError("Archive contains empty file path: {0!r}".format(member_name))
    target = os.path.realpath(os.path.join(dest_real, *parts))
    if is_dir:
        if target != dest_real and not target.startswith(dest_real + os.sep):
            raise ValueError("Archive directory escapes destination: {0}".format(member_name))
    else:
        if not target.startswith(dest_real + os.sep):
            raise ValueError("Archive file escapes destination: {0}".format(member_name))
    return target


def _safe_extract_tar_gz(archive_path, dest_dir):
    """Validate all tar.gz members before extracting (Python 3.6 compatible)."""
    dest_real = os.path.realpath(dest_dir)
    max_bytes = scanner_descriptor.MAX_UNCOMPRESSED_BYTES
    with tarfile.open(archive_path, "r:gz") as tf:
        members = tf.getmembers()
        planned = []
        total_bytes = 0
        for member in members:
            if member.issym() or member.islnk() or member.isdev() or member.isfifo():
                raise ValueError("Archive contains disallowed non-regular entry: {0}".format(member.name))
            if member.isdir():
                target = _resolve_confined_member_path(member.name, dest_real, is_dir=True)
                planned.append((member, target, True))
                continue
            if not member.isfile():
                raise ValueError("Archive contains unsupported member type: {0}".format(member.name))
            if member.size < 0:
                raise ValueError("Archive contains negative member size: {0}".format(member.name))
            total_bytes += int(member.size)
            if total_bytes > max_bytes:
                raise ValueError("Archive exceeds maximum allowed uncompressed size")
            target = _resolve_confined_member_path(member.name, dest_real, is_dir=False)
            planned.append((member, target, False))

        written_bytes = 0
        for member, target, is_dir in planned:
            if is_dir:
                os.makedirs(target, exist_ok=True)
                continue
            os.makedirs(os.path.dirname(target), exist_ok=True)
            src = tf.extractfile(member)
            if src is None:
                raise ValueError("Unable to read archive member: {0}".format(member.name))
            with src, open(target, "wb") as out_fh:
                while True:
                    chunk = src.read(1024 * 1024)
                    if not chunk:
                        break
                    written_bytes += len(chunk)
                    if written_bytes > max_bytes:
                        raise ValueError("Archive exceeds maximum allowed uncompressed size")
                    out_fh.write(chunk)
            os.chmod(target, (member.mode & 0o777) or 0o644)


def _safe_extract_zip(archive_path, dest_dir):
    """Validate all zip members before extracting (Python 3.6 compatible)."""
    dest_real = os.path.realpath(dest_dir)
    max_bytes = scanner_descriptor.MAX_UNCOMPRESSED_BYTES
    with zipfile.ZipFile(archive_path, "r") as zf:
        infos = zf.infolist()
        planned = []
        total_bytes = 0
        for info in infos:
            mode = info.external_attr >> 16
            file_type = stat.S_IFMT(mode)
            if file_type != 0 and file_type not in (stat.S_IFREG, stat.S_IFDIR):
                raise ValueError("Archive contains disallowed non-regular entry: {0}".format(info.filename))
            is_dir = info.filename.replace("\\", "/").endswith("/") or file_type == stat.S_IFDIR
            if is_dir:
                target = _resolve_confined_member_path(info.filename, dest_real, is_dir=True)
                planned.append((info, target, True, mode))
                continue
            if info.file_size < 0:
                raise ValueError("Archive contains negative member size: {0}".format(info.filename))
            total_bytes += int(info.file_size)
            if total_bytes > max_bytes:
                raise ValueError("Archive exceeds maximum allowed uncompressed size")
            target = _resolve_confined_member_path(info.filename, dest_real, is_dir=False)
            planned.append((info, target, False, mode))

        written_bytes = 0
        for info, target, is_dir, mode in planned:
            if is_dir:
                os.makedirs(target, exist_ok=True)
                continue
            os.makedirs(os.path.dirname(target), exist_ok=True)
            with zf.open(info, "r") as src, open(target, "wb") as out_fh:
                while True:
                    chunk = src.read(1024 * 1024)
                    if not chunk:
                        break
                    written_bytes += len(chunk)
                    if written_bytes > max_bytes:
                        raise ValueError("Archive exceeds maximum allowed uncompressed size")
                    out_fh.write(chunk)
            perm = mode & 0o777
            if perm:
                os.chmod(target, perm)


def list_app_ids(apps_dir=None, bundles_dir=None):
    base = apps_dir or APPS_DIR
    bdir = bundles_dir or BUNDLES_DIR
    ids = set(["probe"])
    if os.path.isdir(base):
        for name in os.listdir(base):
            p = os.path.join(base, name, "app.toml")
            if os.path.isfile(p):
                ids.add(name)
    for app_id in scanner_descriptor.find_installed_scanner_descriptors(bdir).keys():
        ids.add(app_id)
    return sorted(ids)


def load_manifest(app_id, apps_dir=None, bundles_dir=None, site_config_path=None):
    bdir = bundles_dir or BUNDLES_DIR
    installed = scanner_descriptor.find_installed_scanner_descriptors(bdir)
    if app_id in installed:
        desc, root = installed[app_id]
        site_cfg = scanner_descriptor.load_site_config(site_config_path)
        return scanner_descriptor.descriptor_to_manifest(desc, root, site_config=site_cfg)

    base = apps_dir or APPS_DIR
    path = os.path.join(base, app_id, "app.toml")
    if os.path.isfile(path):
        data = toml_lite.load_file(path)
        data["_manifest_path"] = path
        data["_app_dir"] = os.path.dirname(path)
        validate_manifest(data)
        return data

    if app_id == "probe":
        return scanner_descriptor.builtin_probe_manifest(REPO_ROOT)

    raise FileNotFoundError("App manifest or installed scanner.json not found for '{0}'".format(app_id))


def load_all_manifests(apps_dir=None, bundles_dir=None, site_config_path=None):
    return [
        load_manifest(aid, apps_dir=apps_dir, bundles_dir=bundles_dir, site_config_path=site_config_path)
        for aid in list_app_ids(apps_dir=apps_dir, bundles_dir=bundles_dir)
    ]


def validate_manifest(m):
    for req in ("id", "version", "ge", "inputs"):
        if req not in m:
            raise ValueError("Manifest missing required key: {0}".format(req))
    ge = m["ge"]
    for req in ("app_name", "description"):
        if not ge.get(req):
            raise ValueError("Manifest '{0}' [ge] missing '{1}'".format(m["id"], req))

    if "webapp" in m:
        w = m["webapp"]
        for req in ("cli_asset_id", "args", "output"):
            if req not in w:
                raise ValueError("Webapp manifest '{0}' missing webapp.{1}".format(m["id"], req))
        asset_ids = set(a.get("id") for a in m.get("assets", []))
        if w["cli_asset_id"] not in asset_ids:
            raise ValueError(
                "Manifest '{0}' cli_asset_id '{1}' not found in [[assets]]".format(
                    m["id"], w["cli_asset_id"]
                )
            )
        expected_outputs = 1 + len(w.get("extra_outputs", [])) + (1 if w.get("emit_qc_report") else 0)
        actual_outputs = len(m.get("outputs", []))
        if actual_outputs != expected_outputs:
            raise ValueError(
                "Manifest '{0}' declares {1} [[outputs]], expected {2}".format(
                    m["id"], actual_outputs, expected_outputs
                )
            )


def default_options(manifest):
    opts = {}
    for opt in manifest.get("options", []):
        opts[opt["name"]] = str(opt["default"])
    return opts


def resolve_options(manifest, overrides=None):
    opts = default_options(manifest)
    overrides = overrides or {}
    opt_defs = {o["name"]: o for o in manifest.get("options", [])}
    for k, v in overrides.items():
        if k not in opt_defs:
            raise ValueError("Unknown option '{0}' for app '{1}'".format(k, manifest["id"]))
        val = str(v)
        allowed = [str(x) for x in opt_defs[k].get("allowed_values", [])]
        if allowed and val not in allowed:
            raise ValueError(
                "Invalid value '{0}' for option '{1}' (allowed: {2})".format(
                    val, k, ", ".join(allowed)
                )
            )
        opts[k] = val
    return opts


def expand_template(text, resolved_options):
    def _repl(match):
        key = match.group(1)
        if key not in resolved_options:
            raise ValueError("Unresolved option placeholder: {{opt:{0}}}".format(key))
        return str(resolved_options[key])

    return re.sub(r"\{opt:([A-Za-z0-9_]+)\}", _repl, text)


def bundle_dir_for(app_id, bundles_dir=None):
    return os.path.join(bundles_dir or BUNDLES_DIR, app_id)


def find_optional_asset_path(manifest, asset_id, bundles_dir=None, include_system_fallbacks=True):
    """Like find_asset_path, but returns None instead of KeyError when asset_id is not declared."""
    try:
        return find_asset_path(
            manifest,
            asset_id,
            bundles_dir=bundles_dir,
            include_system_fallbacks=include_system_fallbacks,
        )
    except KeyError:
        return None


def find_asset_path(manifest, asset_id, bundles_dir=None, include_system_fallbacks=True):
    if asset_id == "scanner-cli" and manifest.get("webapp", {}).get("cli_path"):
        cli_path = manifest["webapp"]["cli_path"]
        return cli_path if os.path.isfile(cli_path) else None
    if asset_id == "dcm2niix":
        host_hit = host_tools.find_dcm2niix(bundles_dir=bundles_dir, include_system_fallbacks=False)
        if host_hit:
            return host_hit
    asset = next((a for a in manifest.get("assets", []) if a.get("id") == asset_id), None)
    if asset is None:
        if asset_id == "dcm2niix":
            return host_tools.find_dcm2niix(bundles_dir=bundles_dir, include_system_fallbacks=include_system_fallbacks)
        raise KeyError("Asset '{0}' not declared in manifest '{1}'".format(asset_id, manifest["id"]))

    rel = asset["relative_path"]
    bdir = bundle_dir_for(manifest["id"], bundles_dir=bundles_dir)
    candidates = [
        os.path.join(bdir, rel),
        os.path.join(manifest["_app_dir"], rel),
    ]
    # System fallbacks for shared binaries (dcm2niix, qsmxt)
    base_name = os.path.basename(rel)
    if include_system_fallbacks:
        if asset_id == "dcm2niix":
            candidates.extend([
                "/usr/local/bin/dcm2niix",
                "/export/home/sdc/.qsmxt/bin/dcm2niix",
                os.path.expanduser("~/.qsmxt/bin/dcm2niix"),
            ])
        elif asset_id == "qsmxt":
            candidates.extend([
                "/usr/local/bin/qsmxt",
                os.path.expanduser("~/.local/bin/qsmxt"),
            ])

    for cand in candidates:
        if cand and os.path.isfile(cand):
            return cand

    which_hit = (
        shutil.which(base_name)
        if include_system_fallbacks and asset_id in ("dcm2niix", "qsmxt")
        else None
    )
    if which_hit:
        return which_hit
    return None


def _sha256_file(path):
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        while True:
            chunk = fh.read(1024 * 1024)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest().lower()


def install_bundle(app_id, bundles_dir=None, apps_dir=None, force=False, self_contained=False, log_cb=None):
    """Download, verify SHA-256, and stage all assets for an app into bundles/<app_id>."""
    manifest = load_manifest(app_id, apps_dir=apps_dir)
    bdir = bundle_dir_for(app_id, bundles_dir=bundles_dir)
    os.makedirs(bdir, exist_ok=True)

    def _log(msg):
        if log_cb:
            log_cb(msg)
        else:
            print(msg, flush=True)

    for asset in manifest.get("assets", []):
        aid = asset["id"]
        rel = asset["relative_path"]
        url = asset.get("source_url")
        expected_archive_sha = (asset.get("archive_sha256") or "").lower()
        expected_file_sha = (asset.get("file_sha256") or "").lower()

        # Skip download if already staged locally (or system-wide when not building self-contained offline bundle)
        existing = find_asset_path(
            manifest,
            aid,
            bundles_dir=bundles_dir,
            include_system_fallbacks=(not self_contained),
        )
        if existing and not force:
            if self_contained and not os.path.abspath(existing).startswith(os.path.abspath(bdir) + os.sep):
                # Local sidecar in apps/<app_id>/ — copy into bundle too so bundle is standalone
                dst = os.path.join(bdir, rel)
                os.makedirs(os.path.dirname(dst), exist_ok=True)
                shutil.copy2(existing, dst)
                _log("  [{0}] copied sidecar '{1}' -> {2}".format(app_id, aid, dst))
            else:
                _log("  [{0}] asset '{1}' already present at {2}".format(app_id, aid, existing))
            continue

        # Local sidecar asset in apps/<app_id>/
        local_src = os.path.join(manifest["_app_dir"], rel)
        if not url and os.path.isfile(local_src):
            dst = os.path.join(bdir, rel)
            os.makedirs(os.path.dirname(dst), exist_ok=True)
            shutil.copy2(local_src, dst)
            continue

        if not url:
            continue

        _log("  [{0}] downloading '{1}' from {2}...".format(app_id, aid, url))
        tmp_dir = tempfile.mkdtemp(prefix="gedataapps_dl_")
        try:
            fname = os.path.basename(url.split("?")[0]) or (aid + ".bin")
            dl_path = os.path.join(tmp_dir, fname)
            req = urllib.request.Request(url, headers={"User-Agent": "neurodesk-gedataapps/2.0"})
            with urllib.request.urlopen(req, timeout=600) as resp, open(dl_path, "wb") as out_fh:
                shutil.copyfileobj(resp, out_fh)

            actual_sha = _sha256_file(dl_path)
            if expected_archive_sha and actual_sha != expected_archive_sha:
                raise RuntimeError(
                    "SHA-256 mismatch for {0}: expected {1}, got {2}".format(
                        fname, expected_archive_sha, actual_sha
                    )
                )
            if expected_archive_sha:
                _log("  [{0}] verified SHA-256 ({1}...)".format(app_id, actual_sha[:16]))

            target_dir = os.path.join(bdir, os.path.dirname(rel)) if os.path.dirname(rel) else bdir
            os.makedirs(target_dir, exist_ok=True)

            if fname.endswith(".tar.gz") or fname.endswith(".tgz"):
                ext_dir = os.path.join(tmp_dir, "extracted")
                os.makedirs(ext_dir, exist_ok=True)
                _safe_extract_tar_gz(dl_path, ext_dir)
                entries = [e for e in os.listdir(ext_dir) if not e.startswith(".")]
                src_root = (
                    os.path.join(ext_dir, entries[0])
                    if len(entries) == 1 and os.path.isdir(os.path.join(ext_dir, entries[0]))
                    else ext_dir
                )
                if os.path.dirname(rel):
                    if os.path.isdir(target_dir):
                        shutil.rmtree(target_dir)
                    shutil.copytree(src_root, target_dir, symlinks=False)
                else:
                    for item in os.listdir(src_root):
                        s = os.path.join(src_root, item)
                        d = os.path.join(bdir, item)
                        if os.path.islink(s):
                            raise ValueError("Refusing to stage symlink from archive: {0}".format(item))
                        if os.path.isdir(s):
                            if os.path.isdir(d):
                                shutil.rmtree(d)
                            shutil.copytree(s, d, symlinks=False)
                        else:
                            if os.path.lexists(d):
                                os.unlink(d)
                            shutil.copy2(s, d)
            elif fname.endswith(".zip"):
                ext_dir = os.path.join(tmp_dir, "extracted")
                os.makedirs(ext_dir, exist_ok=True)
                _safe_extract_zip(dl_path, ext_dir)
                bin_name = os.path.basename(rel)
                found = None
                for root, _, files in os.walk(ext_dir):
                    if bin_name in files:
                        cand = os.path.join(root, bin_name)
                        if not os.path.islink(cand):
                            found = cand
                            break
                if not found:
                    raise RuntimeError("Could not find {0} inside {1}".format(bin_name, fname))
                dst = os.path.join(bdir, rel)
                os.makedirs(os.path.dirname(dst), exist_ok=True)
                shutil.copy2(found, dst)
                os.chmod(dst, 0o755)
            else:
                dst = os.path.join(bdir, rel)
                os.makedirs(os.path.dirname(dst), exist_ok=True)
                shutil.copy2(dl_path, dst)
                if expected_file_sha and _sha256_file(dst) != expected_file_sha:
                    raise RuntimeError("File SHA-256 mismatch for {0}".format(dst))

            final_path = find_asset_path(manifest, aid, bundles_dir=bundles_dir)
            if final_path and not final_path.endswith(".onnx") and not final_path.endswith(".toml"):
                try:
                    os.chmod(final_path, 0o755)
                except OSError:
                    pass
            _log("  [{0}] staged '{1}' -> {2}".format(app_id, aid, final_path))
        finally:
            shutil.rmtree(tmp_dir, ignore_errors=True)

    return bdir


def run_self_check(app_id, bundles_dir=None, apps_dir=None):
    """Run the app's declared [self_check] command (and verify pinned file_sha256 assets)."""
    manifest = load_manifest(app_id, apps_dir=apps_dir, bundles_dir=bundles_dir)
    if manifest.get("_scanner_root"):
        scanner_descriptor.verify_upstream_manifest(manifest["_scanner_root"])
    for asset in manifest.get("assets", []):
        exp_fsha = (asset.get("file_sha256") or "").lower()
        if exp_fsha:
            p = find_asset_path(manifest, asset["id"], bundles_dir=bundles_dir)
            if not p or not os.path.isfile(p):
                return {
                    "app_id": app_id,
                    "ok": False,
                    "output": "Missing required asset '{0}' ({1})".format(asset["id"], asset["relative_path"]),
                }
            got = _sha256_file(p)
            if got != exp_fsha:
                return {
                    "app_id": app_id,
                    "ok": False,
                    "output": "SHA-256 mismatch for '{0}': expected {1}, got {2}".format(asset["id"], exp_fsha, got),
                }

    sc = manifest.get("self_check", {})
    cmd_rel = sc.get("command")
    if not cmd_rel:
        return {"app_id": app_id, "ok": True, "output": "Asset integrity verified (no external CLI self-check required)."}

    # Resolve command path via absolute scanner.json path, bundle dir, or system PATH
    bdir = bundle_dir_for(app_id, bundles_dir=bundles_dir)
    cmd_path = cmd_rel if os.path.isabs(cmd_rel) else os.path.join(bdir, cmd_rel)
    if not os.path.isfile(cmd_path):
        cmd_path = shutil.which(os.path.basename(cmd_rel))
    if not cmd_path or not os.path.isfile(cmd_path):
        return {
            "app_id": app_id,
            "ok": False,
            "output": "Bundle not installed (missing {0})".format(cmd_rel),
        }

    args = [cmd_path] + list(sc.get("args", []))
    env = os.environ.copy()
    env["ORT_DISABLE_TELEMETRY"] = "1"
    proc = subprocess.Popen(
        args,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        env=env,
        universal_newlines=True,
        encoding="utf-8",
        errors="replace",
    )
    out, _ = proc.communicate(timeout=120)
    return {"app_id": app_id, "ok": proc.returncode == 0, "returncode": proc.returncode, "output": out.strip()}
