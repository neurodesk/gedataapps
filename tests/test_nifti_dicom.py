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
from unittest import mock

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

    def test_quantitative_map_dynamic_units_roundtrip_and_qsm_compat(self):
        ref_dir = os.path.join(self.tmp, "ref_quant")
        os.makedirs(ref_dir)
        refs = _write_synthetic_dicom_stack(ref_dir, nx=8, ny=8, nz=3)
        affine = np.diag([-1.0, -1.0, 2.0, 1.0])

        # Positive physical map (mm, e.g. vessel diameter)
        vol_mm = np.linspace(0.0, 4.5, 8 * 8 * 3, dtype=np.float32).reshape((8, 8, 3))
        nii_mm = os.path.join(self.tmp, "diam.nii.gz")
        _write_test_nifti_gz(nii_mm, vol_mm, affine, datatype=16)
        out_mm = os.path.join(self.tmp, "out_mm")
        res_mm = nifti_dicom.write_nifti_to_classic_dicoms(
            nifti_path=nii_mm,
            reference_dicom_files=refs,
            dest_dir=out_mm,
            series_number=601,
            series_description="Vessel Diameter (mm)",
            encoding="quantitative-map",
            ucum_unit="mm",
        )
        ds_mm = pydicom.dcmread(res_mm["written_files"][1])
        self.assertEqual(ds_mm.BitsStored, 16)
        self.assertEqual(ds_mm.RescaleType, "mm")
        self.assertEqual(int(ds_mm[(0x0028, 0x0120)].value), 0)
        phys_mm = ds_mm.pixel_array.astype(np.float64) * float(ds_mm.RescaleSlope) + float(ds_mm.RescaleIntercept)
        self.assertTrue(np.allclose(phys_mm, vol_mm[:, :, 1].T, atol=1e-3))

        # Signed physical map (Hz fieldmap)
        vol_hz = np.linspace(-125.0, 125.0, 8 * 8 * 3, dtype=np.float32).reshape((8, 8, 3))
        nii_hz = os.path.join(self.tmp, "field.nii.gz")
        _write_test_nifti_gz(nii_hz, vol_hz, affine, datatype=16)
        out_hz = os.path.join(self.tmp, "out_hz")
        res_hz = nifti_dicom.write_nifti_to_classic_dicoms(
            nifti_path=nii_hz,
            reference_dicom_files=refs,
            dest_dir=out_hz,
            series_number=602,
            series_description="B0 Field (Hz)",
            encoding="quantitative-map",
            ucum_unit="Hz",
        )
        ds_hz = pydicom.dcmread(res_hz["written_files"][1])
        self.assertEqual(ds_hz.RescaleType, "Hz")
        phys_hz = ds_hz.pixel_array.astype(np.float64) * float(ds_hz.RescaleSlope) + float(ds_hz.RescaleIntercept)
        self.assertTrue(np.allclose(phys_hz, vol_hz[:, :, 1].T, atol=2e-2))

        # Tiny physical scale (MD in mm2/s: 0..0.003) preserves small window width
        vol_md = np.linspace(0.0, 0.003, 8 * 8 * 3, dtype=np.float32).reshape((8, 8, 3))
        nii_md = os.path.join(self.tmp, "md.nii.gz")
        _write_test_nifti_gz(nii_md, vol_md, affine, datatype=16)
        out_md = os.path.join(self.tmp, "out_md")
        res_md = nifti_dicom.write_nifti_to_classic_dicoms(
            nifti_path=nii_md,
            reference_dicom_files=refs,
            dest_dir=out_md,
            series_number=603,
            series_description="DTI MD",
            encoding="quantitative-map",
            ucum_unit="mm2/s",
        )
        ds_md = pydicom.dcmread(res_md["written_files"][0])
        self.assertEqual(ds_md.RescaleType, "mm2/s")
        self.assertLess(float(ds_md.WindowWidth), 0.01)
        # H2: WindowWidth < 1 must set VOILUTFunction = LINEAR_EXACT
        self.assertEqual(ds_md.VOILUTFunction, "LINEAR_EXACT")
        # M8: dynamic quantitative-map emits UCUM RealWorldValueMappingSequence
        self.assertIn("RealWorldValueMappingSequence", ds_md)
        self.assertEqual(
            ds_md.RealWorldValueMappingSequence[0].MeasurementUnitsCodeSequence[0].CodeValue,
            "mm2/s",
        )

        # H3: ppb input must NOT take the 1000x QSM ppm->ppb path; empty unit must be rejected
        vol_ppb = np.linspace(-200.0, 200.0, 8 * 8 * 3, dtype=np.float32).reshape((8, 8, 3))
        nii_ppb = os.path.join(self.tmp, "ppb.nii.gz")
        _write_test_nifti_gz(nii_ppb, vol_ppb, affine, datatype=16)
        res_ppb = nifti_dicom.write_nifti_to_classic_dicoms(
            nifti_path=nii_ppb,
            reference_dicom_files=refs,
            dest_dir=os.path.join(self.tmp, "out_ppb"),
            series_number=6035,
            series_description="Susceptibility (ppb)",
            encoding="quantitative-map",
            ucum_unit="ppb",
        )
        ds_ppb = pydicom.dcmread(res_ppb["written_files"][1])
        self.assertEqual(ds_ppb.BitsStored, 16)
        self.assertEqual(ds_ppb.RescaleType, "ppb")
        phys_ppb = ds_ppb.pixel_array.astype(np.float64) * float(ds_ppb.RescaleSlope) + float(ds_ppb.RescaleIntercept)
        self.assertTrue(np.allclose(phys_ppb, vol_ppb[:, :, 1].T, atol=5e-2))

        with self.assertRaises(ValueError):
            nifti_dicom.write_nifti_to_classic_dicoms(
                nifti_path=nii_ppb,
                reference_dicom_files=refs,
                dest_dir=os.path.join(self.tmp, "out_empty_unit"),
                series_number=6036,
                series_description="No Unit",
                encoding="quantitative-map",
                ucum_unit="",
            )

        # H6: dwi-4d encoding must reject a 3D truncated volume
        with self.assertRaises(RuntimeError):
            nifti_dicom.write_nifti_to_classic_dicoms(
                nifti_path=nii_mm,
                reference_dicom_files=refs,
                dest_dir=os.path.join(self.tmp, "out_trunc_4d"),
                series_number=6037,
                series_description="Truncated DWI",
                encoding="dwi-4d",
            )

        # Legacy QSM unit retains 12-bit PPB offset +2048
        vol_qsm = np.linspace(-0.2, 0.2, 8 * 8 * 3, dtype=np.float32).reshape((8, 8, 3))
        nii_qsm = os.path.join(self.tmp, "qsm.nii.gz")
        _write_test_nifti_gz(nii_qsm, vol_qsm, affine, datatype=16)
        out_qsm = os.path.join(self.tmp, "out_qsm")
        res_qsm = nifti_dicom.write_nifti_to_classic_dicoms(
            nifti_path=nii_qsm,
            reference_dicom_files=refs,
            dest_dir=out_qsm,
            series_number=604,
            series_description="QSM",
            encoding="quantitative-map",
            ucum_unit="10*-6",
        )
        ds_qsm = pydicom.dcmread(res_qsm["written_files"][0])
        self.assertEqual(ds_qsm.BitsStored, 12)
        self.assertEqual(ds_qsm.RescaleType, "PPB")
        self.assertEqual(ds_qsm.RescaleIntercept, "-2048")

        # Wide-range [ppm] B0 field map (e.g. CEST-MRI at 11.7T, -3.5..+4.1 ppm) uses full
        # 16-bit dynamic quantitative encoding with UCUM RWVM and zero ±2.047 ppm clipping.
        vol_b0 = np.linspace(-3.5, 4.1, 8 * 8 * 3, dtype=np.float32).reshape((8, 8, 3))
        nii_b0 = os.path.join(self.tmp, "b0_ppm.nii.gz")
        _write_test_nifti_gz(nii_b0, vol_b0, affine, datatype=16)
        res_b0 = nifti_dicom.write_nifti_to_classic_dicoms(
            nifti_path=nii_b0,
            reference_dicom_files=refs,
            dest_dir=os.path.join(self.tmp, "out_b0_ppm"),
            series_number=6045,
            series_description="CEST B0 Map (ppm)",
            encoding="quantitative-map",
            ucum_unit="[ppm]",
        )
        ds_b0 = pydicom.dcmread(res_b0["written_files"][1])
        self.assertEqual(ds_b0.BitsStored, 16)
        self.assertIn("RealWorldValueMappingSequence", ds_b0)
        self.assertEqual(
            ds_b0.RealWorldValueMappingSequence[0].MeasurementUnitsCodeSequence[0].CodeValue,
            "[ppm]",
        )
        phys_b0 = ds_b0.pixel_array.astype(np.float64) * float(ds_b0.RescaleSlope) + float(ds_b0.RescaleIntercept)
        self.assertTrue(np.allclose(phys_b0, vol_b0[:, :, 1].T, atol=1e-3))

        # All-zero quantitative map is still rejected when require_nonzero_voxels=True
        vol_zero = np.zeros((8, 8, 3), dtype=np.float32)
        nii_zero = os.path.join(self.tmp, "zero.nii.gz")
        _write_test_nifti_gz(nii_zero, vol_zero, affine, datatype=16)
        with self.assertRaises(RuntimeError):
            nifti_dicom.write_nifti_to_classic_dicoms(
                nifti_path=nii_zero,
                reference_dicom_files=refs,
                dest_dir=os.path.join(self.tmp, "out_zero"),
                series_number=605,
                series_description="Zero Map",
                encoding="quantitative-map",
                ucum_unit="mm",
                require_nonzero_voxels=True,
            )

    def test_3d_output_from_4d_reference_dicoms_deduplicates_slice_positions(self):
        ref_dir = os.path.join(self.tmp, "ref_4d")
        os.makedirs(ref_dir)
        base_refs = _write_synthetic_dicom_stack(ref_dir, nx=8, ny=8, nz=3)
        # Stamp diffusion and temporal tags on all 3 base slices + 2 extra volumes (9 slices total)
        for src_path in base_refs:
            ds = pydicom.dcmread(src_path)
            ds.add_new((0x0018, 0x9087), "FD", 0.0)
            ds.add_new((0x0018, 0x9075), "CS", "NONE")
            ds.add_new((0x0020, 0x0100), "IS", 1)
            ds.add_new((0x0020, 0x0105), "IS", 3)
            ds.add_new((0x0020, 0x1002), "IS", 9)
            ds.save_as(src_path, write_like_original=False)
        all_refs = list(base_refs)
        inst = 4
        for vol_idx in (1, 2):
            for z_idx, src_path in enumerate(base_refs):
                ds = pydicom.dcmread(src_path)
                ds.InstanceNumber = inst
                ds.SOPInstanceUID = pydicom.uid.generate_uid()
                ds.add_new((0x0018, 0x9087), "FD", 1000.0)
                ds.add_new((0x0020, 0x0100), "IS", vol_idx + 1)
                dst = os.path.join(ref_dir, "IM_{0:04d}.dcm".format(inst))
                ds.save_as(dst, write_like_original=False)
                all_refs.append(dst)
                inst += 1

        affine = np.diag([-1.0, -1.0, 2.0, 1.0])
        vol_fa = np.linspace(0.05, 0.95, 8 * 8 * 3, dtype=np.float32).reshape((8, 8, 3))
        nii_fa = os.path.join(self.tmp, "fa.nii.gz")
        _write_test_nifti_gz(nii_fa, vol_fa, affine, datatype=16)

        out_fa = os.path.join(self.tmp, "out_fa")
        res = nifti_dicom.write_nifti_to_classic_dicoms(
            nifti_path=nii_fa,
            reference_dicom_files=all_refs,
            dest_dir=out_fa,
            series_number=610,
            series_description="DTI FA",
            encoding="quantitative-map",
            ucum_unit="1",
        )
        self.assertEqual(len(res["written_files"]), 3)
        # H1: stale DWI/temporal tags must be stripped from the derived 3D FA slices
        ds0 = pydicom.dcmread(res["written_files"][0])
        for tag in ((0x0018, 0x9087), (0x0018, 0x9075), (0x0020, 0x0100), (0x0020, 0x0105), (0x0020, 0x1002)):
            self.assertNotIn(tag, ds0)
        self.assertEqual(ds0.VOILUTFunction, "LINEAR_EXACT")

    def test_3d_output_from_4d_reference_dicoms_deduplicates_jitter_across_rounding_boundary(self):
        ref_dir = os.path.join(self.tmp, "ref_4d_jitter")
        os.makedirs(ref_dir)
        # 6 planes positioned directly on both 0.1 mm floor boundaries (0.0, 4.0, 8.0) and
        # 0.05 mm round(x, 1) boundaries (2.05, 6.05, 10.05), repeated across 2 volumes with
        # +/-0.00001 mm IPP jitter and +/-0.00001 IOP jitter across rounding boundaries.
        base_refs = _write_synthetic_dicom_stack(ref_dir, nx=8, ny=8, nz=6)
        base_z = [0.0, 2.05, 4.0, 6.05, 8.0, 10.05]
        all_refs = []
        inst = 1
        for vol_idx, jitter in enumerate((-0.00001, +0.00001)):
            for plane_idx, src_path in enumerate(base_refs):
                ds = pydicom.dcmread(src_path)
                ds.InstanceNumber = inst
                ds.SOPInstanceUID = pydicom.uid.generate_uid()
                ds.ImagePositionPatient = [
                    "{0:.6f}".format(0.05 + jitter),
                    "{0:.6f}".format(0.0 + jitter),
                    "{0:.6f}".format(base_z[plane_idx] + jitter),
                ]
                ds.ImageOrientationPatient = [
                    "1.0",
                    "{0:.6f}".format(0.0005 + jitter),
                    "0.0",
                    "0.0",
                    "1.0",
                    "0.0",
                ]
                ds.add_new((0x0018, 0x9087), "FD", float(vol_idx * 1000.0))
                dst = os.path.join(ref_dir, "JITTER_{0:04d}.dcm".format(inst))
                ds.save_as(dst, write_like_original=False)
                all_refs.append(dst)
                inst += 1

        affine = np.diag([-1.0, -1.0, 2.0, 1.0])
        vol_fa = np.linspace(0.05, 0.95, 8 * 8 * 6, dtype=np.float32).reshape((8, 8, 6))
        nii_fa = os.path.join(self.tmp, "fa_jitter.nii.gz")
        _write_test_nifti_gz(nii_fa, vol_fa, affine, datatype=16)

        out_fa = os.path.join(self.tmp, "out_fa_jitter")
        res = nifti_dicom.write_nifti_to_classic_dicoms(
            nifti_path=nii_fa,
            reference_dicom_files=all_refs,
            dest_dir=out_fa,
            series_number=611,
            series_description="DTI FA Jitter",
            encoding="quantitative-map",
            ucum_unit="1",
        )
        # 6 planes x 2 volumes with +/-0.00001 mm jitter must collapse to 6 slices, not 12.
        self.assertEqual(len(res["written_files"]), 6)
        ds0 = pydicom.dcmread(res["written_files"][0])
        self.assertNotIn((0x0018, 0x9087), ds0)

        # Verify distinct planes separated by > 0.05 mm (e.g. 0.1 mm) are preserved and not over-collapsed.
        extra_ds = pydicom.dcmread(all_refs[0])
        extra_ds.InstanceNumber = inst
        extra_ds.SOPInstanceUID = pydicom.uid.generate_uid()
        extra_ds.ImagePositionPatient = ["0.05", "0.0", "0.10"]
        extra_path = os.path.join(ref_dir, "JITTER_{0:04d}.dcm".format(inst))
        extra_ds.save_as(extra_path, write_like_original=False)
        res_extra = nifti_dicom.write_nifti_to_classic_dicoms(
            nifti_path=nii_fa,
            reference_dicom_files=all_refs + [extra_path],
            dest_dir=os.path.join(self.tmp, "out_fa_jitter_extra"),
            series_number=612,
            series_description="DTI FA Jitter Extra",
            encoding="quantitative-map",
            ucum_unit="1",
        )
        self.assertEqual(len(res_extra["written_files"]), 7)

    def test_read_nifti_header_matches_read_nifti_without_reading_voxel_payload(self):
        affine = np.array([
            [-1.2, 0.0, 0.0, 12.5],
            [0.0, -0.8, 0.0, -4.0],
            [0.0, 0.0, 2.5, 3.0],
            [0.0, 0.0, 0.0, 1.0],
        ], dtype=np.float64)
        vol = np.linspace(1.0, 50.0, 8 * 10 * 4 * 2, dtype=np.float32).reshape((8, 10, 4, 2))
        nii_gz = os.path.join(self.tmp, "vol4d.nii.gz")
        _write_test_nifti_gz(nii_gz, vol, affine, datatype=16)

        hdr = nifti_dicom.read_nifti_header(nii_gz)
        full = nifti_dicom.read_nifti(nii_gz)
        self.assertEqual(full["data"].dtype, np.float64)
        self.assertEqual(hdr["shape"], full["shape"])
        self.assertTrue(np.allclose(hdr["affine"], full["affine"]))
        self.assertTrue(np.allclose(hdr["zooms"], full["zooms"]))

        # Verify read_nifti_header only reads 348 bytes (succeeds even with header-only file)
        hdr_only = os.path.join(self.tmp, "hdr_only.nii.gz")
        with gzip.open(nii_gz, "rb") as src, gzip.open(hdr_only, "wb") as dst:
            dst.write(src.read(348))
        hdr2 = nifti_dicom.read_nifti_header(hdr_only)
        self.assertEqual(hdr2["shape"], (8, 10, 4, 2))
        self.assertTrue(np.allclose(hdr2["affine"], affine))
        with self.assertRaises(ValueError):
            nifti_dicom.read_nifti(hdr_only)

    def test_stop_before_pixels_dicom_writing_parity(self):
        ref_dir = os.path.join(self.tmp, "ref_parity")
        os.makedirs(ref_dir)
        refs = _write_synthetic_dicom_stack(ref_dir, nx=12, ny=10, nz=4)

        affine = np.array([
            [-1.0, 0.0, 0.0, 0.0],
            [0.0, -1.0, 0.0, 0.0],
            [0.0, 0.0, 2.0, 0.0],
            [0.0, 0.0, 0.0, 1.0],
        ], dtype=np.float64)
        vol = np.linspace(10.0, 1200.0, 12 * 10 * 4, dtype=np.float32).reshape((12, 10, 4))
        nii_path = os.path.join(self.tmp, "parity.nii.gz")
        _write_test_nifti_gz(nii_path, vol, affine, datatype=16)

        orig_dcmread = pydicom.dcmread
        seen_stop_flags = []

        def _spy_dcmread(fp, *args, **kwargs):
            seen_stop_flags.append(bool(kwargs.get("stop_before_pixels", False)))
            return orig_dcmread(fp, *args, **kwargs)

        out_fast = os.path.join(self.tmp, "out_fast")
        with mock.patch.object(nifti_dicom.pydicom, "dcmread", side_effect=_spy_dcmread):
            res_fast = nifti_dicom.write_nifti_to_classic_dicoms(
                nifti_path=nii_path,
                reference_dicom_files=refs,
                dest_dir=out_fast,
                series_number=701,
                series_description="Parity Fast",
                encoding="intensity-image",
            )
        self.assertEqual(seen_stop_flags, [True] * len(refs))

        # Compare against reading full DICOMs (stop_before_pixels=False)
        def _full_dcmread(fp, *args, **kwargs):
            kwargs = dict(kwargs)
            kwargs["stop_before_pixels"] = False
            return orig_dcmread(fp, *args, **kwargs)

        out_full = os.path.join(self.tmp, "out_full")
        with mock.patch.object(nifti_dicom.pydicom, "dcmread", side_effect=_full_dcmread):
            res_full = nifti_dicom.write_nifti_to_classic_dicoms(
                nifti_path=nii_path,
                reference_dicom_files=refs,
                dest_dir=out_full,
                series_number=701,
                series_description="Parity Fast",
                encoding="intensity-image",
            )

        self.assertEqual(len(res_fast["written_files"]), len(res_full["written_files"]))
        for p_fast, p_full in zip(res_fast["written_files"], res_full["written_files"]):
            ds_fast = orig_dcmread(p_fast)
            ds_full = orig_dcmread(p_full)
            self.assertEqual(ds_fast["PixelData"].VR, "OW")
            self.assertTrue(np.array_equal(ds_fast.pixel_array, ds_full.pixel_array))
            fast_tags = set(ds_fast.keys())
            full_tags = set(ds_full.keys())
            self.assertEqual(fast_tags, full_tags)
            for tag in fast_tags:
                if tag in ((0x0008, 0x0018), (0x0020, 0x000E), (0x7FE0, 0x0010)):
                    continue
                self.assertEqual(ds_fast[tag].value, ds_full[tag].value, msg="Mismatch on tag {0}".format(tag))


if __name__ == "__main__":
    unittest.main()
