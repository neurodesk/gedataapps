#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Unit tests for the thin GE QIBA MSK wrapper delegating to the unified webapps `qiba-msk` CLI."""

import json
import os
import shutil
import sys
import tempfile
import unittest

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)

try:
    import numpy as np
    from pydicom.dataset import Dataset
    from ge_dataapps.engines import qiba_msk
    from ge_dataapps import nifti_dicom

    HAS_NUMPY_PYDICOM = True
except ImportError:
    np = None
    HAS_NUMPY_PYDICOM = False


def _make_slice_ds(ipp, iop, ps=(1.0, 1.0), rows=8, cols=8, inst=1):
    ds = Dataset()
    ds.ImagePositionPatient = [str(x) for x in ipp]
    ds.ImageOrientationPatient = [str(x) for x in iop]
    ds.PixelSpacing = [str(x) for x in ps]
    ds.Rows = rows
    ds.Columns = cols
    ds.InstanceNumber = inst
    return ds


@unittest.skipUnless(HAS_NUMPY_PYDICOM, "numpy/pydicom required")
class TestQibaMskEngine(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="test_qiba_msk_")

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_sagittal_slice_sort_uses_normal_projection(self):
        sag_iop = [0.0, 1.0, 0.0, 0.0, 0.0, -1.0]
        ds_a = _make_slice_ds([10.0, 0.0, 50.0], sag_iop, inst=3)
        ds_b = _make_slice_ds([5.0, 0.0, 50.0], sag_iop, inst=1)
        ds_c = _make_slice_ds([0.0, 0.0, 50.0], sag_iop, inst=2)
        ordered = sorted([ds_a, ds_b, ds_c], key=qiba_msk._slice_sort_coord)
        xs = [float(d.ImagePositionPatient[0]) for d in ordered]
        self.assertEqual(xs, [10.0, 5.0, 0.0])

    def test_nifti_roundtrip_preserves_4d_shape_and_ras_affine(self):
        sag_iop = [0.0, 1.0, 0.0, 0.0, 0.0, -1.0]
        dess_ds = [_make_slice_ds([10.0 - 2.0 * k, 0.0, 20.0], sag_iop, ps=(0.5, 0.5), rows=8, cols=6, inst=k + 1) for k in range(4)]
        aff_ras, zooms = qiba_msk._build_stack_ras_affine_and_zooms(dess_ds)
        self.assertTrue(np.allclose(zooms, (0.5, 0.5, 2.0), atol=1e-6))

        vol4d = np.arange(6 * 8 * 4 * 3, dtype=np.float32).reshape((6, 8, 4, 3))
        out_path = os.path.join(self.tmp, "t1rho_4d.nii")
        qiba_msk._write_nifti_f32(out_path, vol4d, aff_ras, zooms)
        res = nifti_dicom.read_nifti(out_path)
        loaded, loaded_aff = res["data"], res["affine"]
        self.assertEqual(loaded.shape, (6, 8, 4, 3))
        self.assertTrue(np.allclose(loaded, vol4d, atol=1e-5))
        self.assertTrue(np.allclose(loaded_aff, aff_ras, atol=1e-4))

    def test_no_duplicated_onnx_inference_or_node_borrowing_in_ge_wrapper(self):
        src_path = os.path.join(REPO_ROOT, "ge_dataapps", "engines", "qiba_msk.py")
        with open(src_path, "r", encoding="utf-8") as fh:
            src = fh.read()
        self.assertNotIn("onnxruntime", src)
        self.assertNotIn("_find_node_onnx_runtime", src)
        self.assertIn("--registration", src)
        self.assertIn("--report", src)


if __name__ == "__main__":
    unittest.main()
