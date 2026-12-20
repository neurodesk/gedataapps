#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""App-agnostic neurodesk/webapps scanner.json loader, Ed25519 catalog verifier, and drop-in installer.

Python 3.6+ compatible (GE SIGNAWorks MR31.0 / SLES 15 SP6 baseline).
"""

import base64
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile

SCANNER_DESCRIPTOR_SCHEMA_VERSION = 1
MAX_UNCOMPRESSED_BYTES = 4 * 1024 * 1024 * 1024  # 4 GiB safety cap

GE_ADAPTER_CAPABILITIES = frozenset([
    "input.3d-nifti",
    "input.4d-dwi",
    "input.bval",
    "input.bvec",
    "input.json-sidecar",
    "output.nifti-grid",
    "output.qc-report",
])

_SAFE_ID = re.compile(r"\A[a-z][a-z0-9-]*\Z")
_SAFE_FIELD = re.compile(r"\A[a-z][a-zA-Z0-9_-]*\Z")
_SAFE_REL_PATH = re.compile(r"\A(?![/\\])(?!.*(?:^|/)\.\.(?:/|$))[A-Za-z0-9._/-]+\Z")
_PLACEHOLDER_RE = re.compile(r"\{([^{}]+)\}")
_VALID_PLACEHOLDER = re.compile(
    r"^(?:input:[a-z][a-zA-Z0-9_-]*|output_dir|output_file|report|opt:[a-z][a-zA-Z0-9_-]*|threads)$"
)
_VALID_ENCODINGS = frozenset(["intensity-image", "label-map", "quantitative-map", "dwi-4d", "qc-report"])
_VALID_GRID_MODES = frozenset(["source-slices", "nifti-grid", "none"])
_VALID_GRID_CHECKS = frozenset(["exact-input", "none"])
_VALID_LAYOUTS = frozenset(["single-top-dir", "flat"])


def _sha256_file(path):
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        while True:
            chunk = fh.read(1024 * 1024)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest().lower()


def canonical_json_bytes(value):
    """Deterministic sorted-key JSON serialization matching neurodesk/webapps scanner-catalog.mjs."""
    return (json.dumps(value, indent=2, sort_keys=True, ensure_ascii=False) + "\n").encode("utf-8")


def descriptor_sha256(descriptor):
    return hashlib.sha256(canonical_json_bytes(descriptor)).hexdigest()


def _assert_safe_token(token, where, input_roles, option_names):
    if not isinstance(token, str) or not token:
        raise ValueError("{0}: argv token must be a non-empty string".format(where))
    stripped = token
    for match in _PLACEHOLDER_RE.finditer(token):
        key = match.group(1)
        if not _VALID_PLACEHOLDER.match(key):
            raise ValueError("{0}: disallowed placeholder {{{1}}}".format(where, key))
        if key.startswith("input:"):
            role = key[len("input:"):]
            if role not in input_roles:
                raise ValueError("{0}: unknown input placeholder {{{1}}}".format(where, key))
        elif key.startswith("opt:"):
            name = key[len("opt:"):]
            if name not in option_names:
                raise ValueError("{0}: unknown option placeholder {{{1}}}".format(where, key))
        stripped = stripped.replace(match.group(0), "", 1)
    if "{" in stripped or "}" in stripped:
        raise ValueError("{0}: unbalanced braces in token {1!r}".format(where, token))


def validate_scanner_descriptor(descriptor):
    """Validate a scanner.json v1 descriptor strictly (pure data, closed placeholder grammar)."""
    if not isinstance(descriptor, dict):
        raise ValueError("scanner.json: must be a JSON object")
    if descriptor.get("schemaVersion") != SCANNER_DESCRIPTOR_SCHEMA_VERSION:
        raise ValueError("scanner.json: unsupported schemaVersion {0}".format(descriptor.get("schemaVersion")))
    if not _SAFE_ID.match(descriptor.get("app", "")):
        raise ValueError("scanner.json: invalid app id {0!r}".format(descriptor.get("app")))
    if not re.match(r"^\d+\.\d+\.\d+$", descriptor.get("version", "")):
        raise ValueError("scanner.json: invalid version {0!r}".format(descriptor.get("version")))
    if descriptor.get("target") not in ("linux-x64", "windows-x64", "macos-arm64"):
        raise ValueError("scanner.json: unsupported target {0!r}".format(descriptor.get("target")))
    exe = descriptor.get("executable", "")
    if not _SAFE_REL_PATH.match(exe) or "\\" in exe:
        raise ValueError("scanner.json: unsafe executable path {0!r}".format(exe))
    if descriptor.get("archiveLayout") not in _VALID_LAYOUTS:
        raise ValueError("scanner.json: invalid archiveLayout {0!r}".format(descriptor.get("archiveLayout")))
    for key in ("displayName", "description"):
        if not isinstance(descriptor.get(key), str) or not descriptor[key].strip():
            raise ValueError("scanner.json: missing {0}".format(key))
    notices = descriptor.get("notices")
    if not isinstance(notices, list) or not all(
        isinstance(p, str) and _SAFE_REL_PATH.match(p) and "\\" not in p for p in notices
    ):
        raise ValueError("scanner.json: notices must be safe relative paths")

    sc = descriptor.get("selfCheck")
    if not isinstance(sc, dict) or not isinstance(sc.get("args"), list) or not sc["args"]:
        raise ValueError("scanner.json: selfCheck.args must be a non-empty list")
    if not isinstance(sc.get("minFreeRamMiB"), int) or sc["minFreeRamMiB"] <= 0:
        raise ValueError("scanner.json: selfCheck.minFreeRamMiB must be a positive int")

    inputs = descriptor.get("inputs")
    if not isinstance(inputs, list) or not inputs:
        raise ValueError("scanner.json: inputs must be non-empty")
    input_roles = set()
    for item in inputs:
        role = item.get("role", "") if isinstance(item, dict) else ""
        if not _SAFE_FIELD.match(role) or role in input_roles:
            raise ValueError("scanner.json: invalid or duplicate input role {0!r}".format(role))
        input_roles.add(role)

    options = descriptor.get("options", [])
    if not isinstance(options, list):
        raise ValueError("scanner.json: options must be a list")
    option_names = set()
    for opt in options:
        name = opt.get("name", "") if isinstance(opt, dict) else ""
        if not _SAFE_FIELD.match(name) or name in option_names:
            raise ValueError("scanner.json: invalid or duplicate option {0!r}".format(name))
        option_names.add(name)

    outputs = descriptor.get("outputs")
    if not isinstance(outputs, list) or not outputs:
        raise ValueError("scanner.json: outputs must be non-empty")
    output_roles = set()
    for out in outputs:
        role = out.get("role", "") if isinstance(out, dict) else ""
        if not _SAFE_FIELD.match(role) or role in output_roles:
            raise ValueError("scanner.json: invalid or duplicate output role {0!r}".format(role))
        output_roles.add(role)
        if out.get("encoding") not in _VALID_ENCODINGS:
            raise ValueError("scanner.json: invalid output encoding {0!r}".format(out.get("encoding")))
        if out.get("gridMode") not in _VALID_GRID_MODES:
            raise ValueError("scanner.json: invalid gridMode {0!r}".format(out.get("gridMode")))
        if out.get("gridCheck") not in _VALID_GRID_CHECKS:
            raise ValueError("scanner.json: invalid gridCheck {0!r}".format(out.get("gridCheck")))
        if out.get("encoding") == "quantitative-map" and not out.get("ucumUnit"):
            raise ValueError("scanner.json: quantitative output {0!r} requires ucumUnit".format(role))

    inv = descriptor.get("invocation")
    if not isinstance(inv, dict) or not isinstance(inv.get("args"), list) or not inv["args"]:
        raise ValueError("scanner.json: invocation.args must be non-empty")
    for token in inv["args"]:
        _assert_safe_token(token, "invocation.args", input_roles, option_names)
    for role, tokens in (inv.get("optionalArgs") or {}).items():
        if role not in input_roles:
            raise ValueError("invocation.optionalArgs: unknown role {0!r}".format(role))
        for token in tokens:
            _assert_safe_token(token, "invocation.optionalArgs.{0}".format(role), input_roles, option_names)
    for name, spec in (inv.get("optionArgs") or {}).items():
        if name not in option_names:
            raise ValueError("invocation.optionArgs: unknown option {0!r}".format(name))
        if isinstance(spec, list):
            for token in spec:
                _assert_safe_token(token, "invocation.optionArgs.{0}".format(name), input_roles, option_names)
        elif isinstance(spec, dict):
            for branch in ("true", "false"):
                for token in (spec.get(branch) or []):
                    _assert_safe_token(token, "invocation.optionArgs.{0}.{1}".format(name, branch), input_roles, option_names)
        else:
            raise ValueError("invocation.optionArgs.{0}: invalid template".format(name))
    return descriptor


_ED25519_SPKI_PREFIX = bytes.fromhex("302a300506032b6570032100")

PINNED_SCANNER_CATALOG_KEY_ID = "neurodesk-scanner-2026"
PINNED_SCANNER_CATALOG_PUBKEY_PEM = (
    "-----BEGIN PUBLIC KEY-----\n"
    "MCowBQYDK2VwAyEAyuJ7xAci6SFAdc9UrhAvrFPdopCxZ1F6VkkT9RD17dQ=\n"
    "-----END PUBLIC KEY-----\n"
)


def _ed25519_raw_pubkey_from_pem(pem_text):
    lines = [ln.strip() for ln in pem_text.strip().splitlines() if ln.strip() and not ln.startswith("-----")]
    der = base64.b64decode("".join(lines))
    if len(der) == 44 and der[:12] == _ED25519_SPKI_PREFIX:
        return der[12:]
    if len(der) == 32:
        return der
    raise ValueError("Invalid Ed25519 SPKI PEM public key (expected 44-byte RFC 8410 SPKI DER)")


def verify_catalog_signature(catalog_data, sig_envelope, pubkey_pem):
    """Verify Ed25519 signature over canonical scanner-catalog.json bytes."""
    if not isinstance(sig_envelope, dict) or sig_envelope.get("algorithm") != "ed25519":
        raise ValueError("Invalid scanner-catalog signature envelope (expected algorithm='ed25519')")
    if catalog_data.get("keyId") and sig_envelope.get("keyId"):
        if sig_envelope["keyId"] != catalog_data["keyId"]:
            raise ValueError(
                "Signature keyId '{0}' does not match catalog keyId '{1}'".format(
                    sig_envelope["keyId"], catalog_data["keyId"]
                )
            )
    sig_bytes = base64.b64decode(sig_envelope["signature"])
    if len(sig_bytes) != 64:
        raise ValueError("Ed25519 signature must be 64 bytes")
    payload = canonical_json_bytes(catalog_data)
    raw_pub = _ed25519_raw_pubkey_from_pem(pubkey_pem)

    # Prefer PyNaCl (preinstalled 1.5.0 on GE MR31.0 / SLES 15 SP6)
    try:
        from nacl.signing import VerifyKey
        VerifyKey(raw_pub).verify(payload, sig_bytes)
        return True
    except ImportError:
        pass

    # Fallback to cryptography (preinstalled 3.3.2 on GE MR31.0)
    try:
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
        Ed25519PublicKey.from_public_bytes(raw_pub).verify(sig_bytes, payload)
        return True
    except ImportError:
        pass

    raise RuntimeError("Ed25519 verification requires PyNaCl ('nacl') or 'cryptography'")


def _is_confined_manifest_path(rel):
    """Return True if *rel* is a safe POSIX relative path (allows scoped npm @paths, refuses traversal/control chars)."""
    if not isinstance(rel, str) or not rel or rel.startswith("/") or rel.endswith("/") or "\\" in rel:
        return False
    if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in rel):
        return False
    parts = rel.split("/")
    if any(p in ("", ".", "..") for p in parts):
        return False
    return True


def verify_upstream_manifest(root_dir):
    """If an extracted webapps archive carries manifest.json, verify every recorded file SHA-256."""
    manifest_path = os.path.join(root_dir, "manifest.json")
    if not os.path.isfile(manifest_path):
        return None
    with open(manifest_path, "r", encoding="utf-8") as fh:
        manifest = json.load(fh)
    root_real = os.path.realpath(root_dir)
    files = manifest.get("files", [])
    for entry in files:
        rel = entry["path"]
        if not _is_confined_manifest_path(rel):
            raise ValueError("Unsafe path in upstream manifest.json: {0!r}".format(rel))
        full = os.path.join(root_dir, *rel.split("/"))
        if os.path.islink(full) or not os.path.isfile(full):
            raise RuntimeError("Missing or symlinked file in upstream archive: {0}".format(rel))
        if not os.path.realpath(full).startswith(root_real + os.sep):
            raise ValueError("Path escapes archive root in upstream manifest.json: {0!r}".format(rel))
        if os.path.getsize(full) != int(entry["bytes"]):
            raise RuntimeError("Byte size mismatch in upstream archive for {0}".format(rel))
        actual = _sha256_file(full)
        if actual != entry["sha256"].lower():
            raise RuntimeError("SHA-256 mismatch in upstream archive for {0}".format(rel))
    return manifest


def _safe_extract_tar_gz(archive_path, dest_dir):
    """Extract .tar.gz safely: reject symlinks, hardlinks, device nodes, path traversal, and size bombs."""
    total_bytes = 0
    dest_real = os.path.realpath(dest_dir)
    with tarfile.open(archive_path, "r:gz") as tf:
        for member in tf.getmembers():
            if member.issym() or member.islnk() or member.isdev() or member.isfifo():
                raise ValueError("Archive contains disallowed non-regular entry: {0}".format(member.name))
            norm = member.name.replace("\\", "/")
            if norm.startswith("/") or ".." in norm.split("/"):
                raise ValueError("Archive contains unsafe path traversal: {0}".format(member.name))
            if member.isdir():
                target = os.path.realpath(os.path.join(dest_real, *norm.strip("/").split("/")))
                if target != dest_real and not target.startswith(dest_real + os.sep):
                    raise ValueError("Archive directory escapes destination: {0}".format(member.name))
                os.makedirs(target, exist_ok=True)
                continue
            if not member.isfile():
                raise ValueError("Archive contains unsupported member type: {0}".format(member.name))
            total_bytes += int(member.size)
            if total_bytes > MAX_UNCOMPRESSED_BYTES:
                raise ValueError("Archive exceeds maximum allowed uncompressed size")
            target = os.path.realpath(os.path.join(dest_real, *norm.split("/")))
            if not target.startswith(dest_real + os.sep):
                raise ValueError("Archive file escapes destination: {0}".format(member.name))
            os.makedirs(os.path.dirname(target), exist_ok=True)
            src = tf.extractfile(member)
            if src is None:
                raise ValueError("Unable to read archive member: {0}".format(member.name))
            with src, open(target, "wb") as out_fh:
                shutil.copyfileobj(src, out_fh)
            os.chmod(target, member.mode & 0o777 or 0o644)


def load_site_config(site_config_path=None):
    """Load site-specific series-naming hints and timing overrides (never stored in app descriptors)."""
    candidates = [
        site_config_path,
        os.environ.get("GE_DATAAPPS_SITE_CONFIG"),
        os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "site-config.json"),
        "/opt/gehc/mr_neurodesk_dataapps/site-config.json",
    ]
    path = next((p for p in candidates if p and os.path.isfile(p)), None)
    if not path:
        return {}
    with open(path, "r", encoding="utf-8") as fh:
        data = json.load(fh)
    return data if isinstance(data, dict) else {}


def _default_modality_hints(modality_hint):
    key = (modality_hint or "").strip().lower()
    if key == "flair":
        return ["flair", "dark_fluid", "dark-fluid"], ["stir", "t1_flair", "t1-flair"]
    if key in ("t1", "t1w"):
        return ["t1", "mprage", "bravo", "fspgr", "tfe"], ["flair", "t2", "dwi"]
    if key in ("t2", "t2w"):
        return ["t2", "fse", "tse", "cube"], ["flair", "t1", "t2*"]
    if key == "dwi":
        return ["dwi", "dti", "diff"], ["adc", "trace", "fa"]
    if key in ("ap", "_ap"):
        return (
            ["_ap", " ap", "-ap", "dir-ap", "pe_ap"],
            ["_pa", " pa", "-pa", "dir-pa", "pe_pa"],
        )
    if key in ("pa", "_pa"):
        return (
            ["_pa", " pa", "-pa", "dir-pa", "pe_pa"],
            ["_ap", " ap", "-ap", "dir-ap", "pe_ap"],
        )
    return ([modality_hint], []) if modality_hint else ([], [])


def default_worker_threads():
    """Return a bounded thread count for scanner CLIs, honoring GE_DATAAPPS_THREADS."""
    raw = os.environ.get("GE_DATAAPPS_THREADS", "").strip()
    if raw:
        try:
            val = int(raw)
            if val >= 1:
                return min(64, val)
        except ValueError:
            pass
    return min(8, max(1, os.cpu_count() or 1))


def find_installed_scanner_descriptors(bundles_dir):
    """Discover all installed drop-in webapps scanner.json descriptors under bundles_dir."""
    found = {}
    if not bundles_dir or not os.path.isdir(bundles_dir):
        return found
    for name in sorted(os.listdir(bundles_dir)):
        if name.startswith("."):
            continue
        app_root = os.path.join(bundles_dir, name)
        if not os.path.isdir(app_root):
            continue
        direct = os.path.join(app_root, "scanner.json")
        candidates = [direct]
        for child in sorted(os.listdir(app_root)):
            if child.startswith("."):
                continue
            sub = os.path.join(app_root, child, "scanner.json")
            if os.path.isfile(sub):
                candidates.append(sub)
        for cand in candidates:
            if os.path.isfile(cand):
                try:
                    with open(cand, "r", encoding="utf-8") as fh:
                        desc = validate_scanner_descriptor(json.load(fh))
                    found[desc["app"]] = (desc, os.path.dirname(cand))
                except Exception as exc:
                    sys.stderr.write("Warning: skipping invalid scanner descriptor {0}: {1}\n".format(cand, exc))
                break
    return found


def descriptor_to_manifest(descriptor, scanner_root, site_config=None):
    """Translate a validated scanner.json into the internal GE adapter manifest structure."""
    validate_scanner_descriptor(descriptor)
    site_hints = (site_config or {}).get("role_hints", {})
    app_hints = site_hints.get(descriptor["app"], {})
    global_modality_hints = site_hints.get("_modalities", {})

    roles = []
    for inp in descriptor["inputs"]:
        rid = inp["role"]
        # Exclude non-series dcm2niix sidecars from selectable DICOM roles.
        if inp.get("kind") == "sidecar":
            continue
        inp_type = inp.get("type", "")
        if inp_type and inp_type not in ("neuro:volume", "file", "files"):
            continue
        if rid in ("bval", "bvec", "sidecar", "json"):
            continue
        hints = list(app_hints.get(rid, []))
        default_desc, default_excl = _default_modality_hints(inp.get("modalityHint"))
        if not hints and inp.get("modalityHint"):
            hints = list(global_modality_hints.get(inp["modalityHint"], default_desc))
        roles.append({
            "id": rid,
            "required": bool(inp.get("required", True)),
            "min_contrasts": int(inp.get("minContrasts", 1)),
            "description_hints": hints,
            "exclude_hints": default_excl,
        })

    options = []
    for opt in descriptor.get("options", []):
        entry = {
            "name": opt["name"],
            "type": opt["type"],
            "default": opt.get("default", False if opt["type"] == "boolean" else ""),
            "description": opt.get("description", ""),
        }
        if opt.get("enum"):
            entry["allowed_values"] = [str(x) for x in opt["enum"]]
        options.append(entry)

    outputs = []
    emit_qc = False
    for out in descriptor["outputs"]:
        if out["encoding"] == "qc-report":
            emit_qc = True
        outputs.append({
            "id": out["role"],
            "series_description": out["seriesDescription"],
            "encoding": out["encoding"],
            "image_type": out.get("imageType", "DERIVED\\PRIMARY\\OTHER"),
            "derivation_description": out["derivationDescription"],
            "ucum_unit": out.get("ucumUnit"),
            "grid_mode": out.get("gridMode", "source-slices"),
            "grid_check": out.get("gridCheck", "exact-input"),
            "min_in_bounds_percent": out.get("minInBoundsPercent", 50),
            "require_nonzero_voxels": bool(out.get("requireNonzeroVoxels", True)),
            "allow_empty_mask": bool(out.get("allowEmptyMask", False)),
            "required": bool(out.get("required", True)),
        })

    exe_full = os.path.join(scanner_root, *descriptor["executable"].split("/"))
    inv = descriptor["invocation"]
    caps = set(inv.get("capabilities", []))

    return {
        "id": descriptor["app"],
        "version": descriptor["version"],
        "runtime_tier": "webapps-drop-in",
        "_scanner_root": scanner_root,
        "_scanner_descriptor": descriptor,
        "_app_dir": scanner_root,
        "ge": {
            "app_name": descriptor["displayName"],
            "description": descriptor["description"],
            "mode": "FLOAT",
            "selection": "SELECTED",
            "instances": "ONE_INST_ONLY",
        },
        "inputs": {
            "min_series": sum(1 for r in roles if r["required"]),
            "max_series": len(roles),
            "allow_enhanced_mr": all(inp.get("allowEnhancedMr", True) for inp in descriptor["inputs"]),
            "roles": roles,
        },
        "self_check": {
            "command": exe_full,
            "args": list(descriptor["selfCheck"]["args"]),
            "min_free_ram_mib": int(descriptor["selfCheck"]["minFreeRamMiB"]),
        },
        "options": options,
        "outputs": outputs,
        "webapp": {
            "descriptor": descriptor,
            "cli_path": exe_full,
            "cli_asset_id": "scanner-cli",
            "dcm2niix_asset_id": "dcm2niix",
            "args": list(inv["args"]),
            "optional_role_args": dict(inv.get("optionalArgs") or {}),
            "option_args": dict(inv.get("optionArgs") or {}),
            "report_flag": inv.get("reportFlag", "--report"),
            "timeout_secs": int(inv.get("timeoutSecs", 1800)),
            "allow_4d_dwi": "input.4d-dwi" in caps,
            "emit_qc_report": emit_qc,
            "output": {"kind": "report"},
        },
        "assets": [],
    }


def expand_descriptor_argv(descriptor, inputs, out_dir, out_file, report_path, resolved_options, threads=None):
    """Expand a validated scanner.json invocation into a literal argv list (no shell)."""
    validate_scanner_descriptor(descriptor)
    opt_types = {o["name"]: o["type"] for o in descriptor.get("options", [])}

    def _subst(token):
        def _repl(match):
            key = match.group(1)
            if key == "output_dir":
                return out_dir
            if key == "output_file":
                if not out_file:
                    raise RuntimeError("Descriptor requires {output_file} but none was provided")
                return out_file
            if key == "report":
                if not report_path:
                    raise RuntimeError("Descriptor requires {report} but none was provided")
                return report_path
            if key == "threads":
                return str(threads or 1)
            if key.startswith("input:"):
                role = key[len("input:"):]
                if role not in inputs or not inputs[role]:
                    raise RuntimeError("Missing required input path for role '{0}'".format(role))
                return inputs[role]
            if key.startswith("opt:"):
                name = key[len("opt:"):]
                if name not in resolved_options:
                    raise RuntimeError("Missing value for option '{0}'".format(name))
                return str(resolved_options[name])
            raise ValueError("Unsupported placeholder {{{0}}}".format(key))
        return _PLACEHOLDER_RE.sub(_repl, token)

    inv = descriptor["invocation"]
    argv = [_subst(tok) for tok in inv["args"]]
    for role, tokens in (inv.get("optionalArgs") or {}).items():
        if inputs.get(role):
            for tok in tokens:
                argv.append(_subst(tok))
    for name, spec in (inv.get("optionArgs") or {}).items():
        if name not in resolved_options:
            continue
        raw = resolved_options[name]
        if isinstance(spec, list):
            if str(raw) == "":
                continue
            for tok in spec:
                argv.append(_subst(tok))
        elif isinstance(spec, dict):
            truthy = raw if isinstance(raw, bool) else str(raw).lower() in ("true", "1", "yes")
            if opt_types.get(name) == "boolean":
                branch = spec.get("true") if truthy else spec.get("false")
                for tok in (branch or []):
                    argv.append(_subst(tok))
    return argv


def install_webapps_archive(
    archive_path,
    bundles_dir,
    catalog_path=None,
    sig_path=None,
    pubkey_pem=None,
    allow_unverified=False,
    skip_self_check=False,
    bin_dir=None,
    launcher_path=None,
    register_ge=False,
    log_cb=None,
):
    """Verify, safely extract, self-check, and install an untouched neurodesk/webapps CLI archive."""
    def _log(msg):
        if log_cb:
            log_cb(msg)

    archive_path = os.path.abspath(archive_path)
    if not os.path.isfile(archive_path):
        raise FileNotFoundError("Archive not found: {0}".format(archive_path))
    archive_sha = _sha256_file(archive_path)
    expected_desc_sha = None

    if not allow_unverified:
        if not catalog_path or not sig_path:
            raise ValueError(
                "Refusing unverified archive install: supply --catalog and --catalog-sig "
                "(or pass --allow-unverified only for local development)"
            )
        using_pinned_key = pubkey_pem is None
        effective_pubkey = PINNED_SCANNER_CATALOG_PUBKEY_PEM if using_pinned_key else pubkey_pem
        with open(catalog_path, "r", encoding="utf-8") as fh:
            catalog_data = json.load(fh)
        with open(sig_path, "r", encoding="utf-8") as fh:
            sig_envelope = json.load(fh)
        if using_pinned_key:
            if catalog_data.get("keyId") != PINNED_SCANNER_CATALOG_KEY_ID:
                raise ValueError(
                    "Catalog keyId '{0}' does not match pinned keyId '{1}'".format(
                        catalog_data.get("keyId"), PINNED_SCANNER_CATALOG_KEY_ID
                    )
                )
            if sig_envelope.get("keyId") != PINNED_SCANNER_CATALOG_KEY_ID:
                raise ValueError(
                    "Signature keyId '{0}' does not match pinned keyId '{1}'".format(
                        sig_envelope.get("keyId"), PINNED_SCANNER_CATALOG_KEY_ID
                    )
                )
        verify_catalog_signature(catalog_data, sig_envelope, effective_pubkey)
        matched = None
        for entry in (catalog_data.get("apps") or {}).values():
            for arc in entry.get("archives", []):
                if arc.get("target") == "linux-x64" and arc.get("sha256", "").lower() == archive_sha:
                    matched = arc
                    break
            if matched:
                break
        if matched is None:
            raise RuntimeError(
                "Archive SHA-256 {0} is not listed in signed scanner-catalog.json".format(archive_sha)
            )
        expected_desc_sha = matched.get("descriptorSha256")
        _log("Verified archive {0} against Ed25519-signed scanner-catalog.json".format(archive_sha[:16]))

    stage_tmp = tempfile.mkdtemp(prefix="gedataapps_install_")
    try:
        ext_dir = os.path.join(stage_tmp, "extracted")
        os.makedirs(ext_dir, exist_ok=True)
        _safe_extract_tar_gz(archive_path, ext_dir)

        entries = [e for e in os.listdir(ext_dir) if not e.startswith(".")]
        if len(entries) == 1 and os.path.isdir(os.path.join(ext_dir, entries[0])):
            root_dir = os.path.join(ext_dir, entries[0])
        else:
            root_dir = ext_dir

        verify_upstream_manifest(root_dir)
        desc_path = os.path.join(root_dir, "scanner.json")
        if not os.path.isfile(desc_path):
            raise RuntimeError("Archive lacks required scanner.json run descriptor at archive root")
        with open(desc_path, "r", encoding="utf-8") as fh:
            descriptor = validate_scanner_descriptor(json.load(fh))

        if descriptor["target"] != "linux-x64":
            raise RuntimeError("GE SIGNAWorks requires linux-x64 archive, got {0}".format(descriptor["target"]))
        if expected_desc_sha and descriptor_sha256(descriptor) != expected_desc_sha:
            raise RuntimeError("scanner.json digest does not match signed scanner-catalog.json")

        missing_caps = sorted(set(descriptor["invocation"].get("capabilities", [])) - GE_ADAPTER_CAPABILITIES)
        if missing_caps:
            raise RuntimeError(
                "Archive '{0}' requires unsupported GE adapter capabilities: {1}".format(
                    descriptor["app"], ", ".join(missing_caps)
                )
            )

        exe_path = os.path.join(root_dir, *descriptor["executable"].split("/"))
        if not os.path.isfile(exe_path):
            raise RuntimeError("Declared executable missing in archive: {0}".format(descriptor["executable"]))
        os.chmod(exe_path, 0o755)

        if not skip_self_check:
            env = os.environ.copy()
            env["ORT_DISABLE_TELEMETRY"] = "1"
            proc = subprocess.Popen(
                [exe_path] + list(descriptor["selfCheck"]["args"]),
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                env=env,
                universal_newlines=True,
                encoding="utf-8",
                errors="replace",
            )
            out, _ = proc.communicate(timeout=120)
            if proc.returncode != 0:
                raise RuntimeError(
                    "Archive '{0}' failed self-check (rc={1}):\n{2}".format(
                        descriptor["app"], proc.returncode, out
                    )
                )
            _log("Self-check passed for {0} {1}".format(descriptor["app"], descriptor["version"]))

        # Atomic install into bundles/<app>/
        os.makedirs(bundles_dir, exist_ok=True)
        final_dir = os.path.join(bundles_dir, descriptor["app"])
        staging_dst = os.path.join(bundles_dir, ".{0}.staging.{1}".format(descriptor["app"], os.getpid()))
        if os.path.exists(staging_dst):
            shutil.rmtree(staging_dst)
        shutil.copytree(root_dir, staging_dst, symlinks=False)
        backup_dir = None
        if os.path.exists(final_dir):
            backup_dir = os.path.join(bundles_dir, ".{0}.backup.{1}".format(descriptor["app"], os.getpid()))
            if os.path.exists(backup_dir):
                shutil.rmtree(backup_dir)
            os.rename(final_dir, backup_dir)
        try:
            os.rename(staging_dst, final_dir)
        except Exception:
            if backup_dir and os.path.exists(backup_dir):
                os.rename(backup_dir, final_dir)
            raise
        if backup_dir and os.path.exists(backup_dir):
            shutil.rmtree(backup_dir, ignore_errors=True)

        wrapper_path = None
        if bin_dir and launcher_path:
            os.makedirs(bin_dir, exist_ok=True)
            wrapper_path = os.path.join(bin_dir, "run_" + descriptor["app"].replace("-", "_"))
            with open(wrapper_path, "w", encoding="utf-8", newline="\n") as fh:
                fh.write("#!/bin/bash\n")
                fh.write('exec "{0}" --app {1} "$@"\n'.format(launcher_path, descriptor["app"]))
            os.chmod(wrapper_path, 0o755)
            if register_ge:
                add_app = "/export/home/sdc/nuevo/scripts/install/addApp2System"
                if os.path.isfile(add_app):
                    subprocess.check_call([
                        add_app,
                        "--description=" + descriptor["description"],
                        "--instances=ONE_INST_ONLY",
                        "--mode=FLOAT",
                        "--selection=SELECTED",
                        "--verify",
                        descriptor["displayName"],
                        wrapper_path,
                    ])

        return {
            "app": descriptor["app"],
            "version": descriptor["version"],
            "displayName": descriptor["displayName"],
            "install_dir": final_dir,
            "wrapper": wrapper_path,
            "archive_sha256": archive_sha,
            "descriptor_sha256": descriptor_sha256(descriptor),
        }
    finally:
        shutil.rmtree(stage_tmp, ignore_errors=True)


def builtin_probe_manifest(repo_root):
    """Built-in GE DICOM probe runner command (scanner diagnostic, not an external webapp)."""
    return {
        "id": "probe",
        "version": "1.0.0",
        "runtime_tier": "builtin",
        "_app_dir": repo_root,
        "ge": {
            "app_name": "Neurodesk Probe",
            "description": "De-identified GE DICOM tag & geometry inspector",
            "mode": "FLOAT",
            "selection": "SELECTED",
            "instances": "ONE_INST_ONLY",
        },
        "inputs": {
            "min_series": 1,
            "max_series": 64,
            "allow_enhanced_mr": True,
            "roles": [
                {"id": "series", "required": True, "min_contrasts": 1, "series_description_hints": []},
            ],
        },
        "self_check": {},
        "options": [],
        "outputs": [],
        "assets": [],
    }
