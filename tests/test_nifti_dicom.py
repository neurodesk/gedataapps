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
            series_number=920,
            series_description="SynthSR 1mm",
            encoding="intensity-image",
            grid_mode="nifti-grid",
        )
        self.assertEqual(len(res["written_files"]), 8)
        ds0 = pydicom.dcmread(res["written_files"][0])
        self.assertEqual(ds0.Rows, 14)
        self.assertEqual(ds0.Columns, 12)


if __name__ == "__main__":
    unittest.main()
