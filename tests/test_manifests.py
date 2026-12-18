#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Unit tests for GE Data App adapter manifests, built-in probe, and drop-in scanner.json discovery."""

import json
import os
import sys
import tempfile
import unittest

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)

from ge_dataapps import ge_db, manifest as mmod, scanner_descriptor, toml_lite


def _sample_descriptor(app_id, display_name, inputs, options=None, outputs=None, args=None):
    return {
        "schemaVersion": 1,
        "app": app_id,
        "operation": "run",
        "version": "0.1.20261218",
        "target": "linux-x64",
        "executable": app_id,
        "archiveLayout": "single-top-dir",
        "displayName": display_name,
        "description": "{0} test descriptor".format(display_name),
        "notices": ["LICENSE"],
        "selfCheck": {"args": ["self-check"], "minFreeRamMiB": 2048},
        "invocation": {
            "args": args or ["{input:image}", "{output_dir}", "--report", "{report}"],
            "timeoutSecs": 600,
            "capabilities": ["input.3d-nifti"],
            "reportFlag": "--report",
        },
        "inputs": inputs,
        "options": options or [],
        "outputs": outputs or [{
            "role": "image",
            "encoding": "intensity-image",
            "mediaType": "application/gzip",
            "space": "input",
            "seriesDescription": display_name,
            "derivationDescription": "Derived by " + display_name,
            "gridMode": "source-slices",
            "gridCheck": "exact-input",
            "minInBoundsPercent": 50,
            "requireNonzeroVoxels": True,
            "allowEmptyMask": False,
            "required": True,
        }],
    }


class TestManifests(unittest.TestCase):
    def test_zero_duplicated_webapp_manifests_and_builtin_probe(self):
        # Duplicated webapp app.toml files are gone; probe is built-in.
        found = mmod.list_app_ids()
        self.assertIn("probe", found)
        for removed in ("bison", "brain-extraction", "brainchop", "degibbs", "dwidenoise", "flames", "musclemap", "n4", "synthseg", "synthsr", "totalsegmentator", "tumour-report"):
            self.assertFalse(os.path.exists(os.path.join(REPO_ROOT, "apps", removed)), removed)
        probe = mmod.load_manifest("probe")
        self.assertEqual(probe["id"], "probe")
        self.assertEqual(probe["runtime_tier"], "builtin")

    def test_remaining_toml_manifests_match_stdlib_tomllib(self):
        try:
            import tomllib
        except ImportError:
            self.skipTest("stdlib tomllib unavailable on Python < 3.11")

        apps_dir = os.path.join(REPO_ROOT, "apps")
        if not os.path.isdir(apps_dir):
            return
        for aid in sorted(os.listdir(apps_dir)):
            path = os.path.join(apps_dir, aid, "app.toml")
            if not os.path.isfile(path):
                continue
            with open(path, "rb") as fh:
                expected = tomllib.load(fh)
            actual = toml_lite.load_file(path)
            self.assertEqual(actual, expected, msg="Mismatch parsing {0}/app.toml".format(aid))

    def test_options_and_template_expansion_from_scanner_descriptor(self):
        desc = _sample_descriptor(
            "brain-extraction",
            "BrainExtraction",
            inputs=[{"role": "image", "required": True, "type": "neuro:volume", "formats": ["nifti"], "description": "Head", "allowEnhancedMr": True, "minContrasts": 1}],
            options=[{"name": "method", "type": "string", "description": "Method", "enum": ["mindgrab", "bet", "synthstrip"], "default": "mindgrab"}],
        )
        desc["invocation"]["optionArgs"] = {"method": ["--method", "{opt:method}"]}
        m = scanner_descriptor.descriptor_to_manifest(desc, "/tmp/fake")
        opts = mmod.resolve_options(m, {"method": "synthstrip"})
        self.assertEqual(opts["method"], "synthstrip")
        expanded = mmod.expand_template("Brain Extraction ({opt:method})", opts)
        self.assertEqual(expanded, "Brain Extraction (synthstrip)")
        with self.assertRaises(ValueError):
            mmod.resolve_options(m, {"method": "invalid_method"})
        with self.assertRaises(ValueError):
            mmod.resolve_options(m, {"nonexistent": "1"})

    def test_auto_assign_roles_with_site_config_hints(self):
        synthetic_series = [
            {"image_set_id": 3, "dcm_series_id": "7", "series_description": "3D_T1_MPRAGE", "role": "t1w", "image_count": 176},
            {"image_set_id": 4, "dcm_series_id": "8", "series_description": "3D_FLAIR_SAG", "role": "flair", "image_count": 160},
            {"image_set_id": 5, "dcm_series_id": "901", "series_description": "QSMxT QSM (rts)", "role": "qsm", "image_count": 160},
        ]
        bison_desc = _sample_descriptor(
            "bison",
            "BISON",
            inputs=[
                {"role": "t1", "required": True, "type": "neuro:volume", "formats": ["nifti"], "description": "T1", "allowEnhancedMr": True, "minContrasts": 1, "modalityHint": "T1w"},
                {"role": "flair", "required": False, "type": "neuro:volume", "formats": ["nifti"], "description": "FLAIR", "allowEnhancedMr": True, "minContrasts": 1, "modalityHint": "FLAIR"},
            ],
            args=["--t1", "{input:t1}", "--output", "{output_dir}", "--report", "{report}"],
        )
        bison_desc["invocation"]["optionalArgs"] = {"flair": ["--flair", "{input:flair}"]}
        site_cfg = {"role_hints": {"bison": {"t1": ["mprage", "t1"], "flair": ["flair"]}}}
        bison = scanner_descriptor.descriptor_to_manifest(bison_desc, "/tmp/bison", site_config=site_cfg)
        bison_roles = ge_db.auto_assign_roles(bison, synthetic_series)
        self.assertEqual(bison_roles["t1"]["image_set_id"], 3)
        self.assertEqual(bison_roles["flair"]["image_set_id"], 4)

        no_flair = [s for s in synthetic_series if s["image_set_id"] != 4]
        bison_no_flair = ge_db.auto_assign_roles(bison, no_flair)
        self.assertEqual(bison_no_flair["t1"]["image_set_id"], 3)
        self.assertIsNone(bison_no_flair["flair"])


if __name__ == "__main__":
    unittest.main()
