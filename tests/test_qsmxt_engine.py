#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Unit tests for QSMxT GE Real/Imaginary and combined SWAN series support."""

import json
import os
import shutil
import sys
import tempfile
import unittest
from unittest import mock

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)

from ge_dataapps import ge_db, manifest as mmod
from ge_dataapps.engines import qsmxt as qsmxt_engine


class _FakeTag(object):
    def __init__(self, value):
        self.value = value


class _FakeDataset(object):
    def __init__(self, image_type=None, ge_code=None, study_uid="1.2.3.4"):
        self.ImageType = image_type or ["ORIGINAL", "PRIMARY", "OTHER"]
        self._ge = _FakeTag(ge_code) if ge_code is not None else None
        self.StudyInstanceUID = study_uid
        self.FrameOfReferenceUID = "1.2.3.4.5"
        self.StudyDate = "20250604"
        self.StudyTime = "170656"

    def get(self, key, default=None):
        if key == (0x0043, 0x102F) and self._ge is not None:
            return self._ge
        return default


class TestQsmxtRealImagSupport(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="test_qsmxt_ri_")

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_classify_ge_private_tag_0043_102f_single_and_combined(self):
        # Single-series GE SWAN containing interleaved Mag(0), Real(2), Imag(3)
        pool = os.path.join(self.tmp, "swan_pool")
        os.makedirs(pool)
        paths = []
        codes = {}
        for idx, code in enumerate([0, 2, 3, 0, 2, 3], 1):
            fp = os.path.join(pool, "i{0:04d}.MRDC.{0}".format(idx))
            with open(fp, "wb") as fh:
                fh.write(b"DICM")
            paths.append(fp)
            codes[fp] = code

        def _fake_dcmread(path, stop_before_pixels=True):
            return _FakeDataset(image_type=["ORIGINAL", "PRIMARY", "OTHER"], ge_code=codes[path])

        with mock.patch.object(ge_db, "pydicom") as fake_pd:
            fake_pd.dcmread.side_effect = _fake_dcmread
            comps = ge_db._detect_series_components(paths)
            self.assertEqual(comps, ["imaginary", "magnitude", "real"])
            role = ge_db._classify_series_role(
                "ORIGINAL\\PRIMARY\\OTHER", "QSM Ax SWAN", sample_dicom_paths=paths
            )
            self.assertEqual(role, "complex")

            # Real-only series
            real_paths = [p for p in paths if codes[p] == 2]
            self.assertEqual(
                ge_db._classify_series_role("ORIGINAL\\PRIMARY\\OTHER", "SWAN", sample_dicom_paths=real_paths),
                "real",
            )
            # Imaginary-only series
            imag_paths = [p for p in paths if codes[p] == 3]
            self.assertEqual(
                ge_db._classify_series_role("ORIGINAL\\PRIMARY\\OTHER", "SWAN", sample_dicom_paths=imag_paths),
                "imaginary",
            )

    def test_classify_nifti_part_from_dcm2niix_sidecar_and_filename(self):
        self.assertEqual(
            qsmxt_engine._classify_nifti_part(
                "swan_e1_real.nii",
                {"ImageType": ["ORIGINAL", "PRIMARY", "OTHER", "REAL"]},
            ),
            "real",
        )
        self.assertEqual(
            qsmxt_engine._classify_nifti_part(
                "swan_e1_imaginary.nii",
                {"ImageType": ["ORIGINAL", "PRIMARY", "OTHER", "IMAGINARY"]},
            ),
            "imag",
        )
        self.assertEqual(
            qsmxt_engine._classify_nifti_part(
                "swan_e1.nii",
                {"ImageType": ["ORIGINAL", "PRIMARY", "OTHER", "MAGNITUDE"]},
            ),
            "mag",
        )
        self.assertEqual(
            qsmxt_engine._classify_nifti_part("series_e1_ph.nii", {"ImageType": ["ORIGINAL", "PRIMARY", "OTHER"]}),
            "phase",
        )
        self.assertEqual(
            qsmxt_engine._classify_nifti_part("series.nii", {}, fallback_role="imaginary"),
            "imag",
        )

    def test_pair_echoes_matches_by_echo_number(self):
        reals = [
            (2, 0.008, "r2.nii", "r2.json", {}),
            (1, 0.004, "r1.nii", "r1.json", {}),
            (3, 0.012, "r3.nii", "r3.json", {}),
        ]
        imags = [
            (3, 0.012, "i3.nii", "i3.json", {}),
            (1, 0.004, "i1.nii", "i1.json", {}),
        ]
        paired = qsmxt_engine._pair_echoes(reals, imags)
        self.assertEqual([(a[0], b[0]) for a, b in paired], [(1, 1), (3, 3)])

    def test_run_combined_ge_swan_writes_bids_real_imag(self):
        # Create dummy DICOM files for a single combined GE SWAN series
        src_dir = os.path.join(self.tmp, "pool_s9")
        os.makedirs(src_dir)
        src_files = []
        for i in range(1, 4):
            fp = os.path.join(src_dir, "i{0}.MRDC.{0}".format(i))
            with open(fp, "wb") as fh:
                fh.write(b"DICM")
            src_files.append(fp)

        series_info = {
            "image_set_id": 9,
            "exam_id": 2,
            "patient_id": 2,
            "dcm_series_id": "5",
            "series_description": "QSM Ax SWAN",
            "role": "complex",
            "pool_dir": src_dir,
        }
        exam_info = {"exam_id": 2, "dcm_exam_id": "6376", "patient_name": "biorepo_test"}
        manifest = mmod.load_manifest("qsmxt")

        observed = {}

        def _fake_dcm2niix(dcm2niix_bin, dicom_dir, out_dir, prefix, log_cb=None):
            os.makedirs(out_dir, exist_ok=True)
            out = []
            for e, te in ((1, 0.003812), (2, 0.008076)):
                for suffix, it_tok in (("", "MAGNITUDE"), ("_real", "REAL"), ("_imaginary", "IMAGINARY")):
                    nii = os.path.join(out_dir, "{0}_e{1}{2}.nii".format(prefix, e, suffix))
                    js = nii[:-4] + ".json"
                    meta = {
                        "EchoNumber": e,
                        "EchoTime": te,
                        "Manufacturer": "GE",
                        "ImageType": ["ORIGINAL", "PRIMARY", "OTHER", it_tok],
                    }
                    with open(nii, "wb") as fh:
                        fh.write(b"NII")
                    with open(js, "w", encoding="utf-8") as fh:
                        json.dump(meta, fh)
                    out.append((e, te, nii, js, meta))
            return out

        class _FakeProc(object):
            def __init__(self, cmd):
                bids_dir = cmd[2]
                out_dir = cmd[3]
                anat = os.path.join(bids_dir, "sub-01", "anat")
                observed["bids_files"] = sorted(os.listdir(anat))
                with open(os.path.join(anat, "sub-01_echo-1_part-real_MEGRE.json"), "r", encoding="utf-8") as fh:
                    observed["real_json"] = json.load(fh)
                exp_dir = os.path.join(out_dir, "derivatives", "qsmxt", "sub-01", "extra_files", "chimap_dicom")
                os.makedirs(exp_dir, exist_ok=True)
                with open(os.path.join(exp_dir, "slice_0001.dcm"), "wb") as fh:
                    fh.write(b"OUT_DCM")
                self.stdout = mock.MagicMock()
                self.stdout.readline.side_effect = ["Dipole inversion complete\n", ""]

            def wait(self):
                return 0

        with mock.patch.object(mmod, "find_asset_path", return_value="/usr/local/bin/fake"), \
             mock.patch.object(ge_db, "get_series_dicom_files", return_value=src_files), \
             mock.patch.object(qsmxt_engine, "_run_dcm2niix", side_effect=_fake_dcm2niix), \
             mock.patch.object(qsmxt_engine.pydicom, "dcmread", return_value=_FakeDataset()), \
             mock.patch.object(qsmxt_engine.subprocess, "Popen", side_effect=lambda cmd, **kw: _FakeProc(cmd)), \
             mock.patch.object(qsmxt_engine, "_prepare_dicoms_for_ge_db", return_value=("1.2.3.900", ["out.dcm"])), \
             mock.patch.object(ge_db, "list_series", return_value=[{"dcm_series_id": "5", "series_uid": "1.2.3.900"}]), \
             mock.patch.object(ge_db, "install_dicom_dir", return_value={"installed_count": 1, "method": "sdcopen"}):
            res = qsmxt_engine.run(
                manifest=manifest,
                exam_info=exam_info,
                role_series_map={"magnitude": series_info, "phase": None, "real": None, "imaginary": None},
                resolved_options={"pipeline": "qsmxt-defaults", "qsm_algorithm": "rts", "fft_padding": "true", "export_swi": "false"},
            )

        self.assertEqual(res["app_id"], "qsmxt")
        self.assertEqual(
            observed["bids_files"],
            [
                "sub-01_echo-1_part-imag_MEGRE.json",
                "sub-01_echo-1_part-imag_MEGRE.nii",
                "sub-01_echo-1_part-real_MEGRE.json",
                "sub-01_echo-1_part-real_MEGRE.nii",
                "sub-01_echo-2_part-imag_MEGRE.json",
                "sub-01_echo-2_part-imag_MEGRE.nii",
                "sub-01_echo-2_part-real_MEGRE.json",
                "sub-01_echo-2_part-real_MEGRE.nii",
            ],
        )
        self.assertIn("REAL", observed["real_json"]["ImageType"])
        self.assertEqual(observed["real_json"]["StudyInstanceUID"], "1.2.3.4")


if __name__ == "__main__":
    unittest.main()
