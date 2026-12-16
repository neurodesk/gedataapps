#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Unit tests for pure-Python NIfTI-1 reader and GE Classic MR DICOM writer."""

import gzip
import os
import shutil
import struct
import sys
import tempfile
import unittest

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)

try:
    import numpy as np
    import pydicom
    from pydicom.dataset import Dataset, FileDataset, FileMetaDataset
    from pydicom.uid import ExplicitVRLittleEndian, MRImageStorage, generate_uid
    from ge_dataapps import nifti_dicom

    HAS_PYDICOM = True
except ImportError:
    np = None
    HAS_PYDICOM = False


def _write_test_nifti_gz(path, arr, affine, datatype=16):
    """Write a minimal valid NIfTI-1 .nii.gz file with sform affine."""
    hdr = bytearray(352)
    struct.pack_into("<i", hdr, 0, 348)
    ndim = arr.ndim
    dims = [ndim] + list(arr.shape) + [1] * (7 - ndim)
    struct.pack_into("<8h", hdr, 40, *dims)
    struct.pack_into("<h", hdr, 70, datatype)
    bitpix = 32 if datatype == 16 else 16
    struct.pack_into("<h", hdr, 72, bitpix)
    zooms = [1.0] + [float(np.linalg.norm(affine[:3, i])) for i in range(3)] + [1.0, 1.0, 1.0, 1.0]
    struct.pack_into("<8f", hdr, 76, *zooms)
    struct.pack_into("<f", hdr, 108, 352.0)  # vox_offset
    struct.pack_into("<2f", hdr, 112, 1.0, 0.0)  # scl_slope, scl_inter
    struct.pack_into("<2h", hdr, 252, 0, 1)  # qform_code=0, sform_code=1
    for row in range(3):
        struct.pack_into("<4f", hdr, 280 + row * 16, *[float(x) for x in affine[row, :]])
    hdr[344:348] = b"n+1\x00"

    dt = np.float32 if datatype == 16 else np.int16
    payload = np.asfortranarray(arr.astype(dt)).tobytes(order="F")
    with gzip.open(path, "wb") as fh:
        fh.write(bytes(hdr) + payload)


def _write_synthetic_dicom_stack(out_dir, nx=16, ny=16, nz=6):
    """Write a synthetic axial Classic MR DICOM stack in LPS coordinates."""
    study_uid = generate_uid()
    series_uid = generate_uid()
    for_uid = generate_uid()
    paths = []
    for k in range(nz):
        fm = FileMetaDataset()
        fm.MediaStorageSOPClassUID = MRImageStorage
        fm.MediaStorageSOPInstanceUID = generate_uid()
        fm.TransferSyntaxUID = ExplicitVRLittleEndian
        fm.ImplementationClassUID = pydicom.uid.PYDICOM_IMPLEMENTATION_UID

        ds = FileDataset(os.path.join(out_dir, "IM_{0:04d}.dcm".format(k + 1)), {}, file_meta=fm, preamble=b"\0" * 128)
        ds.is_little_endian = True
        ds.is_implicit_VR = False
        ds.SOPClassUID = MRImageStorage
        ds.SOPInstanceUID = fm.MediaStorageSOPInstanceUID
        ds.StudyInstanceUID = study_uid
        ds.SeriesInstanceUID = series_uid
        ds.FrameOfReferenceUID = for_uid
        ds.PatientName = "TEST^PHANTOM"
        ds.PatientID = "P001"
        ds.Modality = "MR"
        ds.SeriesNumber = 5
        ds.SeriesDescription = "SYNTH_T1"
        ds.InstanceNumber = k + 1
        ds.ImageType = ["ORIGINAL", "PRIMARY", "M", "NORM"]
        ds.ImageOrientationPatient = ["1", "0", "0", "0", "1", "0"]
        ds.ImagePositionPatient = ["0.0", "0.0", "{0:.2f}".format(float(k * 2.0))]
        ds.PixelSpacing = ["1.0", "1.0"]
        ds.SliceThickness = "2.0"
        ds.SpacingBetweenSlices = "2.0"
        ds.SliceLocation = "{0:.2f}".format(float(k * 2.0))
        ds.SamplesPerPixel = 1
        ds.PhotometricInterpretation = "MONOCHROME2"
        ds.Rows = ny
        ds.Columns = nx
        ds.BitsAllocated = 16
        ds.BitsStored = 12
        ds.HighBit = 11
        ds.PixelRepresentation = 0
        arr = np.full((ny, nx), 500 + k * 20, dtype=np.uint16)
        ds.PixelData = arr.tobytes()
        path = os.path.join(out_dir, "IM_{0:04d}.dcm".format(k + 1))
        ds.save_as(path, write_like_original=False)
        paths.append(path)
    return paths


