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

try:
    from ge_dataapps.engines import qsmxt as qsmxt_engine

    HAS_QSMXT_DEPS = True
except ImportError:
    qsmxt_engine = None
    HAS_QSMXT_DEPS = False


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


@unittest.skipUnless(HAS_QSMXT_DEPS, "numpy/pydicom required")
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
                work_dir = os.path.dirname(bids_dir)
                dicoms_root = os.path.join(work_dir, "dicoms")
                observed["dicoms_remaining"] = os.listdir(dicoms_root) if os.path.isdir(dicoms_root) else []
                source_ref_dir = cmd[cmd.index("--source-dicom") + 1]
                observed["source_ref_files"] = sorted(os.listdir(source_ref_dir)) if os.path.isdir(source_ref_dir) else []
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
                role_series_map={"complex": series_info, "magnitude": None, "phase": None, "real": None, "imaginary": None},
                resolved_options={"pipeline": "qsmxt-defaults", "qsm_algorithm": "rts", "fft_padding": "true", "export_swi": "false"},
            )

        self.assertEqual(res["app_id"], "qsmxt")
        self.assertEqual(observed["dicoms_remaining"], [])
        self.assertEqual(observed["source_ref_files"], ["ref_00001.dcm"])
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

    def test_classify_exported_output_and_cli_flags_for_swi_t2star_r2star(self):
        self.assertEqual(qsmxt_engine._classify_exported_output("sub-01_Chimap_dicoms"), "chimap")
        self.assertEqual(qsmxt_engine._classify_exported_output("sub-01_swi_dicoms"), "swi")
        self.assertEqual(qsmxt_engine._classify_exported_output("sub-01_minIP_dicoms"), "minip")
        self.assertEqual(qsmxt_engine._classify_exported_output("sub-01_T2starmap_dicoms"), "t2starmap")
        self.assertEqual(qsmxt_engine._classify_exported_output("sub-01_R2starmap_dicoms"), "r2starmap")

        src_dir = os.path.join(self.tmp, "pool_s11")
        os.makedirs(src_dir)
        src_files = [os.path.join(src_dir, "i1.MRDC.1")]
        with open(src_files[0], "wb") as fh:
            fh.write(b"DICM")

        series_info = {
            "image_set_id": 11,
            "exam_id": 3,
            "patient_id": 3,
            "dcm_series_id": "3",
            "series_description": "Brain Ax QSM_8echo_SWAN_3D",
            "role": "complex",
            "pool_dir": src_dir,
        }
        exam_info = {"exam_id": 3, "dcm_exam_id": "8335", "patient_name": "Test scan^DBS"}
        manifest = mmod.load_manifest("qsmxt")
        observed = {"cmds": [], "prep_calls": []}

        def _fake_dcm2niix(dcm2niix_bin, dicom_dir, out_dir, prefix, log_cb=None):
            os.makedirs(out_dir, exist_ok=True)
            out = []
            for e, te in ((1, 0.004), (2, 0.008)):
                for suffix, it_tok in (("_real", "REAL"), ("_imaginary", "IMAGINARY")):
                    nii = os.path.join(out_dir, "{0}_e{1}{2}.nii".format(prefix, e, suffix))
                    js = nii[:-4] + ".json"
                    meta = {"EchoNumber": e, "EchoTime": te, "ImageType": ["ORIGINAL", "PRIMARY", it_tok]}
                    with open(nii, "wb") as fh:
                        fh.write(b"NII")
                    with open(js, "w", encoding="utf-8") as fh:
                        json.dump(meta, fh)
                    out.append((e, te, nii, js, meta))
            return out

        class _FakeProc(object):
            def __init__(self, cmd):
                observed["cmds"].append(list(cmd))
                out_dir = cmd[3]
                extra = os.path.join(out_dir, "derivatives", "qsmxt", "sub-01", "extra_files")
                for sub in ("sub-01_Chimap_dicoms", "sub-01_swi_dicoms", "sub-01_minIP_dicoms", "sub-01_T2starmap_dicoms"):
                    d = os.path.join(extra, sub)
                    os.makedirs(d, exist_ok=True)
                    with open(os.path.join(d, "slice_0001.dcm"), "wb") as fh:
                        fh.write(b"OUT")
                self.stdout = mock.MagicMock()
                self.stdout.readline.side_effect = ["SWI complete\n", "T2* and R2* complete\n", ""]

            def wait(self):
                return 0

        def _fake_prepare(dcms, ge_dir, ref_ds, snum, desc, log_cb=None, output_kind=None, source_nifti_path=None):
            observed["prep_calls"].append((output_kind, snum, desc))
            return ("1.2.3.{0}".format(snum), ["out.dcm"])

        with mock.patch.object(mmod, "find_asset_path", return_value="/usr/local/bin/fake"), \
             mock.patch.object(ge_db, "get_series_dicom_files", return_value=src_files), \
             mock.patch.object(qsmxt_engine, "_run_dcm2niix", side_effect=_fake_dcm2niix), \
             mock.patch.object(qsmxt_engine.pydicom, "dcmread", return_value=_FakeDataset()), \
             mock.patch.object(qsmxt_engine.subprocess, "Popen", side_effect=lambda cmd, **kw: _FakeProc(cmd)), \
             mock.patch.object(qsmxt_engine, "_prepare_dicoms_for_ge_db", side_effect=_fake_prepare), \
             mock.patch.object(ge_db, "list_series", return_value=[{"dcm_series_id": "3", "series_uid": "1.2.3.3"}]), \
             mock.patch.object(ge_db, "install_dicom_dir", return_value={"installed_count": 1, "method": "sdcopen"}):
            res = qsmxt_engine.run(
                manifest=manifest,
                exam_info=exam_info,
                role_series_map={"magnitude": series_info, "phase": None, "real": None, "imaginary": None},
                resolved_options={
                    "pipeline": "qsmxt-defaults",
                    "qsm_algorithm": "star",
                    "fft_padding": "true",
                    "export_swi": "true",
                    "export_t2star": "true",
                    "export_r2star": "false",
                },
            )

        cmd = observed["cmds"][0]
        self.assertIn("--do-swi", cmd)
        self.assertIn("--do-t2starmap", cmd)
        self.assertNotIn("--do-r2starmap", cmd)
        self.assertIn("--qsm-algorithm", cmd)
        self.assertEqual(cmd[cmd.index("--qsm-algorithm") + 1], "star")
        self.assertEqual(cmd[cmd.index("--dicom-outputs") + 1], "chimap,swi,minip,t2starmap")
        self.assertEqual([c[0] for c in observed["prep_calls"]], ["chimap", "swi", "minip", "t2starmap"])
        self.assertEqual([c[1] for c in observed["prep_calls"]], [500, 501, 502, 503])
        self.assertTrue(observed["prep_calls"][0][2].startswith("QSMxT QSM STAR ppb"))
        self.assertTrue(observed["prep_calls"][1][2].startswith("QSMxT SWI ("))
        self.assertTrue(observed["prep_calls"][2][2].startswith("QSMxT SWI minIP ("))
        self.assertTrue(observed["prep_calls"][3][2].startswith("QSMxT T2* ms ("))
        self.assertEqual(len(res["imported_series"]), 4)

    def test_prepare_dicoms_preserves_t2star_and_swi_units_without_ppb_corruption(self):
        import numpy as np
        import pydicom
        from pydicom.dataset import Dataset, FileDataset, FileMetaDataset
        from pydicom.uid import ExplicitVRLittleEndian, MRImageStorage, generate_uid

        def _make_dcm(path, arr_u16, slope, intercept):
            fm = FileMetaDataset()
            fm.MediaStorageSOPClassUID = MRImageStorage
            fm.MediaStorageSOPInstanceUID = generate_uid()
            fm.TransferSyntaxUID = ExplicitVRLittleEndian
            fm.ImplementationClassUID = pydicom.uid.PYDICOM_IMPLEMENTATION_UID
            ds = FileDataset(path, {}, file_meta=fm, preamble=b"\x00" * 128)
            ds.SOPClassUID = MRImageStorage
            ds.SOPInstanceUID = fm.MediaStorageSOPInstanceUID
            ds.Modality = "MR"
            ds.Rows, ds.Columns = arr_u16.shape
            ds.SamplesPerPixel = 1
            ds.PhotometricInterpretation = "MONOCHROME2"
            ds.BitsAllocated = 16
            ds.BitsStored = 16
            ds.HighBit = 15
            ds.PixelRepresentation = 0
            ds.RescaleSlope = str(slope)
            ds.RescaleIntercept = str(intercept)
            ds.PixelData = arr_u16.tobytes()
            ds.is_little_endian = True
            ds.is_implicit_VR = False
            ds.save_as(path, write_like_original=False)

        ref_ds = _FakeDataset()
        # T2* in seconds (0.045 s = 45.0 ms)
        t2_in = os.path.join(self.tmp, "t2_in.dcm")
        _make_dcm(t2_in, np.array([[0, 45000], [20000, 65000]], dtype=np.uint16), slope=1e-6, intercept=0.0)
        _, t2_out = qsmxt_engine._prepare_dicoms_for_ge_db(
            [t2_in], os.path.join(self.tmp, "t2_out"), ref_ds, 903, "QSMxT T2* ms (SWAN)", output_kind="t2starmap"
        )
        ds_t2 = pydicom.dcmread(t2_out[0])
        self.assertEqual(ds_t2.RescaleType, "MS")
        self.assertEqual(float(ds_t2.RescaleSlope), 0.1)
        self.assertEqual(float(ds_t2.RescaleIntercept), 0.0)
        self.assertEqual(ds_t2.BitsStored, 12)
        rescaled_t2 = ds_t2.pixel_array.astype(np.float64) * float(ds_t2.RescaleSlope) + float(ds_t2.RescaleIntercept)
        self.assertAlmostEqual(rescaled_t2[0, 1], 45.0, places=1)
        self.assertAlmostEqual(rescaled_t2[1, 0], 20.0, places=1)

        # SWI in [0, 0.8] arbitrary units -> 12-bit unsigned without ppb offset
        swi_in = os.path.join(self.tmp, "swi_in.dcm")
        _make_dcm(swi_in, np.array([[0, 32768], [16384, 65535]], dtype=np.uint16), slope=1e-5, intercept=0.0)
        _, swi_out = qsmxt_engine._prepare_dicoms_for_ge_db(
            [swi_in], os.path.join(self.tmp, "swi_out"), ref_ds, 901, "QSMxT SWI (SWAN)", output_kind="swi"
        )
        ds_swi = pydicom.dcmread(swi_out[0])
        self.assertEqual(ds_swi.RescaleType, "US")
        self.assertEqual(float(ds_swi.RescaleIntercept), 0.0)
        self.assertEqual(ds_swi.BitsStored, 12)
        self.assertEqual(int(ds_swi.pixel_array.max()), 4095)
        self.assertGreater(int(ds_swi.WindowWidth), 0)

        # T2* from unquantized float32 NIfTI when upstream DICOM was crushed to zeros by 1e5 s outlier
        import struct
        nii_path = os.path.join(self.tmp, "sub-01_T2starmap.nii")
        vol = np.array([[[0.048, 0.032], [0.065, 144000.0]]], dtype=np.float32)  # shape (1, 2, 2) -> Wait: (nx=2, ny=2, nz=1)
        vol = np.zeros((2, 2, 1), dtype=np.float32)
        vol[0, 0, 0] = 0.048
        vol[1, 0, 0] = 0.032
        vol[0, 1, 0] = 0.065
        vol[1, 1, 0] = 144000.0
        hdr = bytearray(348)
        struct.pack_into("<i", hdr, 0, 348)
        struct.pack_into("<8h", hdr, 40, 3, 2, 2, 1, 1, 1, 1, 1)
        struct.pack_into("<hh", hdr, 70, 16, 32)
        struct.pack_into("<8f", hdr, 76, 1.0, 1.0, 1.0, 1.0, 1.0, 1.0, 1.0, 1.0)
        struct.pack_into("<f", hdr, 108, 352.0)
        struct.pack_into("<f", hdr, 112, 1.0)
        struct.pack_into("<hh", hdr, 252, 0, 1)
        # Identity RAS affine: ras = [i, j, k]
        struct.pack_into("<4f", hdr, 280, 1.0, 0.0, 0.0, 0.0)
        struct.pack_into("<4f", hdr, 296, 0.0, 1.0, 0.0, 0.0)
        struct.pack_into("<4f", hdr, 312, 0.0, 0.0, 1.0, 0.0)
        hdr[344:348] = b"n+1\x00"
        with open(nii_path, "wb") as fh:
            fh.write(hdr)
            fh.write(b"\x00\x00\x00\x00")
            fh.write(vol.tobytes(order="F"))

        t2_crushed = os.path.join(self.tmp, "t2_crushed.dcm")
        _make_dcm(t2_crushed, np.array([[0, 0], [0, 65535]], dtype=np.uint16), slope=2.2, intercept=0.0)
        ds_c = pydicom.dcmread(t2_crushed)
        ds_c.ImagePositionPatient = ["0.0", "0.0", "0.0"]
        ds_c.ImageOrientationPatient = ["-1.0", "0.0", "0.0", "0.0", "-1.0", "0.0"]
        ds_c.PixelSpacing = ["1.0", "1.0"]
        ds_c.save_as(t2_crushed, write_like_original=False)

        _, t2_fixed = qsmxt_engine._prepare_dicoms_for_ge_db(
            [t2_crushed],
            os.path.join(self.tmp, "t2_fixed_out"),
            ref_ds,
            906,
            "QSMxT T2* ms (SWAN)",
            output_kind="t2starmap",
            source_nifti_path=nii_path,
        )
        ds_f = pydicom.dcmread(t2_fixed[0])
        res_f = ds_f.pixel_array.astype(np.float64) * float(ds_f.RescaleSlope) + float(ds_f.RescaleIntercept)
        self.assertAlmostEqual(res_f[0, 0], 48.0, places=1)
        self.assertAlmostEqual(res_f[0, 1], 32.0, places=1)
        self.assertAlmostEqual(res_f[1, 0], 65.0, places=1)
        self.assertAlmostEqual(res_f[1, 1], 409.5, places=1)

    def test_prepare_dicoms_aligns_ap_flip_and_prevents_t2star_double_flip(self):
        import struct
        import numpy as np
        import pydicom
        from pydicom.dataset import FileDataset, FileMetaDataset
        from pydicom.uid import ExplicitVRLittleEndian, MRImageStorage, generate_uid

        def _make_geom_dcm(path, arr_u16, slope, intercept, iop, ipp, ps):
            fm = FileMetaDataset()
            fm.MediaStorageSOPClassUID = MRImageStorage
            fm.MediaStorageSOPInstanceUID = generate_uid()
            fm.TransferSyntaxUID = ExplicitVRLittleEndian
            fm.ImplementationClassUID = pydicom.uid.PYDICOM_IMPLEMENTATION_UID
            ds = FileDataset(path, {}, file_meta=fm, preamble=b"\x00" * 128)
            ds.SOPClassUID = MRImageStorage
            ds.SOPInstanceUID = fm.MediaStorageSOPInstanceUID
            ds.Modality = "MR"
            ds.Rows, ds.Columns = arr_u16.shape
            ds.SamplesPerPixel = 1
            ds.PhotometricInterpretation = "MONOCHROME2"
            ds.BitsAllocated = 16
            ds.BitsStored = 16
            ds.HighBit = 15
            ds.PixelRepresentation = 0
            ds.RescaleSlope = str(slope)
            ds.RescaleIntercept = str(intercept)
            ds.ImageOrientationPatient = [str(x) for x in iop]
            ds.ImagePositionPatient = [str(x) for x in ipp]
            ds.PixelSpacing = [str(x) for x in ps]
            ds.PixelData = arr_u16.tobytes()
            ds.is_little_endian = True
            ds.is_implicit_VR = False
            ds.save_as(path, write_like_original=False)

        ref_ds = _FakeDataset()
        ref_ds.ImageOrientationPatient = ["1.0", "0.0", "0.0", "0.0", "1.0", "0.0"]
        ref_ds.PatientPosition = "HFS"

        # 1) Upstream QSM chi map emitted with RAS-axial 180-deg flip IOP=[-1,0,0,0,-1,0]
        # Asymmetric 3x4 array with unequal spacing (row_sp=0.8, col_sp=1.2)
        chi_ppm = np.array([
            [0.010, 0.020, 0.030, 0.040],
            [0.050, 0.060, 0.070, 0.080],
            [0.090, 0.100, 0.110, 0.120],
        ], dtype=np.float64)
        u16_in = np.rint(chi_ppm * 10000.0).astype(np.uint16)
        chi_in = os.path.join(self.tmp, "chi_flipped.dcm")
        iop_in = [-1.0, 0.0, 0.0, 0.0, -1.0, 0.0]
        ipp_in = [10.0, 20.0, 30.0]
        ps_in = [0.8, 1.2]
        _make_geom_dcm(chi_in, u16_in, slope=1e-4, intercept=0.0, iop=iop_in, ipp=ipp_in, ps=ps_in)

        _, chi_out = qsmxt_engine._prepare_dicoms_for_ge_db(
            [chi_in], os.path.join(self.tmp, "chi_aligned"), ref_ds, 500, "QSMxT QSM RTS ppb", output_kind="chimap"
        )
        ds_chi = pydicom.dcmread(chi_out[0])
        self.assertEqual(ds_chi.PatientPosition, "HFS")
        iop_out = np.array([float(x) for x in ds_chi.ImageOrientationPatient])
        ipp_out = np.array([float(x) for x in ds_chi.ImagePositionPatient])
        ps_out = [float(x) for x in ds_chi.PixelSpacing]
        self.assertTrue(np.allclose(iop_out, [1.0, 0.0, 0.0, 0.0, 1.0, 0.0], atol=1e-5))
        # Physical position of every pixel must carry the exact same susceptibility value
        ppb_out = ds_chi.pixel_array.astype(np.float64) * float(ds_chi.RescaleSlope) + float(ds_chi.RescaleIntercept)
        for r in range(3):
            for c in range(4):
                # 180-deg flip maps (r, c) -> (2-r, 3-c)
                self.assertAlmostEqual(ppb_out[2 - r, 3 - c], chi_ppm[r, c] * 1000.0, places=1)
                p_old = np.array(ipp_in) + c * ps_in[1] * np.array(iop_in[:3]) + r * ps_in[0] * np.array(iop_in[3:])
                p_new = ipp_out + (3 - c) * ps_out[1] * iop_out[:3] + (2 - r) * ps_out[0] * iop_out[3:]
                self.assertTrue(np.allclose(p_old, p_new, atol=1e-4))

        # 2) T2* float32 NIfTI resampling + alignment must NOT double-flip!
        # Identity RAS affine: RAS = [i, j, k] -> LPS = [-i, -j, k]
        nii_path = os.path.join(self.tmp, "t2_asym.nii")
        vol = np.zeros((3, 2, 1), dtype=np.float32)  # (nx=3, ny=2, nz=1)
        vol[0, 0, 0] = 0.025  # LPS (0, 0, 0)
        vol[1, 0, 0] = 0.045  # LPS (-1, 0, 0)
        vol[2, 0, 0] = 0.065  # LPS (-2, 0, 0)
        vol[0, 1, 0] = 0.085  # LPS (0, -1, 0)
        vol[1, 1, 0] = 0.105  # LPS (-1, -1, 0)
        vol[2, 1, 0] = 0.125  # LPS (-2, -1, 0)
        hdr = bytearray(348)
        struct.pack_into("<i", hdr, 0, 348)
        struct.pack_into("<8h", hdr, 40, 3, 3, 2, 1, 1, 1, 1, 1)
        struct.pack_into("<hh", hdr, 70, 16, 32)
        struct.pack_into("<8f", hdr, 76, 1.0, 1.0, 1.0, 1.0, 1.0, 1.0, 1.0, 1.0)
        struct.pack_into("<f", hdr, 108, 352.0)
        struct.pack_into("<f", hdr, 112, 1.0)
        struct.pack_into("<hh", hdr, 252, 0, 1)
        struct.pack_into("<4f", hdr, 280, 1.0, 0.0, 0.0, 0.0)
        struct.pack_into("<4f", hdr, 296, 0.0, 1.0, 0.0, 0.0)
        struct.pack_into("<4f", hdr, 312, 0.0, 0.0, 1.0, 0.0)
        hdr[344:348] = b"n+1\x00"
        with open(nii_path, "wb") as fh:
            fh.write(hdr + b"\x00\x00\x00\x00" + vol.tobytes(order="F"))

        t2_in = os.path.join(self.tmp, "t2_flipped.dcm")
        _make_geom_dcm(t2_in, np.zeros((2, 3), dtype=np.uint16), 1.0, 0.0, [-1, 0, 0, 0, -1, 0], [0, 0, 0], [1, 1])
        _, t2_out = qsmxt_engine._prepare_dicoms_for_ge_db(
            [t2_in], os.path.join(self.tmp, "t2_aligned"), ref_ds, 501, "QSMxT T2* ms",
            output_kind="t2starmap", source_nifti_path=nii_path,
        )
        ds_t2 = pydicom.dcmread(t2_out[0])
        iop_t2 = np.array([float(x) for x in ds_t2.ImageOrientationPatient])
        ipp_t2 = np.array([float(x) for x in ds_t2.ImagePositionPatient])
        self.assertTrue(np.allclose(iop_t2, [1.0, 0.0, 0.0, 0.0, 1.0, 0.0], atol=1e-5))
        self.assertTrue(np.allclose(ipp_t2, [-2.0, -1.0, 0.0], atol=1e-5))
        ms_t2 = ds_t2.pixel_array.astype(np.float64) * float(ds_t2.RescaleSlope) + float(ds_t2.RescaleIntercept)
        # Pixel (r=0, c=0) is at LPS (-2, -1, 0) -> vol[2, 1, 0] = 125.0 ms
        # Pixel (r=1, c=2) is at LPS (0, 0, 0) -> vol[0, 0, 0] = 25.0 ms
        self.assertAlmostEqual(ms_t2[0, 0], 125.0, places=1)
        self.assertAlmostEqual(ms_t2[0, 2], 85.0, places=1)
        self.assertAlmostEqual(ms_t2[1, 0], 65.0, places=1)
        self.assertAlmostEqual(ms_t2[1, 2], 25.0, places=1)


if __name__ == "__main__":
    unittest.main()
