#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Unit tests for GE pathExtract lookup, read-only copy isolation, and .sdcopen hot-folder import."""

import glob
import os
import shutil
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)

from ge_dataapps import ge_db


class TestGeDb(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="test_ge_db_")

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_parse_pathextract_output_files_and_dirs(self):
        pool_root = os.path.join(self.tmp, "sdc_image_pool")
        series_dir = os.path.join(pool_root, "images", "p1", "e1", "s1")
        os.makedirs(series_dir)
        f1 = os.path.join(series_dir, "i1.MRDC.1")
        f2 = os.path.join(series_dir, "i2.MRDC.2")
        for fp in (f1, f2):
            with open(fp, "wb") as fh:
                fh.write(b"DICM")

        # Per-file output matching GE MR31.0 pathExtract stdout
        stdout_files = (
            "Using log name = default, logging to /export/home/sdc/nuevo/logfiles/terra.log\n"
            "SERIES PATH \n"
            + f2 + "\n"
            + f1 + "\n"
            + "/some/other/path/outside_pool.dcm\n"
        )
        parsed = ge_db._parse_pathextract_output(stdout_files, pool_root=pool_root)
        self.assertEqual(parsed, [f2, f1])

        # Directory-line output
        parsed_dir = ge_db._parse_pathextract_output("SERIES PATH\n" + series_dir + "\n", pool_root=pool_root)
        self.assertEqual(parsed_dir, [f1, f2])

    def test_get_series_dicom_files_prefers_pathextract(self):
        pool_dir = os.path.join(self.tmp, "pool_s1")
        pe_dir = os.path.join(self.tmp, "pe_s1")
        os.makedirs(pool_dir)
        os.makedirs(pe_dir)
        pool_f = os.path.join(pool_dir, "i1.MRDC.1")
        pe_f1 = os.path.join(pe_dir, "i1.MRDC.2")
        pe_f2 = os.path.join(pe_dir, "i2.MRDC.1")
        for fp in (pool_f, pe_f1, pe_f2):
            with open(fp, "wb") as fh:
                fh.write(b"DICM")

        series_info = {
            "patient_id": 1,
            "exam_id": 1,
            "image_set_id": 1,
            "dcm_exam_id": "1",
            "dcm_series_id": "5",
            "pool_dir": pool_dir,
        }

        with mock.patch.object(ge_db, "extract_series_paths_via_pathextract", return_value=[pe_f1, pe_f2]) as mocked:
            files = ge_db.get_series_dicom_files(series_info)
            mocked.assert_called_once_with("1", "5")
            # Sorted numerically by suffix (.1 then .2)
            self.assertEqual(files, [pe_f2, pe_f1])

        # Fallback to pool_dir when pathExtract returns empty
        with mock.patch.object(ge_db, "extract_series_paths_via_pathextract", return_value=[]):
            files = ge_db.get_series_dicom_files(series_info)
            self.assertEqual(files, [pool_f])

    def test_sdcopen_hot_folder_import_success(self):
        src_dir = os.path.join(self.tmp, "out_dicoms")
        import_dir = os.path.join(self.tmp, "import")
        os.makedirs(src_dir)
        os.makedirs(import_dir)
        for i in range(3):
            with open(os.path.join(src_dir, "IM_{0:04d}.dcm".format(i + 1)), "wb") as fh:
                fh.write(b"DICM_DATA")

        seen_files = []

        def _fake_image_importer():
            deadline = time.time() + 5.0
            while time.time() < deadline:
                hits = glob.glob(os.path.join(import_dir, "*.sdcopen"))
                if hits:
                    d = hits[0]
                    seen_files.extend(sorted(os.listdir(d)))
                    shutil.rmtree(d)
                    return
                time.sleep(0.05)

        t = threading.Thread(target=_fake_image_importer)
        t.start()
        try:
            res = ge_db.install_dicom_dir(
                src_dir,
                import_mode="sdcopen",
                import_dir=import_dir,
                sdcopen_timeout=5.0,
            )
        finally:
            t.join(timeout=5.0)

        self.assertEqual(res["method"], "sdcopen")
        self.assertEqual(res["installed_count"], 3)
        self.assertEqual(seen_files, ["IM_0001.dcm", "IM_0002.dcm", "IM_0003.dcm"])
        # Source staging dir still intact; import_dir clean
        self.assertEqual(os.listdir(import_dir), [])

    def test_sdcopen_auto_falls_back_to_dbexpress_and_cleans_up(self):
        src_dir = os.path.join(self.tmp, "out_dicoms")
        import_dir = os.path.join(self.tmp, "import")
        os.makedirs(src_dir)
        os.makedirs(import_dir)
        with open(os.path.join(src_dir, "IM_00001.dcm"), "wb") as fh:
            fh.write(b"DICM_DATA")

        with mock.patch.object(
            ge_db,
            "_install_via_dbexpress",
            return_value={"method": "dbexpress", "installed_count": 1, "output": "ok"},
        ) as mocked_dbx:
            res = ge_db.install_dicom_dir(
                src_dir,
                import_mode="auto",
                import_dir=import_dir,
                sdcopen_timeout=0.3,
            )
            mocked_dbx.assert_called_once()
            self.assertEqual(res["method"], "dbexpress")
            # Untouched .sdcopen dir must be cleaned up on fallback
            self.assertEqual(os.listdir(import_dir), [])

    def test_no_symlinks_in_engines(self):
        engines_dir = os.path.join(REPO_ROOT, "ge_dataapps", "engines")
        for fn in os.listdir(engines_dir):
            if fn.endswith(".py"):
                with open(os.path.join(engines_dir, fn), "r", encoding="utf-8") as fh:
                    text = fh.read()
                self.assertNotIn("os.symlink", text, msg="Found os.symlink in " + fn)

    def test_allocate_series_numbers_handles_gaps_and_env_override(self):
        # Default base is 500
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("GE_DATAAPPS_SERIES_BASE", None)
            self.assertEqual(ge_db.default_series_base(), 500)
            # Single-number gap at 501: count=1 takes 501, count=2 skips to [503, 504]
            series = [{"dcm_series_id": "500"}, {"dcm_series_id": "502"}]
            self.assertEqual(ge_db.allocate_series_numbers(series, count=1), [501])
            self.assertEqual(ge_db.allocate_series_numbers(series, count=2), [503, 504])
            self.assertEqual(ge_db.next_series_number(series), 501)

        # Valid env override
        with mock.patch.dict(os.environ, {"GE_DATAAPPS_SERIES_BASE": "700"}):
            self.assertEqual(ge_db.default_series_base(), 700)
            self.assertEqual(ge_db.allocate_series_numbers([], count=3), [700, 701, 702])

        # Invalid / non-positive env override falls back to 500
        for bad in ("0", "-10", "notanumber", ""):
            with mock.patch.dict(os.environ, {"GE_DATAAPPS_SERIES_BASE": bad}):
                self.assertEqual(ge_db.default_series_base(), 500)

    def test_classify_series_role_derived_precedence(self):
        # Tumour Report masks vs QC summary (including when DB drops 4th ImageType token)
        self.assertEqual(
            ge_db._classify_series_role("DERIVED\\PRIMARY\\OTHER", "Tumour Report - Tumour Mask"),
            "segmentation",
        )
        self.assertEqual(
            ge_db._classify_series_role("DERIVED\\PRIMARY\\OTHER", "Tumour Report - Brain Mask"),
            "segmentation",
        )
        self.assertEqual(
            ge_db._classify_series_role("DERIVED\\PRIMARY\\OTHER", "Tumour Report - QC Summary"),
            "qc_report",
        )
        self.assertEqual(
            ge_db._classify_series_role("DERIVED\\SECONDARY\\OTHER\\QC_REPORT", "Tumour Report - Tumour Mask"),
            "qc_report",
        )
        self.assertEqual(
            ge_db._classify_series_role("DERIVED\\PRIMARY\\OTHER\\SEGMENTATION", "Tumour Report"),
            "segmentation",
        )

    def test_cli_series_lookup_prefers_dcm_series_id_over_image_set_id(self):
        from ge_dataapps import cli, manifest as mmod

        exams = [{"exam_id": 1, "dcm_exam_id": "100", "exam_uid": "1.2.3", "patient_name": "P"}]
        series = [
            {"image_set_id": 500, "dcm_series_id": "3", "series_description": "Input T1", "role": "t1w"},
            {"image_set_id": 12, "dcm_series_id": "500", "series_description": "Derived 500", "role": "derived"},
        ]
        m = mmod.load_manifest("probe")
        args = mock.MagicMock()
        args.selection_file = None
        args.exam = "1"
        args.series = "500"
        args.role = []
        args.complex_series = None
        args.mag_series = None
        args.phase_series = None
        args.real_series = None
        args.imag_series = None

        with mock.patch.object(ge_db, "list_exams", return_value=exams), \
             mock.patch.object(ge_db, "list_series", return_value=series):
            _, role_map = cli._resolve_exam_and_roles(m, args)
        self.assertEqual(role_map["series"]["image_set_id"], 12)
        self.assertEqual(role_map["series"]["dcm_series_id"], "500")

    def test_launch_gui_detection(self):
        from ge_dataapps import launch

        self.assertTrue(launch._is_gui_invocation([]))
        self.assertTrue(launch._is_gui_invocation(["--app", "qsmxt"]))
        self.assertTrue(launch._is_gui_invocation(["--app", "qsmxt", "/usr/tmp/sdc_selection"]))
        self.assertFalse(launch._is_gui_invocation(["--cli", "--app", "qsmxt"]))
        self.assertFalse(launch._is_gui_invocation(["--self-check", "qsmxt"]))
        self.assertFalse(launch._is_gui_invocation(["--list-apps"]))
        self.assertFalse(launch._is_gui_invocation(["--exam=3", "--app", "qsmxt"]))

    def test_auto_assign_roles_scopes_qsm_fastpath_to_qsmxt_only(self):
        manifest = {
            "id": "pc-flow",
            "inputs": {
                "roles": [
                    {"id": "phase", "required": True, "description_hints": ["phase"], "exclude_hints": ["mag", "mask"]},
                    {"id": "magnitude", "required": True, "description_hints": ["mag"], "exclude_hints": ["phase", "mask"]},
                    {"id": "mask", "required": False, "description_hints": ["mask"], "exclude_hints": ["phase", "mag"]},
                ]
            },
        }
        series = [
            {"image_set_id": "1", "series_description": "Ax Neck PC Flow Phase", "role": "phase"},
            {"image_set_id": "2", "series_description": "Ax Neck PC Flow Mag", "role": "magnitude"},
            {"image_set_id": "3", "series_description": "Ax Neck Carotid ROI Mask", "role": "magnitude"},
        ]
        assigned = ge_db.auto_assign_roles(manifest, series)
        self.assertEqual(assigned["phase"]["image_set_id"], "1")
        self.assertEqual(assigned["magnitude"]["image_set_id"], "2")
        self.assertEqual(assigned["mask"]["image_set_id"], "3")

    def test_list_series_detects_components_once_per_series(self):
        fake_rows = [[
            "10", "1", "2", "5", "1.2.3.5", "MR",
            "ORIGINAL\\PRIMARY\\OTHER", "QSM Ax SWAN", "120", "100",
        ]]
        with mock.patch.object(ge_db, "run_sql_rows", return_value=fake_rows), \
             mock.patch.object(ge_db, "_sample_pool_files", return_value=["/fake/s1.dcm", "/fake/s2.dcm"]), \
             mock.patch.object(ge_db, "_detect_series_components", return_value=["imaginary", "real"]) as mock_det:
            res = ge_db.list_series(1)
        mock_det.assert_called_once_with(["/fake/s1.dcm", "/fake/s2.dcm"])
        self.assertEqual(len(res), 1)
        self.assertEqual(res[0]["components"], ["imaginary", "real"])
        self.assertEqual(res[0]["role"], "complex")


if __name__ == "__main__":
    unittest.main()
