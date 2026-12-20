#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""End-to-end tests for drop-in webapps archive install, Ed25519 catalog verification, and site-kit packing."""

import base64
import hashlib
import json
import os
import shutil
import sys
import tarfile
import tempfile
import unittest

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)

from ge_dataapps import manifest as mmod, scanner_descriptor
from scripts import pack_site_kit


def _sha256_bytes(data):
    return hashlib.sha256(data).hexdigest()


def _build_fake_webapps_archive(dest_tar, app_id="demo-app", include_symlink=False, bad_manifest=False):
    stage = tempfile.mkdtemp(prefix="fake_webapp_")
    try:
        top = os.path.join(stage, "{0}-0.1.20261218-linux-x64".format(app_id))
        os.makedirs(top, exist_ok=True)
        exe = os.path.join(top, app_id)
        with open(exe, "w", encoding="utf-8", newline="\n") as fh:
            fh.write("#!/bin/sh\nif [ \"$1\" = \"self-check\" ]; then echo '{\"ok\":true}'; exit 0; fi\nexit 0\n")
        os.chmod(exe, 0o755)
        with open(os.path.join(top, "LICENSE"), "w", encoding="utf-8") as fh:
            fh.write("Apache-2.0\n")
        with open(os.path.join(top, "NOTICE"), "w", encoding="utf-8") as fh:
            fh.write("Neurodesk\n")
        scoped_dir = os.path.join(top, "app", "node_modules", "@brainchop", "core")
        os.makedirs(scoped_dir, exist_ok=True)
        with open(os.path.join(scoped_dir, "LICENSE"), "w", encoding="utf-8") as fh:
            fh.write("MIT\n")
        descriptor = {
            "schemaVersion": 1,
            "app": app_id,
            "operation": "run",
            "version": "0.1.20261218",
            "target": "linux-x64",
            "executable": app_id,
            "archiveLayout": "single-top-dir",
            "displayName": "DemoApp",
            "description": "Drop-in test app",
            "notices": ["LICENSE", "NOTICE"],
            "selfCheck": {"args": ["self-check"], "minFreeRamMiB": 512},
            "invocation": {
                "args": ["{input:image}", "{output_dir}", "--report", "{report}"],
                "timeoutSecs": 60,
                "capabilities": ["input.3d-nifti"],
                "reportFlag": "--report",
            },
            "inputs": [{
                "role": "image",
                "required": True,
                "type": "neuro:volume",
                "formats": ["nifti"],
                "description": "3D MRI",
                "allowEnhancedMr": True,
                "minContrasts": 1,
            }],
            "options": [],
            "outputs": [{
                "role": "image",
                "encoding": "intensity-image",
                "mediaType": "application/gzip",
                "space": "input",
                "seriesDescription": "Demo output",
                "derivationDescription": "Derived by DemoApp",
                "gridMode": "source-slices",
                "gridCheck": "exact-input",
                "minInBoundsPercent": 50,
                "requireNonzeroVoxels": True,
                "allowEmptyMask": False,
                "required": True,
            }],
        }
        with open(os.path.join(top, "scanner.json"), "w", encoding="utf-8", newline="\n") as fh:
            fh.write(json.dumps(descriptor, indent=2, sort_keys=True) + "\n")

        files = []
        for root_walk, _, fnames in os.walk(top):
            for fn in sorted(fnames):
                full = os.path.join(root_walk, fn)
                rel = os.path.relpath(full, top).replace("\\", "/")
                with open(full, "rb") as fh:
                    data = fh.read()
                files.append({
                    "path": rel,
                    "bytes": len(data),
                    "sha256": ("0" * 64) if (bad_manifest and rel == app_id) else _sha256_bytes(data),
                })
        files.sort(key=lambda e: e["path"])
        with open(os.path.join(top, "manifest.json"), "w", encoding="utf-8", newline="\n") as fh:
            fh.write(json.dumps({"schema": 1, "version": "0.1.20261218", "target": "linux-x64", "files": files}, indent=2) + "\n")

        with tarfile.open(dest_tar, "w:gz") as tf:
            for fn in sorted(os.listdir(top)):
                tf.add(os.path.join(top, fn), arcname=os.path.basename(top) + "/" + fn)
            if include_symlink:
                info = tarfile.TarInfo(os.path.basename(top) + "/evil_link")
                info.type = tarfile.SYMTYPE
                info.linkname = "/etc/passwd"
                tf.addfile(info)
        return descriptor
    finally:
        shutil.rmtree(stage, ignore_errors=True)


