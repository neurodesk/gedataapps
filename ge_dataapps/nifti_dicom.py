#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Pure-Python/NumPy/SciPy NIfTI-1 reader and GE Classic MR DICOM writer.

Supports:
  - Reading 3D and 4D NIfTI-1 (.nii and .nii.gz) with sform and qform affines
  - Physical LPS -> RAS resampling onto source DICOM slices (`source-slices`)
  - Direct orthogonal NIfTI-grid Classic MR slice synthesis (`nifti-grid`, e.g. SynthSR)
  - 4D DWI Classic MR series export preserving per-volume diffusion metadata
  - Output encodings: `label-map`, `intensity-image`, `quantitative-map`, `burned-in-report`
  - Zero external dependencies beyond numpy, scipy, and pydicom (Python 3.6+)
"""

import gzip
import math
import os
import struct

import numpy as np
import pydicom
from pydicom.uid import ExplicitVRLittleEndian, generate_uid

try:
    from scipy import ndimage
except ImportError:
    ndimage = None

_NIFTI_DTYPES = {
    2: np.uint8,
    4: np.int16,
    8: np.int32,
    16: np.float32,
    64: np.float64,
    256: np.int8,
    512: np.uint16,
    768: np.uint32,
}

# Compact 5x7 uppercase/numeric bitmap font for burned-in 512x512 QC summary DICOMs
_FONT_5X7 = {
    " ": [0, 0, 0, 0, 0, 0, 0],
    "-": [0, 0, 0, 31, 0, 0, 0],
    ".": [0, 0, 0, 0, 0, 12, 12],
    ":": [0, 12, 12, 0, 12, 12, 0],
    "/": [1, 2, 4, 8, 16, 0, 0],
    "(": [2, 4, 8, 8, 8, 4, 2],
    ")": [8, 4, 2, 2, 2, 4, 8],
    "%": [25, 26, 4, 8, 11, 19, 0],
    "=": [0, 0, 31, 0, 31, 0, 0],
    "0": [14, 17, 19, 21, 25, 17, 14],
    "1": [4, 12, 4, 4, 4, 4, 14],
    "2": [14, 17, 1, 6, 8, 16, 31],
    "3": [30, 1, 1, 14, 1, 1, 30],
    "4": [2, 6, 10, 18, 31, 2, 2],
    "5": [31, 16, 30, 1, 1, 17, 14],
    "6": [14, 16, 30, 17, 17, 17, 14],
    "7": [31, 1, 2, 4, 8, 8, 8],
    "8": [14, 17, 17, 14, 17, 17, 14],
    "9": [14, 17, 17, 15, 1, 2, 28],
    "A": [14, 17, 17, 31, 17, 17, 17],
    "B": [30, 17, 17, 30, 17, 17, 30],
    "C": [14, 17, 16, 16, 16, 17, 14],
    "D": [28, 18, 17, 17, 17, 18, 28],
    "E": [31, 16, 16, 30, 16, 16, 31],
    "F": [31, 16, 16, 30, 16, 16, 16],
    "G": [14, 17, 16, 23, 17, 17, 15],
    "H": [17, 17, 17, 31, 17, 17, 17],
    "I": [14, 4, 4, 4, 4, 4, 14],
    "J": [7, 2, 2, 2, 18, 18, 12],
    "K": [17, 18, 20, 24, 20, 18, 17],
    "L": [16, 16, 16, 16, 16, 16, 31],
    "M": [17, 27, 21, 21, 17, 17, 17],
    "N": [17, 25, 21, 19, 17, 17, 17],
    "O": [14, 17, 17, 17, 17, 17, 14],
    "P": [30, 17, 17, 30, 16, 16, 16],
    "Q": [14, 17, 17, 17, 21, 18, 13],
    "R": [30, 17, 17, 30, 20, 18, 17],
    "S": [15, 16, 16, 14, 1, 1, 30],
    "T": [31, 4, 4, 4, 4, 4, 4],
    "U": [17, 17, 17, 17, 17, 17, 14],
    "V": [17, 17, 17, 17, 17, 10, 4],
    "W": [17, 17, 17, 21, 21, 27, 17],
    "X": [17, 17, 10, 4, 10, 17, 17],
    "Y": [17, 17, 10, 4, 4, 4, 4],
    "Z": [31, 1, 2, 4, 8, 16, 31],
}


def _qform_to_affine(quatern_b, quatern_c, quatern_d, qoffset_x, qoffset_y, qoffset_z, pixdim):
    b, c, d = float(quatern_b), float(quatern_c), float(quatern_d)
    a_sq = 1.0 - (b * b + c * c + d * d)
    a = math.sqrt(a_sq) if a_sq > 0.0 else 0.0
    R = np.array([
        [a * a + b * b - c * c - d * d, 2.0 * (b * c - a * d), 2.0 * (b * d + a * c)],
        [2.0 * (b * c + a * d), a * a + c * c - b * b - d * d, 2.0 * (c * d - a * b)],
        [2.0 * (b * d - a * c), 2.0 * (c * d + a * b), a * a + d * d - b * b - c * c],
    ], dtype=np.float64)
    qfac = -1.0 if pixdim[0] < 0.0 else 1.0
    sx, sy, sz = float(pixdim[1]), float(pixdim[2]), float(pixdim[3]) * qfac
    aff = np.eye(4, dtype=np.float64)
    aff[:3, 0] = R[:, 0] * sx
    aff[:3, 1] = R[:, 1] * sy
    aff[:3, 2] = R[:, 2] * sz
    aff[:3, 3] = [float(qoffset_x), float(qoffset_y), float(qoffset_z)]
    return aff


def _parse_nifti_header(hdr, path):
    """Parse a 348-byte NIfTI-1 header buffer into geometry and payload metadata."""
    if len(hdr) < 348:
        raise ValueError("NIfTI file too small (<348 bytes): {0}".format(path))

    sizeof_hdr = struct.unpack("<i", hdr[0:4])[0]
    endian = "<" if sizeof_hdr == 348 else ">"
    sizeof_hdr = struct.unpack(endian + "i", hdr[0:4])[0]
    if sizeof_hdr != 348:
        raise ValueError("Unsupported NIfTI header size {0} in {1}".format(sizeof_hdr, path))

    dims = struct.unpack(endian + "8h", hdr[40:56])
    ndim = int(dims[0])
    datatype = struct.unpack(endian + "h", hdr[70:72])[0]
    pixdim = struct.unpack(endian + "8f", hdr[76:108])
    vox_offset = int(struct.unpack(endian + "f", hdr[108:112])[0])
    scl_slope, scl_inter = struct.unpack(endian + "2f", hdr[112:120])
    qform_code, sform_code = struct.unpack(endian + "2h", hdr[252:256])
    quatern = struct.unpack(endian + "6f", hdr[256:280])
    srow_x = struct.unpack(endian + "4f", hdr[280:296])
    srow_y = struct.unpack(endian + "4f", hdr[296:312])
    srow_z = struct.unpack(endian + "4f", hdr[312:328])

    if datatype not in _NIFTI_DTYPES:
        raise ValueError("Unsupported NIfTI datatype {0} in {1}".format(datatype, path))

    if ndim < 3 or ndim > 4:
        raise ValueError("Expected 3D or 4D NIfTI, got ndim={0} in {1}".format(ndim, path))

    shape = tuple(int(dims[i]) for i in range(1, ndim + 1))
    # Squeeze degenerate 4th dim of size 1
    if len(shape) == 4 and shape[3] == 1:
        shape = shape[:3]

    if sform_code > 0:
        affine = np.array([
            list(srow_x),
            list(srow_y),
            list(srow_z),
            [0.0, 0.0, 0.0, 1.0],
        ], dtype=np.float64)
    elif qform_code > 0:
        affine = _qform_to_affine(
            quatern[0], quatern[1], quatern[2],
            quatern[3], quatern[4], quatern[5],
            pixdim,
        )
    else:
        affine = np.diag([abs(pixdim[1]) or 1.0, abs(pixdim[2]) or 1.0, abs(pixdim[3]) or 1.0, 1.0])

    zooms = (
        float(np.linalg.norm(affine[:3, 0])),
        float(np.linalg.norm(affine[:3, 1])),
        float(np.linalg.norm(affine[:3, 2])),
    )
    return {
        "endian": endian,
        "datatype": datatype,
        "vox_offset": vox_offset,
        "scl_slope": scl_slope,
        "scl_inter": scl_inter,
        "shape": shape,
        "affine": affine,
        "zooms": zooms,
    }


def read_nifti_header(path):
    """Read only the 348-byte NIfTI-1 header (.nii or .nii.gz) without decompressing voxel data.

    Returns dict: {"affine": 4x4 RAS ndarray, "zooms": (dx, dy, dz), "shape": tuple}
    """
    opener = gzip.open if path.lower().endswith(".gz") else open
    with opener(path, "rb") as fh:
        hdr = fh.read(348)
    meta = _parse_nifti_header(hdr, path)
    return {
        "affine": meta["affine"],
        "zooms": meta["zooms"],
        "shape": meta["shape"],
    }


def read_nifti(path):
    """Read a 3D or 4D NIfTI-1 file (.nii or .nii.gz).

    Returns dict: {"data": ndarray (float64), "affine": 4x4 RAS ndarray, "zooms": (dx, dy, dz), "shape": tuple}
    """
    opener = gzip.open if path.lower().endswith(".gz") else open
    with opener(path, "rb") as fh:
        hdr = fh.read(348)
        meta = _parse_nifti_header(hdr, path)
        offset = max(348, meta["vox_offset"])
        if offset > 348:
            skip = fh.read(offset - 348)
            if len(skip) < offset - 348:
                raise ValueError("NIfTI file truncated before voxel data: {0}".format(path))
        dt = np.dtype(_NIFTI_DTYPES[meta["datatype"]]).newbyteorder(meta["endian"])
        n_vox = 1
        for s in meta["shape"]:
            n_vox *= s
        n_bytes = n_vox * dt.itemsize
        raw = fh.read(n_bytes)

    if len(raw) < n_bytes:
        raise ValueError(
            "NIfTI voxel payload truncated ({0} < {1} bytes): {2}".format(len(raw), n_bytes, path)
        )

    # NIfTI stores data in Fortran order (x fastest); copy into float64 and release raw buffer immediately.
    arr = np.frombuffer(raw, dtype=dt, count=n_vox)
    data = arr.reshape(meta["shape"], order="F").astype(np.float64)
    del arr, raw

    scl_slope = meta["scl_slope"]
    scl_inter = meta["scl_inter"]
    if math.isfinite(scl_slope) and scl_slope != 0.0:
        inter = scl_inter if math.isfinite(scl_inter) else 0.0
        if scl_slope != 1.0:
            data *= float(scl_slope)
        if inter != 0.0:
            data += float(inter)

    return {"data": data, "affine": meta["affine"], "zooms": meta["zooms"], "shape": data.shape}


def align_slice_orientation(arr, iop, ipp, pixel_spacing, src_iop=None, tol=0.9):
    """Align a 2D slice pixel array + DICOM IOP/IPP/PixelSpacing to match a source/standard plane.

    Gates on the slice normal: aligns to `src_iop` only when `src_iop` is provided and
    `|n_out . n_src| >= tol`; otherwise aligns to standard clinical LPS orientation for the
    output slice plane (axial: +X/+Y, coronal: +X/-Z, sagittal: +Y/-Z). Preserves exact
    physical 3D patient coordinate of every pixel (zero interpolation).
    """
    arr = np.asarray(arr)
    r = np.array([float(x) for x in iop[:3]], dtype=np.float64)
    c = np.array([float(x) for x in iop[3:6]], dtype=np.float64)
    p = np.array([float(x) for x in ipp[:3]], dtype=np.float64)
    rs = float(pixel_spacing[0])  # DICOM PixelSpacing = [row_spacing, col_spacing]
    cs = float(pixel_spacing[1])
    n = np.cross(r, c)

    use_src = False
    if src_iop is not None and len(src_iop) >= 6:
        sr = np.array([float(x) for x in src_iop[:3]], dtype=np.float64)
        sc = np.array([float(x) for x in src_iop[3:6]], dtype=np.float64)
        if abs(float(np.dot(n, np.cross(sr, sc)))) >= float(tol):
            tr, tc = sr, sc
            use_src = True

    if not use_src:
        dom = int(np.argmax(np.abs(n)))
        if dom == 2:
            tr = np.array([1.0, 0.0, 0.0], dtype=np.float64)
            tc = np.array([0.0, 1.0, 0.0], dtype=np.float64)
        elif dom == 1:
            tr = np.array([1.0, 0.0, 0.0], dtype=np.float64)
            tc = np.array([0.0, 0.0, -1.0], dtype=np.float64)
        else:
            tr = np.array([0.0, 1.0, 0.0], dtype=np.float64)
            tc = np.array([0.0, 0.0, -1.0], dtype=np.float64)

    if (
        abs(float(np.dot(c, tr))) + abs(float(np.dot(r, tc)))
        > abs(float(np.dot(r, tr))) + abs(float(np.dot(c, tc)))
    ):
        arr = arr.T
        r, c = c, r
        rs, cs = cs, rs

    rows, cols = arr.shape[:2]
    if float(np.dot(r, tr)) < 0.0:
        arr = arr[:, ::-1]
        p = p + float(cols - 1) * cs * r
        r = -r
    if float(np.dot(c, tc)) < 0.0:
        arr = arr[::-1, :]
        p = p + float(rows - 1) * rs * c
        c = -c

    return np.ascontiguousarray(arr), np.concatenate([r, c]), p, (rs, cs)


def _sample_volume_3d(vol_3d, vx, vy, vz, in_bounds, order=1, fill_value=0.0):
    """Sample a 3D volume at fractional voxel coordinates with half-voxel edge clamping.

    Uses SciPy `map_coordinates` when available and falls back to exact pure-NumPy
    nearest-neighbor (order=0) or trilinear (order=1) interpolation when SciPy is absent
    (e.g. GE MR30.1).
    """
    nx, ny, nz = vol_3d.shape
    vx_c = np.clip(vx, 0.0, float(max(0, nx - 1)))
    vy_c = np.clip(vy, 0.0, float(max(0, ny - 1)))
    vz_c = np.clip(vz, 0.0, float(max(0, nz - 1)))

    if ndimage is not None:
        coords = np.array([vx_c.ravel(), vy_c.ravel(), vz_c.ravel()], dtype=np.float64)
        sampled = ndimage.map_coordinates(vol_3d, coords, order=order, mode="nearest").reshape(vx.shape)
        return np.where(in_bounds, sampled, fill_value)

    if int(order) == 0:
        ix = np.clip(np.floor(vx_c + 0.5).astype(np.int64), 0, nx - 1)
        iy = np.clip(np.floor(vy_c + 0.5).astype(np.int64), 0, ny - 1)
        iz = np.clip(np.floor(vz_c + 0.5).astype(np.int64), 0, nz - 1)
        return np.where(in_bounds, vol_3d[ix, iy, iz], fill_value)

    x0 = np.floor(vx_c).astype(np.int64)
    y0 = np.floor(vy_c).astype(np.int64)
    z0 = np.floor(vz_c).astype(np.int64)
    x1 = np.minimum(x0 + 1, nx - 1)
    y1 = np.minimum(y0 + 1, ny - 1)
    z1 = np.minimum(z0 + 1, nz - 1)
    dx = vx_c - x0
    dy = vy_c - y0
    dz = vz_c - z0
    c00 = vol_3d[x0, y0, z0] * (1.0 - dx) + vol_3d[x1, y0, z0] * dx
    c01 = vol_3d[x0, y0, z1] * (1.0 - dx) + vol_3d[x1, y0, z1] * dx
    c10 = vol_3d[x0, y1, z0] * (1.0 - dx) + vol_3d[x1, y1, z0] * dx
    c11 = vol_3d[x0, y1, z1] * (1.0 - dx) + vol_3d[x1, y1, z1] * dx
    c0 = c00 * (1.0 - dy) + c10 * dy
    c1 = c01 * (1.0 - dy) + c11 * dy
    sampled = c0 * (1.0 - dz) + c1 * dz
    return np.where(in_bounds, sampled, fill_value)


def _resample_volume_to_dicom_slice(vol_3d, inv_affine, ds, order=1, fill_value=0.0):
    """Sample a 3D NIfTI volume (RAS) onto a DICOM slice's exact physical LPS grid."""
    rows = int(ds.Rows)
    cols = int(ds.Columns)
    ipp = np.array([float(x) for x in ds.ImagePositionPatient], dtype=np.float64)
    iop = np.array([float(x) for x in ds.ImageOrientationPatient], dtype=np.float64)
    row_vec = iop[0:3]  # along increasing column j
    col_vec = iop[3:6]  # along increasing row i
    ps = [float(x) for x in ds.PixelSpacing]
    row_sp, col_sp = ps[0], ps[1]

    ii = np.arange(rows, dtype=np.float64)[:, None]  # (R, 1)
    jj = np.arange(cols, dtype=np.float64)[None, :]  # (1, C)

    # Physical LPS coordinates of every pixel (R, C, 3)
    lps_x = ipp[0] + jj * (col_sp * row_vec[0]) + ii * (row_sp * col_vec[0])
    lps_y = ipp[1] + jj * (col_sp * row_vec[1]) + ii * (row_sp * col_vec[1])
    lps_z = ipp[2] + jj * (col_sp * row_vec[2]) + ii * (row_sp * col_vec[2])

    # LPS -> RAS: negate X and Y
    ras_x = -lps_x
    ras_y = -lps_y
    ras_z = lps_z

    vx = inv_affine[0, 0] * ras_x + inv_affine[0, 1] * ras_y + inv_affine[0, 2] * ras_z + inv_affine[0, 3]
    vy = inv_affine[1, 0] * ras_x + inv_affine[1, 1] * ras_y + inv_affine[1, 2] * ras_z + inv_affine[1, 3]
    vz = inv_affine[2, 0] * ras_x + inv_affine[2, 1] * ras_y + inv_affine[2, 2] * ras_z + inv_affine[2, 3]

    nx, ny, nz = vol_3d.shape
    in_bounds = (
        (vx >= -0.5) & (vx <= nx - 0.5)
        & (vy >= -0.5) & (vy <= ny - 0.5)
        & (vz >= -0.5) & (vz <= nz - 0.5)
    )
    sampled = _sample_volume_3d(vol_3d, vx, vy, vz, in_bounds, order=order, fill_value=fill_value)
    return sampled, int(in_bounds.sum()), int(rows * cols)


