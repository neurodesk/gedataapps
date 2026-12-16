#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Unit tests for all 15 Neurodesk GE Data App manifests, TOML parser, and role matching."""

import os
import sys
import unittest

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)

from ge_dataapps import ge_db, manifest as mmod, toml_lite

EXPECTED_APPS = [
    "bison",
    "brain-extraction",
    "brainchop",
    "degibbs",
    "dwidenoise",
    "flames",
    "musclemap",
    "n4",
    "probe",
    "qiba-msk",
    "qsmxt",
    "synthseg",
    "synthsr",
    "totalsegmentator",
    "tumour-report",
]


class TestManifests(unittest.TestCase):
    def test_all_15_apps_present(self):
        found = mmod.list_app_ids()
        self.assertEqual(found, EXPECTED_APPS)

    def test_toml_lite_matches_stdlib_tomllib(self):
        try:
            import tomllib
        except ImportError:
            self.skipTest("stdlib tomllib unavailable on Python < 3.11")

        for aid in EXPECTED_APPS:
            path = os.path.join(REPO_ROOT, "apps", aid, "app.toml")
            with open(path, "rb") as fh:
                expected = tomllib.load(fh)
            actual = toml_lite.load_file(path)
            self.assertEqual(actual, expected, msg="Mismatch parsing {0}/app.toml".format(aid))

    def test_all_manifests_validate_and_have_linux_x64_assets(self):
        manifests = mmod.load_all_manifests()
        self.assertEqual(len(manifests), 15)
        for m in manifests:
            aid = m["id"]
            self.assertIn("ge", m)
            self.assertTrue(m["ge"]["app_name"])
            self.assertTrue(m["ge"]["description"])
            self.assertIn("inputs", m)
            for asset in m.get("assets", []):
                url = asset.get("source_url", "")
                if url:
                    self.assertNotIn("win-x64", url, msg="{0} still references win-x64".format(aid))
                    self.assertTrue(
                        asset.get("archive_sha256") or asset.get("file_sha256"),
                        msg="{0} asset {1} missing pinned sha256".format(aid, asset["id"]),
                    )

    def test_options_and_template_expansion(self):
        be = mmod.load_manifest("brain-extraction")
        opts = mmod.resolve_options(be, {"method": "synthstrip"})
        self.assertEqual(opts["method"], "synthstrip")
        expanded = mmod.expand_template("Brain Extraction ({opt:method})", opts)
        self.assertEqual(expanded, "Brain Extraction (synthstrip)")

        with self.assertRaises(ValueError):
            mmod.resolve_options(be, {"method": "invalid_method"})
        with self.assertRaises(ValueError):
            mmod.resolve_options(be, {"nonexistent": "1"})

    def test_auto_assign_roles(self):
        synthetic_series = [
            {
                "image_set_id": 1,
                "dcm_series_id": "5",
                "series_description": "GRE_1mm_Mag",
                "role": "magnitude",
                "image_count": 160,
            },
            {
                "image_set_id": 2,
                "dcm_series_id": "6",
                "series_description": "GRE_1mm_Phase",
                "role": "phase",
                "image_count": 160,
            },
            {
                "image_set_id": 3,
                "dcm_series_id": "7",
                "series_description": "3D_T1_MPRAGE",
                "role": "t1w",
                "image_count": 176,
            },
            {
                "image_set_id": 4,
                "dcm_series_id": "8",
                "series_description": "3D_FLAIR_SAG",
                "role": "flair",
                "image_count": 160,
            },
            {
                "image_set_id": 5,
                "dcm_series_id": "901",
                "series_description": "QSMxT QSM (rts)",
                "role": "qsm",
                "image_count": 160,
            },
        ]

        # QSMxT should pick mag (1) and phase (2), leaving complex=None
        qsm = mmod.load_manifest("qsmxt")
        qsm_roles = ge_db.auto_assign_roles(qsm, synthetic_series)
        self.assertIsNone(qsm_roles["complex"])
        self.assertEqual(qsm_roles["magnitude"]["image_set_id"], 1)
        self.assertEqual(qsm_roles["phase"]["image_set_id"], 2)
        self.assertIsNone(qsm_roles["real"])
        self.assertIsNone(qsm_roles["imaginary"])

        # QSMxT on a single combined GE SWAN complex series (Mag+Real+Imag in one series)
        ge_swan_series = [
            {
                "image_set_id": 9,
                "dcm_series_id": "5",
                "series_description": "QSM Ax SWAN",
                "role": "complex",
                "components": ["imaginary", "magnitude", "real"],
                "image_count": 4608,
            }
        ]
        swan_roles = ge_db.auto_assign_roles(qsm, ge_swan_series)
        self.assertEqual(swan_roles["complex"]["image_set_id"], 9)
        self.assertIsNone(swan_roles["magnitude"])
        self.assertIsNone(swan_roles["phase"])
        self.assertIsNone(swan_roles["real"])
        self.assertIsNone(swan_roles["imaginary"])

        # QSMxT on separate Real + Imaginary series (no Phase)
        ge_ri_series = [
            {
                "image_set_id": 10,
                "dcm_series_id": "5",
                "series_description": "SWAN_Real",
                "role": "real",
                "image_count": 1536,
            },
            {
                "image_set_id": 11,
                "dcm_series_id": "6",
                "series_description": "SWAN_Imag",
                "role": "imaginary",
                "image_count": 1536,
            },
        ]
        ri_roles = ge_db.auto_assign_roles(qsm, ge_ri_series)
        self.assertIsNone(ri_roles["complex"])
        self.assertIsNone(ri_roles["magnitude"])
        self.assertIsNone(ri_roles["phase"])
        self.assertEqual(ri_roles["real"]["image_set_id"], 10)
        self.assertEqual(ri_roles["imaginary"]["image_set_id"], 11)

        # BISON requires T1 and optionally matches FLAIR
        bison = mmod.load_manifest("bison")
        bison_roles = ge_db.auto_assign_roles(bison, synthetic_series)
        self.assertEqual(bison_roles["t1"]["image_set_id"], 3)
        self.assertEqual(bison_roles["flair"]["image_set_id"], 4)

        # BISON without FLAIR in exam leaves optional flair=None
        no_flair = [s for s in synthetic_series if s["image_set_id"] != 4]
        bison_no_flair = ge_db.auto_assign_roles(bison, no_flair)
        self.assertEqual(bison_no_flair["t1"]["image_set_id"], 3)
        self.assertIsNone(bison_no_flair["flair"])

        # N4 single primary skips derived QSM and phase
        n4 = mmod.load_manifest("n4")
        n4_roles = ge_db.auto_assign_roles(n4, synthetic_series, preferred_series_ids=[3])
        self.assertEqual(n4_roles["mr_volume"]["image_set_id"], 3)


if __name__ == "__main__":
    unittest.main()