@unittest.skipUnless(HAS_PYDICOM, "pydicom/scipy required")
class TestNiftiDicom(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="test_nifti_dicom_")

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_source_slices_label_map_and_qc_report(self):
        ref_dir = os.path.join(self.tmp, "ref")
        os.makedirs(ref_dir)
        refs = _write_synthetic_dicom_stack(ref_dir, nx=16, ny=16, nz=6)

        # LPS origin (0,0,0) with +x,+y,+z spacings (1,1,2) corresponds to RAS affine:
        # RAS_x = -LPS_x, RAS_y = -LPS_y, RAS_z = +LPS_z
        affine = np.array([
            [-1.0, 0.0, 0.0, 0.0],
            [0.0, -1.0, 0.0, 0.0],
            [0.0, 0.0, 2.0, 0.0],
            [0.0, 0.0, 0.0, 1.0],
        ], dtype=np.float64)
        vol = np.zeros((16, 16, 6), dtype=np.int16)
        vol[4:12, 5:11, 1:5] = 3
        vol[6:10, 6:10, 2:4] = 7

        nii_path = os.path.join(self.tmp, "seg.nii.gz")
        _write_test_nifti_gz(nii_path, vol, affine, datatype=4)

        parsed = nifti_dicom.read_nifti(nii_path)
        self.assertEqual(parsed["shape"], (16, 16, 6))
        self.assertTrue(np.allclose(parsed["affine"], affine))

        out_dir = os.path.join(self.tmp, "out_label")
        res = nifti_dicom.write_nifti_to_classic_dicoms(
            nifti_path=nii_path,
            reference_dicom_files=refs,
            dest_dir=out_dir,
            series_number=910,
            series_description="Test Label Map",
            encoding="label-map",
            grid_mode="source-slices",
        )
        self.assertEqual(len(res["written_files"]), 6)
        self.assertGreater(res["coverage_percent"], 99.0)
        self.assertGreater(res["nonzero_voxels"], 0)

        ds_mid = pydicom.dcmread(res["written_files"][2])
        self.assertEqual(int(ds_mid.SeriesNumber), 910)
        self.assertIn(3, np.unique(ds_mid.pixel_array))
        self.assertIn(7, np.unique(ds_mid.pixel_array))

        qc_dir = os.path.join(self.tmp, "out_qc")
        qc = nifti_dicom.write_burned_in_qc_report(
            label_volume=res["nifti_data"],
            zooms=res["nifti_zooms"],
            reference_dicom_file=refs[0],
            dest_dir=qc_dir,
            series_number=911,
            series_description="Test QC Report",
            title_text="NEURODESK TEST QC",
        )
        self.assertEqual(len(qc["written_files"]), 1)
        ds_qc = pydicom.dcmread(qc["written_files"][0])
        self.assertEqual(ds_qc.Rows, 512)
        self.assertEqual(ds_qc.Columns, 512)
        self.assertEqual(ds_qc.BurnedInAnnotation, "YES")

    def test_nifti_grid_intensity_image(self):
        ref_dir = os.path.join(self.tmp, "ref2")
        os.makedirs(ref_dir)
        refs = _write_synthetic_dicom_stack(ref_dir, nx=16, ny=16, nz=4)

        affine = np.diag([-1.0, -1.0, 1.0, 1.0])
        vol = np.linspace(0.0, 1000.0, 12 * 14 * 8, dtype=np.float32).reshape((12, 14, 8))
        nii_path = os.path.join(self.tmp, "sr.nii.gz")
        _write_test_nifti_gz(nii_path, vol, affine, datatype=16)

        out_dir = os.path.join(self.tmp, "out_grid")
        res = nifti_dicom.write_nifti_to_classic_dicoms(
            nifti_path=nii_path,
            reference_dicom_files=refs,
            dest_dir=out_dir,
            series_number=520,
            series_description="SynthSR 1mm",
            encoding="intensity-image",
            grid_mode="nifti-grid",
        )
        self.assertEqual(len(res["written_files"]), 8)
        ds0 = pydicom.dcmread(res["written_files"][0])
        self.assertEqual(ds0.Rows, 14)
        self.assertEqual(ds0.Columns, 12)
        iop0 = [float(x) for x in ds0.ImageOrientationPatient]
        self.assertTrue(np.allclose(iop0, [1.0, 0.0, 0.0, 0.0, 1.0, 0.0], atol=1e-5))

    def test_nifti_grid_ras_positive_affine_emits_upright_lps(self):
        ref_dir = os.path.join(self.tmp, "ref_ras")
        os.makedirs(ref_dir)
        refs = _write_synthetic_dicom_stack(ref_dir, nx=12, ny=10, nz=4)

        # Positive RAS diagonal affine (typical SynthSR / dcm2niix RAS output)
        affine = np.array([
            [1.0, 0.0, 0.0, -5.0],
            [0.0, 1.2, 0.0, -6.0],
            [0.0, 0.0, 2.0, 10.0],
            [0.0, 0.0, 0.0, 1.0],
        ], dtype=np.float64)
        vol = np.zeros((8, 10, 4), dtype=np.float32)
        vol[1, 2, 1] = 800.0
        vol[6, 7, 1] = 200.0
        nii_path = os.path.join(self.tmp, "ras_pos.nii.gz")
        _write_test_nifti_gz(nii_path, vol, affine, datatype=16)

        out_dir = os.path.join(self.tmp, "out_ras_grid")
        res = nifti_dicom.write_nifti_to_classic_dicoms(
            nifti_path=nii_path,
            reference_dicom_files=refs,
            dest_dir=out_dir,
            series_number=521,
            series_description="RAS Grid Upright",
            encoding="intensity-image",
            grid_mode="nifti-grid",
        )
        ds1 = pydicom.dcmread(res["written_files"][1])
        iop = np.array([float(x) for x in ds1.ImageOrientationPatient])
        ipp = np.array([float(x) for x in ds1.ImagePositionPatient])
        ps = [float(x) for x in ds1.PixelSpacing]
        self.assertTrue(np.allclose(iop, [1.0, 0.0, 0.0, 0.0, 1.0, 0.0], atol=1e-5))
        # Verify the bright voxel at RAS voxel (1, 2, 1) -> RAS (-4.0, -3.6, 12.0) -> LPS (4.0, 3.6, 12.0)
        # sits at the exact pixel whose physical LPS matches (4.0, 3.6, 12.0).
        arr = ds1.pixel_array
        rmax, cmax = np.unravel_index(int(np.argmax(arr)), arr.shape)
        lps = ipp + cmax * ps[1] * iop[:3] + rmax * ps[0] * iop[3:]
        self.assertTrue(np.allclose(lps, [4.0, 3.6, 12.0], atol=1e-4))

    def test_align_slice_orientation_preserves_physical_coords_all_planes(self):
        theta = np.deg2rad(25.0)
        cases = [
            # (name, out_iop, src_iop, shape, ps, expected_iop)
            ("axial_180", [-1, 0, 0, 0, -1, 0], [1, 0, 0, 0, 1, 0], (7, 11), (0.8, 1.2), [1, 0, 0, 0, 1, 0]),
            ("oblique_25_180", [-1, 0, 0, 0, -np.cos(theta), -np.sin(theta)], [1, 0, 0, 0, np.cos(theta), np.sin(theta)], (8, 10), (0.9, 1.1), [1, 0, 0, 0, np.cos(theta), np.sin(theta)]),
            # Sagittal source, RAS axial output: normal gate falls back to standard axial (no transpose)
            ("sag_src_axial_out", [-1, 0, 0, 0, -1, 0], [0, 1, 0, 0, 0, -1], (9, 13), (0.7, 1.3), [1, 0, 0, 0, 1, 0]),
            # Coronal source, RAS axial output: normal gate falls back to standard axial
            ("cor_src_axial_out", [-1, 0, 0, 0, -1, 0], [1, 0, 0, 0, 0, -1], (9, 13), (0.7, 1.3), [1, 0, 0, 0, 1, 0]),
            # Transposed axial axes with non-square shape and unequal PixelSpacing
            ("axial_transposed", [0, -1, 0, 1, 0, 0], [1, 0, 0, 0, 1, 0], (7, 11), (0.75, 1.25), [1, 0, 0, 0, 1, 0]),
        ]
        ipp0 = np.array([15.5, -22.25, 42.0], dtype=np.float64)
        for name, out_iop, src_iop, shape, ps, exp_iop in cases:
            rows, cols = shape
            arr = np.arange(rows * cols, dtype=np.int32).reshape(shape)
            # Record physical LPS position of every unique pixel value before alignment
            r0 = np.array(out_iop[:3], dtype=np.float64)
            c0 = np.array(out_iop[3:], dtype=np.float64)
            before = {}
            for i in range(rows):
                for j in range(cols):
                    before[int(arr[i, j])] = ipp0 + j * ps[1] * r0 + i * ps[0] * c0

            aligned, new_iop, new_ipp, new_ps = nifti_dicom.align_slice_orientation(
                arr, out_iop, ipp0, ps, src_iop=src_iop
            )
            self.assertTrue(np.allclose(new_iop, exp_iop, atol=1e-6), msg=name)
            rn = new_iop[:3]
            cn = new_iop[3:]
            for i in range(aligned.shape[0]):
                for j in range(aligned.shape[1]):
                    phys = new_ipp + j * new_ps[1] * rn + i * new_ps[0] * cn
                    self.assertTrue(np.allclose(phys, before[int(aligned[i, j])], atol=1e-9), msg=name)

    def test_edge_slice_clamping_and_numpy_fallback_parity(self):
        rng = np.random.RandomState(42)
        vol = rng.uniform(10.0, 200.0, size=(6, 7, 5)).astype(np.float64)
        # Include boundary -1e-12, (n-1)+1e-12, half-integer ties, and interior points
        vx = np.array([[-1e-12, 0.5, 2.5, 5.0 + 1e-12], [1.25, 3.75, 4.99, -0.49]], dtype=np.float64)
        vy = np.array([[0.0, 1.5, 3.2, 6.0 + 1e-12], [-1e-12, 2.5, 5.1, 6.49]], dtype=np.float64)
        vz = np.array([[-1e-12, 0.5, 2.0, 4.0 + 1e-12], [1.5, 2.5, 3.9, 4.49]], dtype=np.float64)
        in_bounds = np.ones_like(vx, dtype=bool)

        saved_ndimage = nifti_dicom.ndimage
        try:
            nifti_dicom.ndimage = None
            np_o0 = nifti_dicom._sample_volume_3d(vol, vx, vy, vz, in_bounds, order=0)
            np_o1 = nifti_dicom._sample_volume_3d(vol, vx, vy, vz, in_bounds, order=1)
            # Edge slices must NOT be zeroed!
            self.assertTrue(np.all(np_o0 > 0.0))
            self.assertTrue(np.all(np_o1 > 0.0))
            # Verify half-integer tie (0.5 -> 1) uses floor(x + 0.5)
            self.assertAlmostEqual(np_o0[0, 1], vol[1, 2, 1], places=12)

            # Pure-NumPy burned-in QC panel resizing must work without SciPy
            panel = nifti_dicom._fit_panel(vol[:, :, 0], size=64)
            self.assertEqual(panel.shape, (64, 64))
            self.assertGreater(int(panel.max()), 0)

            if saved_ndimage is not None:
                nifti_dicom.ndimage = saved_ndimage
                sp_o0 = nifti_dicom._sample_volume_3d(vol, vx, vy, vz, in_bounds, order=0)
                sp_o1 = nifti_dicom._sample_volume_3d(vol, vx, vy, vz, in_bounds, order=1)
                self.assertTrue(np.all(sp_o0 > 0.0))
                self.assertTrue(np.all(sp_o1 > 0.0))
                self.assertTrue(np.allclose(np_o1, sp_o1, atol=1e-12))
                self.assertTrue(np.allclose(np_o0, sp_o0, atol=1e-12))
        finally:
            nifti_dicom.ndimage = saved_ndimage


if __name__ == "__main__":
    unittest.main()