def _count_nonzero_slices(slices, check_finite=False):
    """Count non-zero voxels across 2D slices without stacking a full 3D/4D copy."""
    total = 0
    for sl in slices:
        if check_finite:
            total += int(np.count_nonzero(np.isfinite(sl) & (sl != 0.0)))
        else:
            total += int(np.count_nonzero(sl))
    return total


def _encode_pixels_and_window(slices_f64, encoding, fixed_slope=None, ucum_unit=None):
    """Convert float64 2D slices into GE-friendly 12-bit/16-bit uint16 arrays + DICOM display metadata."""
    raw_stacked = np.stack(slices_f64, axis=0)
    finite_mask = np.isfinite(raw_stacked)
    if np.all(finite_mask):
        stacked = raw_stacked
    elif not np.any(finite_mask):
        stacked = np.zeros_like(raw_stacked)
    else:
        stacked = np.where(finite_mask, raw_stacked, 0.0)

    if encoding == "label-map":
        rounded = np.clip(np.rint(stacked), 0.0, 65535.0).astype(np.uint16)
        vmax = int(rounded.max())
        bits_stored = 12 if vmax <= 4095 else 16
        wc = max(1, vmax // 2) if vmax > 0 else 1
        ww = max(1, vmax) if vmax > 0 else 2
        meta = {
            "BitsAllocated": 16,
            "BitsStored": bits_stored,
            "HighBit": bits_stored - 1,
            "PixelRepresentation": 0,
            "RescaleSlope": None,
            "RescaleIntercept": None,
            "RescaleType": None,
            "WindowCenter": str(wc),
            "WindowWidth": str(ww),
        }
        return [rounded[i] for i in range(rounded.shape[0])], meta

    if encoding == "quantitative-map":
        if fixed_slope is not None:
            slope = float(fixed_slope)
            u16 = np.clip(np.rint(stacked / slope), 0.0, 65535.0).astype(np.uint16)
            nz = stacked[stacked > 0]
            if nz.size > 0:
                lo, hi = float(np.percentile(nz, 2)), float(np.percentile(nz, 98))
            else:
                lo, hi = 0.0, 100.0
            wc = max(1.0, (lo + hi) * 0.5)
            ww = max(1.0, hi - lo)
            meta = {
                "BitsAllocated": 16,
                "BitsStored": 16,
                "HighBit": 15,
                "PixelRepresentation": 0,
                "RescaleSlope": "{0:g}".format(slope),
                "RescaleIntercept": "0",
                "RescaleType": ucum_unit or "US",
                "WindowCenter": "{0:.1f}".format(wc),
                "WindowWidth": "{0:.1f}".format(ww),
            }
            return [u16[i] for i in range(u16.shape[0])], meta
        unit_norm = (ucum_unit or "").strip()
        if not unit_norm:
            raise ValueError("quantitative-map encoding without fixed_slope requires a non-empty ucum_unit")
        finite_vals = raw_stacked[finite_mask]
        if (
            unit_norm.lower() == "10*-6"
            and finite_vals.size > 0
            and float(finite_vals.min()) >= -2.047
            and float(finite_vals.max()) <= 2.047
        ):
            # Legacy QSM susceptibility map (ppm -> 12-bit ppb offset +2048)
            u16 = np.clip(np.rint(stacked * 1000.0) + 2048.0, 0.0, 4095.0).astype(np.uint16)
            meta = {
                "BitsAllocated": 16,
                "BitsStored": 12,
                "HighBit": 11,
                "PixelRepresentation": 0,
                "RescaleSlope": "1",
                "RescaleIntercept": "-2048",
                "RescaleType": "PPB",
                "WindowCenter": "0",
                "WindowWidth": "300",
            }
            return [u16[i] for i in range(u16.shape[0])], meta
        # General dynamic 16-bit quantitative map: reserve stored 0 for non-finite/padding,
        # map finite physical [vmin, vmax] linearly onto 1..65535.
        if finite_vals.size == 0:
            u16 = np.zeros(raw_stacked.shape, dtype=np.uint16)
            slope, inter = 1.0, 0.0
            wc, ww = 0.0, 1.0
        else:
            vmin = float(finite_vals.min())
            vmax = float(finite_vals.max())
            if vmax <= vmin:
                slope = max(abs(vmin) * 1e-9, 1.0)
                inter = vmin - slope
                u16 = np.where(finite_mask, 1, 0).astype(np.uint16)
                wc = vmin
                ww = max(abs(vmin) * 0.1, 1e-6)
            else:
                slope = (vmax - vmin) / 65534.0
                inter = vmin - slope
                scaled = np.rint((stacked - inter) / slope)
                u16 = np.where(finite_mask, np.clip(scaled, 1.0, 65535.0), 0.0).astype(np.uint16)
                nz = finite_vals[finite_vals != 0.0]
                src = nz if nz.size > 0 else finite_vals
                lo, hi = float(np.percentile(src, 2)), float(np.percentile(src, 98))
                wc = (lo + hi) * 0.5
                ww = max(hi - lo, (vmax - vmin) * 1e-3, 1e-6)
        meta = {
            "BitsAllocated": 16,
            "BitsStored": 16,
            "HighBit": 15,
            "PixelRepresentation": 0,
            "PixelPaddingValue": 0,
            "RescaleSlope": "{0:.10g}".format(slope),
            "RescaleIntercept": "{0:.10g}".format(inter),
            "RescaleType": unit_norm,
            "WindowCenter": "{0:.6g}".format(wc),
            "WindowWidth": "{0:.6g}".format(ww),
            "VOILUTFunction": "LINEAR_EXACT" if ww < 1.0 else None,
            "RWVM": {
                "slope": float("{0:.10g}".format(slope)),
                "intercept": float("{0:.10g}".format(inter)),
                "ucum_code": unit_norm[:16],
            },
        }
        return [u16[i] for i in range(u16.shape[0])], meta

    # intensity-image: scale linearly into 12-bit unsigned (0..4095) with percentile window
    vmin = float(stacked.min())
    vmax = float(stacked.max())
    if vmax <= vmin:
        u16 = np.zeros(stacked.shape, dtype=np.uint16)
        wc, ww = 2048, 4095
        slope, inter = 1.0, 0.0
    elif vmin >= 0.0 and vmax <= 4095.0 and vmax >= 10.0:
        u16 = np.clip(np.rint(stacked), 0.0, 4095.0).astype(np.uint16)
        nz = u16[u16 > 0]
        if nz.size > 0:
            p2, p98 = float(np.percentile(nz, 2)), float(np.percentile(nz, 98))
            wc = max(1, int(round((p2 + p98) * 0.5)))
            ww = max(1, int(round(p98 - p2)))
        else:
            wc, ww = 500, 1000
        slope, inter = None, None
    else:
        scale = 4095.0 / (vmax - vmin)
        u16 = np.clip(np.rint((stacked - vmin) * scale), 0.0, 4095.0).astype(np.uint16)
        nz = u16[u16 > 0]
        if nz.size > 0:
            p2, p98 = float(np.percentile(nz, 2)), float(np.percentile(nz, 98))
            wc = max(1, int(round((p2 + p98) * 0.5)))
            ww = max(1, int(round(p98 - p2)))
        else:
            wc, ww = 2048, 4095
        slope, inter = None, None

    meta = {
        "BitsAllocated": 16,
        "BitsStored": 12,
        "HighBit": 11,
        "PixelRepresentation": 0,
        "RescaleSlope": "{0:.6g}".format(slope) if slope is not None else None,
        "RescaleIntercept": "{0:.6g}".format(inter) if inter is not None else None,
        "RescaleType": None,
        "WindowCenter": str(wc),
        "WindowWidth": str(ww),
    }
    return [u16[i] for i in range(u16.shape[0])], meta


def _finalize_dicom_slice(ds, pixel_u16, meta, series_uid, series_number, series_desc, image_type, derivation_desc, inst_num):
    ds.SeriesInstanceUID = series_uid
    ds.SeriesNumber = int(series_number)
    ds.SeriesDescription = series_desc[:64]
    ds.InstanceNumber = int(inst_num)
    if image_type:
        ds.ImageType = image_type.replace("/", "\\").split("\\")
    if derivation_desc:
        ds.DerivationDescription = derivation_desc[:1024]
    if not getattr(ds, "Modality", None):
        ds.Modality = "MR"

    ds.Rows = int(pixel_u16.shape[0])
    ds.Columns = int(pixel_u16.shape[1])
    ds.SamplesPerPixel = 1
    ds.PhotometricInterpretation = "MONOCHROME2"
    ds.BitsAllocated = meta["BitsAllocated"]
    ds.BitsStored = meta["BitsStored"]
    ds.HighBit = meta["HighBit"]
    ds.PixelRepresentation = meta["PixelRepresentation"]
    ds.add_new((0x7FE0, 0x0010), "OW", np.ascontiguousarray(pixel_u16, dtype=np.uint16).tobytes())

    if meta.get("RescaleSlope") is not None:
        ds.RescaleSlope = str(meta["RescaleSlope"])
        ds.RescaleIntercept = str(meta["RescaleIntercept"])
        if meta.get("RescaleType"):
            ds.RescaleType = str(meta["RescaleType"])
    else:
        for tag in ("RescaleSlope", "RescaleIntercept", "RescaleType"):
            if tag in ds:
                del ds[tag]

    if meta.get("PixelPaddingValue") is not None:
        ds.add_new((0x0028, 0x0120), "US", int(meta["PixelPaddingValue"]))
    elif (0x0028, 0x0120) in ds:
        del ds[(0x0028, 0x0120)]

    if (0x0040, 0x9096) in ds:
        del ds[(0x0040, 0x9096)]
    rwvm = meta.get("RWVM")
    if rwvm is not None:
        rwvm_item = pydicom.dataset.Dataset()
        rwvm_item.LUTLabel = (series_desc or "QUANT")[:16]
        rwvm_item.LUTExplanation = (series_desc or "Quantitative Map")[:64]
        rwvm_item.RealWorldValueFirstValueMapped = 1
        rwvm_item.RealWorldValueLastValueMapped = 65535
        rwvm_item.RealWorldValueSlope = float(rwvm["slope"])
        rwvm_item.RealWorldValueIntercept = float(rwvm["intercept"])
        unit_item = pydicom.dataset.Dataset()
        unit_item.CodeValue = str(rwvm["ucum_code"])
        unit_item.CodingSchemeDesignator = "UCUM"
        unit_item.CodeMeaning = str(rwvm["ucum_code"])
        rwvm_item.MeasurementUnitsCodeSequence = pydicom.sequence.Sequence([unit_item])
        ds.RealWorldValueMappingSequence = pydicom.sequence.Sequence([rwvm_item])

    if meta.get("VOILUTFunction"):
        ds.VOILUTFunction = str(meta["VOILUTFunction"])
    elif "VOILUTFunction" in ds:
        del ds["VOILUTFunction"]

    ds.WindowCenter = str(meta["WindowCenter"])
    ds.WindowWidth = str(meta["WindowWidth"])
    ds.add_new((0x0028, 0x0106), "US", int(pixel_u16.min()))
    ds.add_new((0x0028, 0x0107), "US", int(pixel_u16.max()))

    new_sop_uid = generate_uid()
    ds.SOPInstanceUID = new_sop_uid
    if not hasattr(ds, "file_meta") or ds.file_meta is None:
        ds.file_meta = pydicom.dataset.FileMetaDataset()
    ds.file_meta.MediaStorageSOPClassUID = ds.SOPClassUID
    ds.file_meta.MediaStorageSOPInstanceUID = new_sop_uid
    ds.file_meta.TransferSyntaxUID = ExplicitVRLittleEndian
    ds.file_meta.ImplementationClassUID = pydicom.uid.PYDICOM_IMPLEMENTATION_UID
    ds.is_little_endian = True
    ds.is_implicit_VR = False


def write_nifti_to_classic_dicoms(
    nifti_path,
    reference_dicom_files,
    dest_dir,
    series_number,
    series_description,
    encoding="intensity-image",
    grid_mode="source-slices",
    image_type="DERIVED\\PRIMARY\\OTHER",
    derivation_description="",
    fixed_slope=None,
    ucum_unit=None,
    min_in_bounds_percent=50.0,
    require_nonzero_voxels=True,
):
    """Convert a 3D or 4D NIfTI volume to Classic MR DICOMs aligned to GE reference DICOMs."""
    os.makedirs(dest_dir, exist_ok=True)
    nii = read_nifti(nifti_path)
    data = nii["data"]
    affine = nii["affine"]
    inv_affine = np.linalg.inv(affine)
    series_uid = generate_uid()

    # Load and sort reference DICOM headers (pixel arrays are completely overwritten)
    ref_datasets = []
    for p in reference_dicom_files:
        ds = pydicom.dcmread(p, stop_before_pixels=True)
        inst = int(getattr(ds, "InstanceNumber", 0))
        z = float(ds.ImagePositionPatient[2]) if hasattr(ds, "ImagePositionPatient") else float(inst)
        ref_datasets.append((inst, z, p, ds))
    ref_datasets.sort(key=lambda x: (x[0], x[1], x[2]))

    if not ref_datasets:
        raise RuntimeError("No reference DICOM files provided.")

    order = 0 if encoding == "label-map" else 1

    if data.ndim == 4 and data.shape[3] == 1:
        data = data[:, :, :, 0]

    if encoding == "dwi-4d" and data.ndim != 4:
        raise RuntimeError(
            "Expected 4D output volume for encoding='dwi-4d', got {0}D ({1})".format(data.ndim, data.shape)
        )

    fill_value = np.nan if encoding == "quantitative-map" else 0.0

    # 4D DWI handling
    if data.ndim == 4:
        nt = data.shape[3]
        n_ref = len(ref_datasets)
        if n_ref % nt != 0:
            raise RuntimeError(
                "4D NIfTI has {0} volumes, which does not evenly divide {1} reference DICOM slices.".format(
                    nt, n_ref
                )
            )
        slices_per_vol = n_ref // nt
        all_f64 = []
        total_in = 0
        total_vox = 0
        for t in range(nt):
            vol_3d = data[:, :, :, t]
            for s in range(slices_per_vol):
                ds = ref_datasets[t * slices_per_vol + s][3]
                sl, ib, tv = _resample_volume_to_dicom_slice(vol_3d, inv_affine, ds, order=order, fill_value=fill_value)
                all_f64.append(sl)
                total_in += ib
                total_vox += tv
        coverage = 100.0 * total_in / max(1, total_vox)
        if coverage < float(min_in_bounds_percent):
            raise RuntimeError("4D output coverage {0:.1f}% < minimum {1}%".format(coverage, min_in_bounds_percent))
        u16_list, meta = _encode_pixels_and_window(all_f64, encoding, fixed_slope=fixed_slope, ucum_unit=ucum_unit)
        if encoding == "quantitative-map":
            nz_count = _count_nonzero_slices(all_f64, check_finite=True)
        else:
            nz_count = _count_nonzero_slices(u16_list)
        del all_f64
        if require_nonzero_voxels and nz_count == 0:
            raise RuntimeError("4D output volume is all-zero; refusing to publish blank series.")
        written = []
        for idx, ((_, _, _, ref_ds), u16) in enumerate(zip(ref_datasets, u16_list), 1):
            out_ds = ref_ds.copy()
            _finalize_dicom_slice(
                out_ds, u16, meta, series_uid, series_number, series_description,
                image_type, derivation_description, idx,
            )
            dst = os.path.join(dest_dir, "IM_{0:05d}.dcm".format(idx))
            out_ds.save_as(dst, write_like_original=False)
            written.append(dst)
        return {
            "series_uid": series_uid,
            "series_number": int(series_number),
            "series_description": series_description,
            "written_files": written,
            "coverage_percent": coverage,
            "nonzero_voxels": nz_count,
            "nifti_data": data,
            "nifti_zooms": nii["zooms"],
        }

    # 3D nifti-grid mode (e.g., SynthSR 1mm isotropic)
    if grid_mode == "nifti-grid":
        nx, ny, nz = data.shape
        # Convert NIfTI RAS affine to DICOM LPS vectors
        lps_aff = affine.copy()
        lps_aff[0, :] *= -1.0
        lps_aff[1, :] *= -1.0
        dx = float(np.linalg.norm(lps_aff[:3, 0])) or 1.0
        dy = float(np.linalg.norm(lps_aff[:3, 1])) or 1.0
        dz = float(np.linalg.norm(lps_aff[:3, 2])) or 1.0
        row_dir = lps_aff[:3, 0] / dx  # along x (columns)
        col_dir = lps_aff[:3, 1] / dy  # along y (rows)
        raw_iop = np.concatenate([row_dir, col_dir])
        template_ds = ref_datasets[0][3]
        src_iop = getattr(template_ds, "ImageOrientationPatient", None)

        aligned_slices = []
        aligned_geoms = []
        for k in range(nz):
            origin = lps_aff[:3, 3] + float(k) * lps_aff[:3, 2]
            sl_raw = data[:, :, k].T  # (ny, nx)
            sl_al, iop_al, ipp_al, ps_al = align_slice_orientation(
                sl_raw, raw_iop, origin, (dy, dx), src_iop=src_iop
            )
            aligned_slices.append(sl_al)
            aligned_geoms.append((iop_al, ipp_al, ps_al))

        u16_list, meta = _encode_pixels_and_window(aligned_slices, encoding, fixed_slope=fixed_slope, ucum_unit=ucum_unit)
        if encoding == "quantitative-map":
            nz_count = _count_nonzero_slices(aligned_slices, check_finite=True)
        else:
            nz_count = _count_nonzero_slices(u16_list)
        del aligned_slices
        if require_nonzero_voxels and nz_count == 0:
            raise RuntimeError("Output volume is all-zero; refusing to publish blank series.")

        new_for_uid = generate_uid()
        written = []
        for k in range(nz):
            out_ds = template_ds.copy()
            iop_al, ipp_al, ps_al = aligned_geoms[k]
            out_ds.ImagePositionPatient = ["{0:.6f}".format(float(v)) for v in ipp_al]
            out_ds.ImageOrientationPatient = ["{0:.6f}".format(float(v)) for v in iop_al]
            out_ds.PixelSpacing = ["{0:.6f}".format(float(ps_al[0])), "{0:.6f}".format(float(ps_al[1]))]
            out_ds.SliceThickness = "{0:.6f}".format(dz)
            out_ds.SpacingBetweenSlices = "{0:.6f}".format(dz)
            sl_norm = np.cross(iop_al[:3], iop_al[3:6])
            out_ds.SliceLocation = "{0:.6f}".format(float(np.dot(ipp_al, sl_norm)))
            out_ds.FrameOfReferenceUID = new_for_uid
            _finalize_dicom_slice(
                out_ds, u16_list[k], meta, series_uid, series_number, series_description,
                image_type, derivation_description, k + 1,
            )
            dst = os.path.join(dest_dir, "IM_{0:05d}.dcm".format(k + 1))
            out_ds.save_as(dst, write_like_original=False)
            written.append(dst)

        return {
            "series_uid": series_uid,
            "series_number": int(series_number),
            "series_description": series_description,
            "written_files": written,
            "coverage_percent": 100.0,
            "nonzero_voxels": nz_count,
            "nifti_data": data,
            "nifti_zooms": nii["zooms"],
        }

    # Default 3D source-slices mode: resample physically onto each unique spatial reference DICOM slice.
    # If reference DICOMs come from a multi-volume 4D acquisition (e.g. DWI -> 3D FA/MD/ICVF map),
    # deduplicate by physical plane (ImagePositionPatient within 0.05 mm and ImageOrientationPatient
    # within 1e-3) using a 0.1 mm spatial hash bucket (checking all 27 neighboring 3D buckets) so
    # deduplication stays O(N) without missing jittered positions across rounding boundaries.
    unique_refs = []
    seen_plane_buckets = {}
    _IPP_TOL = 0.05
    _IOP_TOL = 1e-3
    _BUCKET_SCALE = 10.0  # 0.1 mm cells (> _IPP_TOL, so any match within 0.05 mm lies in a +/-1 neighbor)
    for entry in ref_datasets:
        ref_ds = entry[3]
        ipp_raw = getattr(ref_ds, "ImagePositionPatient", None)
        iop_raw = getattr(ref_ds, "ImageOrientationPatient", None)
        if ipp_raw is not None and len(ipp_raw) == 3 and iop_raw is not None and len(iop_raw) == 6:
            ipp_v = np.array([float(x) for x in ipp_raw], dtype=np.float64)
            iop_v = np.array([float(x) for x in iop_raw], dtype=np.float64)
            if np.all(np.isfinite(ipp_v)) and np.all(np.isfinite(iop_v)):
                bx = int(math.floor(ipp_v[0] * _BUCKET_SCALE))
                by = int(math.floor(ipp_v[1] * _BUCKET_SCALE))
                bz = int(math.floor(ipp_v[2] * _BUCKET_SCALE))
                is_dup = False
                for dx in (-1, 0, 1):
                    for dy in (-1, 0, 1):
                        for dz in (-1, 0, 1):
                            bucket = seen_plane_buckets.get((bx + dx, by + dy, bz + dz))
                            if not bucket:
                                continue
                            for prev_ipp, prev_iop in bucket:
                                if (
                                    np.linalg.norm(ipp_v - prev_ipp) <= _IPP_TOL
                                    and np.max(np.abs(iop_v - prev_iop)) <= _IOP_TOL
                                ):
                                    is_dup = True
                                    break
                            if is_dup:
                                break
                        if is_dup:
                            break
                    if is_dup:
                        break
                if is_dup:
                    continue
                seen_plane_buckets.setdefault((bx, by, bz), []).append((ipp_v, iop_v))
        unique_refs.append(entry)
    collapsed_from_4d = len(unique_refs) < len(ref_datasets)
    ref_datasets = unique_refs

    slices_f64 = []
    total_in = 0
    total_vox = 0
    for _, _, _, ref_ds in ref_datasets:
        sl, ib, tv = _resample_volume_to_dicom_slice(data, inv_affine, ref_ds, order=order, fill_value=fill_value)
        slices_f64.append(sl)
        total_in += ib
        total_vox += tv

    coverage = 100.0 * total_in / max(1, total_vox)
    if coverage < float(min_in_bounds_percent):
        raise RuntimeError(
            "Output covered only {0:.1f}% of source pixels in LPS space (min {1}%).".format(
                coverage, min_in_bounds_percent
            )
        )

    u16_list, meta = _encode_pixels_and_window(slices_f64, encoding, fixed_slope=fixed_slope, ucum_unit=ucum_unit)
    if encoding == "quantitative-map":
        nz_count = _count_nonzero_slices(slices_f64, check_finite=True)
    else:
        nz_count = _count_nonzero_slices(u16_list)
    del slices_f64
    if require_nonzero_voxels and nz_count == 0:
        raise RuntimeError("Output volume is all-zero; refusing to publish blank series.")

    _DWI_3D_STRIP_TAGS = (
        (0x0018, 0x9075),  # DiffusionDirectionality
        (0x0018, 0x9076),  # DiffusionGradientDirectionSequence
        (0x0018, 0x9087),  # DiffusionBValue
        (0x0018, 0x9089),  # DiffusionGradientOrientation
        (0x0018, 0x9601),  # DiffusionBMatrixSequence
        (0x0020, 0x0100),  # TemporalPositionIdentifier
        (0x0020, 0x0105),  # NumberOfTemporalPositions
        (0x0020, 0x1002),  # ImagesInAcquisition
        (0x0043, 0x1039),  # GE Diffusion b-value
        (0x0019, 0x10BB),  # GE Diffusion gradient X
        (0x0019, 0x10BC),  # GE Diffusion gradient Y
        (0x0019, 0x10BD),  # GE Diffusion gradient Z
    )

    written = []
    for idx, ((_, _, _, ref_ds), u16) in enumerate(zip(ref_datasets, u16_list), 1):
        out_ds = ref_ds.copy()
        if collapsed_from_4d:
            for tag in _DWI_3D_STRIP_TAGS:
                if tag in out_ds:
                    del out_ds[tag]
        if not require_nonzero_voxels and encoding == "label-map":
            out_ds.ImageComments = "NONZERO_VOXELS={0}".format(nz_count)
        _finalize_dicom_slice(
            out_ds, u16, meta, series_uid, series_number, series_description,
            image_type, derivation_description, idx,
        )
        dst = os.path.join(dest_dir, "IM_{0:05d}.dcm".format(idx))
        out_ds.save_as(dst, write_like_original=False)
        written.append(dst)

    return {
        "series_uid": series_uid,
        "series_number": int(series_number),
        "series_description": series_description,
        "written_files": written,
        "coverage_percent": coverage,
        "nonzero_voxels": nz_count,
        "nifti_data": data,
        "nifti_zooms": nii["zooms"],
    }


def _draw_text(canvas, x, y, text, value=3800, scale=2):
    cx = x
    for ch in text.upper():
        glyph = _FONT_5X7.get(ch, _FONT_5X7[" "])
        for row_idx, bits in enumerate(glyph):
            for col_idx in range(5):
                if bits & (1 << (4 - col_idx)):
                    y0 = y + row_idx * scale
                    x0 = cx + col_idx * scale
                    canvas[y0:y0 + scale, x0:x0 + scale] = value
        cx += 6 * scale


def _fit_panel(img_2d, size=150):
    arr = np.asarray(img_2d, dtype=np.float64)
    vmax = float(arr.max())
    if vmax > 0.0:
        arr = np.clip(arr / vmax * 3600.0, 0.0, 3600.0)
    h, w = arr.shape
    scale = min(float(size) / max(1, h), float(size) / max(1, w))
    if ndimage is not None:
        zoomed = ndimage.zoom(arr, (scale, scale), order=0)
    else:
        zh = max(1, int(round(h * scale)))
        zw = max(1, int(round(w * scale)))
        yi = np.clip(np.floor(np.linspace(0.0, max(0, h - 1), zh) + 0.5).astype(np.int64), 0, max(0, h - 1))
        xi = np.clip(np.floor(np.linspace(0.0, max(0, w - 1), zw) + 0.5).astype(np.int64), 0, max(0, w - 1))
        zoomed = arr[np.ix_(yi, xi)]
    panel = np.zeros((size, size), dtype=np.uint16)
    zh, zw = zoomed.shape[:2]
    y0 = max(0, (size - zh) // 2)
    x0 = max(0, (size - zw) // 2)
    panel[y0:y0 + min(zh, size), x0:x0 + min(zw, size)] = zoomed[:size, :size].astype(np.uint16)
    return panel


def write_burned_in_qc_report(
    label_volume,
    zooms,
    reference_dicom_file,
    dest_dir,
    series_number,
    series_description,
    title_text,
    extra_lines=None,
):
    """Render a 512x512 derived-pixels-only 3-view radiological QC report Classic MR DICOM."""
    os.makedirs(dest_dir, exist_ok=True)
    vol = np.asarray(label_volume, dtype=np.float64)
    nx, ny, nz = vol.shape[:3]
    nz_coords = np.argwhere(vol > 0)
    if nz_coords.size > 0:
        cx, cy, cz = [int(round(v)) for v in nz_coords.mean(axis=0)]
    else:
        cx, cy, cz = nx // 2, ny // 2, nz // 2

    canvas = np.full((512, 512), 200, dtype=np.uint16)
    _draw_text(canvas, 16, 16, title_text[:38], value=4000, scale=2)

    voxel_vol_ml = float(zooms[0] * zooms[1] * zooms[2]) / 1000.0
    nz_vox = int(np.count_nonzero(vol > 0))
    total_ml = nz_vox * voxel_vol_ml
    uniq = sorted(int(v) for v in np.unique(np.rint(vol)) if int(v) > 0)

    _draw_text(canvas, 16, 46, "NONZERO VOXELS: {0}  VOL: {1:.2f} ML".format(nz_vox, total_ml), value=3400, scale=1)
    _draw_text(canvas, 16, 62, "DISTINCT LABELS: {0}  GRID: {1}X{2}X{3}".format(len(uniq), nx, ny, nz), value=3400, scale=1)

    # 3 orthogonal views of derived labels (zero source MR pixels)
    ax_img = np.rot90(vol[:, :, max(0, min(nz - 1, cz))])
    cor_img = np.rot90(vol[:, max(0, min(ny - 1, cy)), :])
    sag_img = np.rot90(vol[max(0, min(nx - 1, cx)), :, :])

    panels = [("AXIAL", ax_img), ("CORONAL", cor_img), ("SAGITTAL", sag_img)]
    for idx, (lbl, pimg) in enumerate(panels):
        px = 14 + idx * 164
        py = 110
        _draw_text(canvas, px + 36, py - 16, lbl, value=3800, scale=1)
        canvas[py:py + 150, px:px + 150] = _fit_panel(pimg, size=150)

    y_line = 290
    lines = list(extra_lines or [])
    if not lines:
        lines.append("DERIVED SEGMENTATION QC SUMMARY (NO SOURCE PIXELS)")
        for lbl_id in uniq[:8]:
            cnt = int(np.count_nonzero(np.rint(vol) == lbl_id))
            lines.append("LABEL {0:3d}: {1:7d} VOX ({2:6.2f} ML)".format(lbl_id, cnt, cnt * voxel_vol_ml))
    for ln in lines[:12]:
        _draw_text(canvas, 16, y_line, ln[:78], value=3500, scale=1)
        y_line += 16

    ref_ds = pydicom.dcmread(reference_dicom_file, stop_before_pixels=True)
    out_ds = ref_ds.copy()
    series_uid = generate_uid()
    meta = {
        "BitsAllocated": 16,
        "BitsStored": 12,
        "HighBit": 11,
        "PixelRepresentation": 0,
        "RescaleSlope": None,
        "RescaleIntercept": None,
        "RescaleType": None,
        "WindowCenter": "2048",
        "WindowWidth": "4095",
    }
    out_ds.BurnedInAnnotation = "YES"
    out_ds.PixelSpacing = ["1.0", "1.0"]
    out_ds.SliceThickness = "1.0"
    _finalize_dicom_slice(
        out_ds,
        canvas,
        meta,
        series_uid,
        series_number,
        series_description,
        "DERIVED\\SECONDARY\\OTHER\\QC_REPORT",
        "Derived-pixels-only 512x512 Neurodesk QC summary",
        1,
    )
    dst = os.path.join(dest_dir, "QC_00001.dcm")
    out_ds.save_as(dst, write_like_original=False)
    return {
        "series_uid": series_uid,
        "series_number": int(series_number),
        "series_description": series_description,
        "written_files": [dst],
    }
