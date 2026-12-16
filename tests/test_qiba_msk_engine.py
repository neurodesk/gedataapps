#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Unit tests for QIBA MSK ONNX NCHW decoding, sagittal slice sorting, and physical alignment."""

import os
import shutil
import sys
import tempfile
import unittest
from unittest import mock

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)

try:
    import numpy as np
    import pydicom
    from pydicom.dataset import Dataset
    from ge_dataapps.engines import qiba_msk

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
        # Sagittal slices: IOP = [0,1,0, 0,0,-1], normal = cross(r, c) = [-1, 0, 0].
        # All slices share the same Z coordinate; only X varies.
        sag_iop = [0.0, 1.0, 0.0, 0.0, 0.0, -1.0]
        ds_a = _make_slice_ds([10.0, 0.0, 50.0], sag_iop, inst=3)
        ds_b = _make_slice_ds([5.0, 0.0, 50.0], sag_iop, inst=1)
        ds_c = _make_slice_ds([0.0, 0.0, 50.0], sag_iop, inst=2)

        ordered = sorted([ds_a, ds_b, ds_c], key=qiba_msk._slice_sort_coord)
        xs = [float(d.ImagePositionPatient[0]) for d in ordered]
        # Normal is -X, so dot(IPP, normal) = -X -> sorted ascending gives X = [10, 5, 0]
        self.assertEqual(xs, [10.0, 5.0, 0.0])

    def test_physical_label_resampling_handles_shifted_fov(self):
        # DESS sagittal stack: 10x10x5, spacing (1.0, 1.0, 2.0), X in [10, 8, 6, 4, 2]
        sag_iop = [0.0, 1.0, 0.0, 0.0, 0.0, -1.0]
        dess_ds = [_make_slice_ds([10.0 - 2.0 * k, 0.0, 20.0], sag_iop, ps=(1.0, 1.0), rows=10, cols=10, inst=k + 1) for k in range(5)]
        aff_ras, zooms = qiba_msk._build_stack_ras_affine_and_zooms(dess_ds)
        self.assertTrue(np.allclose(zooms, (1.0, 1.0, 2.0), atol=1e-6))

        labels = np.zeros((10, 10, 5), dtype=np.uint16)
        # Put label 2 at DESS slice k=2 (X=6.0), row=4 (Z=16.0), col=5 (Y=5.0)
        labels[4:7, 5:8, 2] = 2

        # MAPSS stack shifted in Y by +2mm and Z by -1mm, coarser slice spacing (X=6.0 at slice 0)
        mapss_ds = [_make_slice_ds([6.0, 2.0, 19.0], sag_iop, ps=(1.0, 1.0), rows=10, cols=10, inst=1)]
        mapped = qiba_msk._resample_labels_to_target_stack(labels, aff_ras, mapss_ds)
        self.assertEqual(mapped.shape, (10, 10, 1))
        # Physical point (X=6, Y=5, Z=16) in MAPSS is row = (19-16)/1 = 3, col = (5-2)/1 = 3
        self.assertEqual(int(mapped[3, 3, 0]), 2)
        self.assertEqual(int(mapped[0, 0, 0]), 0)

    def test_dosma_nchw_decoding_and_class_filtering(self):
        if qiba_msk.ndimage is None:
            self.skipTest("scipy.ndimage required for DOSMA preprocessing/postprocessing")

        seen_shapes = []

        class _FakeInputMeta(object):
            name = "input"
            shape = [1, 1, 512, 512]

        class _FakeSession(object):
            def __init__(self, path, providers=None):
                pass

            def get_inputs(self):
                return [_FakeInputMeta()]

            def run(self, _, feed_dict):
                arr = feed_dict["input"]
                seen_shapes.append(arr.shape)
                # Return NCHW [1, 10, 512, 512]: channel 2 wins in top-left block, channel 7 (non-cartilage) wins in bottom-right
                out = np.zeros((1, 10, 512, 512), dtype=np.float32)
                out[0, 0, :, :] = 0.2
                out[0, 2, 100:200, 100:200] = 0.9
                out[0, 7, 300:400, 300:400] = 0.95
                return [out]

        fake_ort = mock.MagicMock()
        fake_ort.InferenceSession.side_effect = _FakeSession

        vol = np.random.RandomState(0).uniform(0.0, 100.0, size=(64, 64, 2)).astype(np.float32)
        with mock.patch.dict(sys.modules, {"onnxruntime": fake_ort}):
            labels = qiba_msk._run_dosma_onnx_segmentation(vol, "/fake/goyal_sagittal.onnx")

        self.assertEqual(seen_shapes, [(1, 1, 512, 512), (1, 1, 512, 512)])
        self.assertEqual(labels.shape, (64, 64, 2))
        self.assertIn(2, np.unique(labels))
        # Class 7 (>=5) must be suppressed to background 0
        self.assertNotIn(7, np.unique(labels))

    def test_run_fails_cleanly_without_scipy(self):
        with mock.patch.object(qiba_msk, "ndimage", None):
            with self.assertRaises(RuntimeError) as ctx:
                qiba_msk.run(
                    manifest={"id": "qiba-msk"},
                    exam_info={"exam_id": 1},
                    role_series_map={},
                    resolved_options={},
                )
            self.assertIn("SciPy", str(ctx.exception))


if __name__ == "__main__":
    unittest.main()