class TestScannerDescriptorAdapter(unittest.TestCase):
    def test_signed_catalog_install_discovery_and_site_kit(self):
        try:
            from nacl.signing import SigningKey
        except ImportError:
            self.skipTest("PyNaCl required for Ed25519 test")

        tmp = tempfile.mkdtemp(prefix="ge_dropin_test_")
        try:
            archive = os.path.join(tmp, "demo-app-0.1.20261218-linux-x64.tar.gz")
            descriptor = _build_fake_webapps_archive(archive)
            with open(archive, "rb") as fh:
                archive_sha = _sha256_bytes(fh.read())

            sk = SigningKey.generate()
            raw_pub = bytes(sk.verify_key)
            # Standard Ed25519 SPKI DER header (12 bytes) + 32-byte raw key
            spki_der = bytes.fromhex("302a300506032b6570032100") + raw_pub
            pub_pem = "-----BEGIN PUBLIC KEY-----\n{0}\n-----END PUBLIC KEY-----\n".format(
                base64.b64encode(spki_der).decode("ascii")
            )
            pub_path = os.path.join(tmp, "pub.pem")
            with open(pub_path, "w", encoding="utf-8") as fh:
                fh.write(pub_pem)

            catalog = {
                "schemaVersion": 1,
                "repository": "neurodesk/webapps",
                "keyId": "test-key",
                "apps": {
                    "demo-app": {
                        "app": "demo-app",
                        "displayName": "DemoApp",
                        "description": "Drop-in test app",
                        "archives": [{
                            "target": "linux-x64",
                            "version": "0.1.20261218",
                            "url": "https://example.test/demo-app.tar.gz",
                            "sha256": archive_sha,
                            "bytes": os.path.getsize(archive),
                            "descriptorSha256": scanner_descriptor.descriptor_sha256(descriptor),
                            "descriptor": descriptor,
                        }],
                    }
                },
            }
            cat_path = os.path.join(tmp, "scanner-catalog.json")
            with open(cat_path, "wb") as fh:
                fh.write(scanner_descriptor.canonical_json_bytes(catalog))
            sig_bytes = sk.sign(scanner_descriptor.canonical_json_bytes(catalog)).signature
            sig_path = os.path.join(tmp, "scanner-catalog.json.sig")
            with open(sig_path, "w", encoding="utf-8") as fh:
                json.dump({"schemaVersion": 1, "algorithm": "ed25519", "keyId": "test-key", "signature": base64.b64encode(sig_bytes).decode("ascii")}, fh)

            bundles_dir = os.path.join(tmp, "bundles")
            bin_dir = os.path.join(tmp, "bin")
            res = scanner_descriptor.install_webapps_archive(
                archive_path=archive,
                bundles_dir=bundles_dir,
                catalog_path=cat_path,
                sig_path=sig_path,
                pubkey_pem=pub_pem,
                bin_dir=bin_dir,
                launcher_path="/opt/gehc/mr_neurodesk_dataapps/run_ge_dataapp",
            )
            self.assertEqual(res["app"], "demo-app")
            self.assertTrue(os.path.isfile(os.path.join(bin_dir, "run_demo_app")))
            self.assertIn("demo-app", mmod.list_app_ids(bundles_dir=bundles_dir))
            sc = mmod.run_self_check("demo-app", bundles_dir=bundles_dir)
            self.assertTrue(sc["ok"], msg=sc)

            # Tampered catalog must fail Ed25519 verification
            bad_cat = os.path.join(tmp, "bad-catalog.json")
            tampered = dict(catalog)
            tampered["keyId"] = "evil-key"
            with open(bad_cat, "wb") as fh:
                fh.write(scanner_descriptor.canonical_json_bytes(tampered))
            with self.assertRaises(Exception):
                scanner_descriptor.install_webapps_archive(
                    archive_path=archive,
                    bundles_dir=bundles_dir,
                    catalog_path=bad_cat,
                    sig_path=sig_path,
                    pubkey_pem=pub_pem,
                )

            # Single-file site-kit bundler keeps webapps archive untouched
            kit_out = os.path.join(tmp, "site-kit.tar.gz")
            pack_site_kit.pack_site_kit(
                archives=[archive],
                catalog_path=cat_path,
                sig_path=sig_path,
                pubkey_path=pub_path,
                out_path=kit_out,
            )
            self.assertTrue(os.path.isfile(kit_out))
            self.assertTrue(os.path.isfile(kit_out + ".sha256"))
            with tarfile.open(kit_out, "r:gz") as tf:
                names = tf.getnames()
                self.assertTrue(any(n.endswith("/install-site-kit.sh") for n in names))
                self.assertTrue(any(n.endswith("/archives/demo-app-0.1.20261218-linux-x64.tar.gz") for n in names))
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_rejects_symlinks_and_corrupted_upstream_manifest(self):
        tmp = tempfile.mkdtemp(prefix="ge_dropin_neg_")
        try:
            sym_arc = os.path.join(tmp, "sym.tar.gz")
            _build_fake_webapps_archive(sym_arc, include_symlink=True)
            with self.assertRaises(ValueError):
                scanner_descriptor.install_webapps_archive(sym_arc, os.path.join(tmp, "b1"), allow_unverified=True)

            bad_arc = os.path.join(tmp, "bad.tar.gz")
            _build_fake_webapps_archive(bad_arc, bad_manifest=True)
            with self.assertRaises(RuntimeError):
                scanner_descriptor.install_webapps_archive(bad_arc, os.path.join(tmp, "b2"), allow_unverified=True)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_pinned_production_pubkey_decodes_and_rejects_untrusted_key(self):
        raw = scanner_descriptor._ed25519_raw_pubkey_from_pem(
            scanner_descriptor.PINNED_SCANNER_CATALOG_PUBKEY_PEM
        )
        self.assertEqual(
            raw.hex(),
            "cae27bc40722e9214075cf54ae102fac53dda290b167517a564913f510f5edd4",
        )
        self.assertEqual(scanner_descriptor.PINNED_SCANNER_CATALOG_KEY_ID, "neurodesk-scanner-2026")
        script = pack_site_kit._install_site_kit_script()
        self.assertIn('TRUSTED_PUBKEY=""', script)
        self.assertNotIn('${KIT_DIR}/catalog/scanner-catalog.pub.pem', script)

        tmp = tempfile.mkdtemp(prefix="ge_pinned_key_")
        try:
            arc = os.path.join(tmp, "demo.tar.gz")
            _build_fake_webapps_archive(arc)
            cat_path = os.path.join(tmp, "scanner-catalog.json")
            sig_path = os.path.join(tmp, "scanner-catalog.json.sig")
            with open(cat_path, "w", encoding="utf-8") as fh:
                json.dump({"schemaVersion": 1, "keyId": "neurodesk-scanner-2026", "apps": {}}, fh)
            with open(sig_path, "w", encoding="utf-8") as fh:
                json.dump(
                    {
                        "schemaVersion": 1,
                        "algorithm": "ed25519",
                        "keyId": "neurodesk-scanner-2026",
                        "signature": base64.b64encode(b"\x00" * 64).decode("ascii"),
                    },
                    fh,
                )
            with self.assertRaises(Exception):
                scanner_descriptor.install_webapps_archive(
                    arc,
                    os.path.join(tmp, "bundles"),
                    catalog_path=cat_path,
                    sig_path=sig_path,
                    pubkey_pem=None,
                )
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_ap_pa_hints_and_default_worker_threads(self):
        from ge_dataapps import ge_db

        ap_inc, ap_exc = scanner_descriptor._default_modality_hints("_ap")
        pa_inc, pa_exc = scanner_descriptor._default_modality_hints("_pa")
        self.assertIn("ap", ap_inc)
        self.assertIn("pa", ap_exc)
        self.assertIn("pa", pa_inc)
        self.assertIn("ap", pa_exc)

        sdc_manifest = {
            "inputs": {
                "roles": [
                    {"id": "image1", "required": True, "description_hints": ap_inc, "exclude_hints": ap_exc},
                    {"id": "image2", "required": True, "description_hints": pa_inc, "exclude_hints": pa_exc},
                ]
            }
        }
        # H4: handles _PAT2, AP b0 / PA b0, and does NOT bind localizer or DTI_APT!
        pat2_series = [
            {"image_set_id": 1, "series_description": "3-Plane Loc", "role": "other"},
            {"image_set_id": 2, "series_description": "ep2d_PA_PAT2", "role": "other"},
            {"image_set_id": 3, "series_description": "ep2d_AP_PAT2", "role": "other"},
        ]
        assigned = ge_db.auto_assign_roles(sdc_manifest, pat2_series)
        self.assertEqual(assigned["image1"]["image_set_id"], 3)
        self.assertEqual(assigned["image2"]["image_set_id"], 2)

        space_series = [
            {"image_set_id": 10, "series_description": "3-Plane Loc", "role": "other"},
            {"image_set_id": 11, "series_description": "AP b0", "role": "other"},
            {"image_set_id": 12, "series_description": "PA b0", "role": "other"},
        ]
        assigned2 = ge_db.auto_assign_roles(sdc_manifest, space_series)
        self.assertEqual(assigned2["image1"]["image_set_id"], 11)
        self.assertEqual(assigned2["image2"]["image_set_id"], 12)

        apt_series = [
            {"image_set_id": 20, "series_description": "3-Plane Loc", "role": "other"},
            {"image_set_id": 21, "series_description": "DTI_APT", "role": "other"},
            {"image_set_id": 22, "series_description": "b0_PA", "role": "other"},
        ]
        assigned3 = ge_db.auto_assign_roles(sdc_manifest, apt_series)
        self.assertIsNone(assigned3["image1"])
        self.assertEqual(assigned3["image2"]["image_set_id"], 22)

        saved = os.environ.get("GE_DATAAPPS_THREADS")
        try:
            os.environ.pop("GE_DATAAPPS_THREADS", None)
            default_t = scanner_descriptor.default_worker_threads()
            self.assertGreaterEqual(default_t, 1)
            self.assertLessEqual(default_t, 8)
            os.environ["GE_DATAAPPS_THREADS"] = "4"
            self.assertEqual(scanner_descriptor.default_worker_threads(), 4)
            os.environ["GE_DATAAPPS_THREADS"] = "999"
            self.assertEqual(scanner_descriptor.default_worker_threads(), 64)
            os.environ["GE_DATAAPPS_THREADS"] = "not-an-int"
            self.assertEqual(scanner_descriptor.default_worker_threads(), default_t)
        finally:
            if saved is None:
                os.environ.pop("GE_DATAAPPS_THREADS", None)
            else:
                os.environ["GE_DATAAPPS_THREADS"] = saved

    def test_load_report_artifacts_accepts_outputs_fallback_and_enforces_confinement(self):
        from ge_dataapps.engines.webapp_nifti import _load_report_artifacts

        tmp = tempfile.mkdtemp(prefix="ge_report_test_")
        try:
            out_dir = os.path.join(tmp, "out")
            os.makedirs(out_dir)
            fa_path = os.path.join(out_dir, "input_FA.nii.gz")
            with open(fa_path, "wb") as fh:
                fh.write(b"fake-nifti")
            outside = os.path.join(tmp, "outside.nii.gz")
            with open(outside, "wb") as fh:
                fh.write(b"escape")

            # Standard "artifacts" key works.
            rep_art = os.path.join(tmp, "rep-artifacts.json")
            with open(rep_art, "w", encoding="utf-8") as fh:
                json.dump({"schemaVersion": 1, "artifacts": [{"role": "fa", "path": fa_path}]}, fh)
            self.assertEqual(_load_report_artifacts(rep_art, out_dir, "dwi2trx"), {"fa": os.path.realpath(fa_path)})

            # Alternate "outputs" key (noddi, dwi2trx, hmc, brain2print, browserqc, easy-mp2rage) works.
            rep_out = os.path.join(tmp, "rep-outputs.json")
            with open(rep_out, "w", encoding="utf-8") as fh:
                json.dump({"schemaVersion": 1, "outputs": [{"role": "fa", "path": "input_FA.nii.gz"}]}, fh)
            self.assertEqual(_load_report_artifacts(rep_out, out_dir, "dwi2trx"), {"fa": os.path.realpath(fa_path)})

            # Confinement is still enforced for "outputs" entries.
            rep_esc = os.path.join(tmp, "rep-escape.json")
            with open(rep_esc, "w", encoding="utf-8") as fh:
                json.dump({"schemaVersion": 1, "outputs": [{"role": "fa", "path": outside}]}, fh)
            with self.assertRaisesRegex(RuntimeError, "escapes output directory"):
                _load_report_artifacts(rep_esc, out_dir, "dwi2trx")

            # Missing both keys fails clearly.
            rep_missing = os.path.join(tmp, "rep-missing.json")
            with open(rep_missing, "w", encoding="utf-8") as fh:
                json.dump({"schemaVersion": 1}, fh)
            with self.assertRaisesRegex(RuntimeError, "missing 'artifacts'"):
                _load_report_artifacts(rep_missing, out_dir, "dwi2trx")
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()
