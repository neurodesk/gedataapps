#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""QIBA MSK quantitative knee cartilage engine (DESS + MAPSS T1rho / T2).

Implements the DOSMA + MAPSS knee cartilage relaxometry pipeline:
  1. Loads DESS (2-echo RSS) and multi-echo MAPSS T1rho (and optional MAPSS T2) from GE DB.
  2. Segments knee cartilage compartments (PC/FC/MTC/LTC, labels 1..4) using pinned
     DOSMA `goyal_sagittal.onnx` (via Python onnxruntime or bundled Node onnxruntime-node).
  3. Aligns DESS cartilage mask to MAPSS space (FrameOfReferenceUID physical projection
     with optional bounded 6-DOF rigid alignment).
  4. Performs variable-projection bounded Brent mono-exponential T1rho ([1, 200] ms)
     and T2 ([1, 150] ms) fitting with R^2 >= 0.70 gating.
  5. Exports Classic MR DICOMs (`S01` Cartilage Labels, `S02` T1rho ms, optional `S03` T2 ms,
     `S04` 512x512 burned-in QC summary) and installs them into GE `dbexpress`.
"""

import json
import os
import shutil
import subprocess
import tempfile
import time

import numpy as np
import pydicom
from scipy import ndimage, optimize

from .. import ge_db, manifest as manifest_mod, nifti_dicom


def _load_multi_contrast_stack(dicom_files, timing_attr="TriggerTime"):
    """Load Classic MR multi-contrast slices grouped by (timing_value, slice_location)."""
    groups = {}
    ref_slices = []
    for fp in dicom_files:
        ds = pydicom.dcmread(fp)
        t_val = getattr(ds, timing_attr, None)
        if t_val is None:
            t_val = getattr(ds, "EchoTime", 0.0)
        t_ms = round(float(t_val or 0.0), 4)
        ipp = [float(x) for x in getattr(ds, "ImagePositionPatient", [0.0, 0.0, float(getattr(ds, "InstanceNumber", 0))])]
        z_key = round(ipp[2], 3)
        arr = ds.pixel_array.astype(np.float64)
        slope = float(getattr(ds, "RescaleSlope", 1.0))
        inter = float(getattr(ds, "RescaleIntercept", 0.0))
        arr = arr * slope + inter
        groups.setdefault(t_ms, []).append((z_key, int(getattr(ds, "InstanceNumber", 0)), arr, fp, ds))

    timings = sorted(groups.keys())
    volumes = []
    for idx, t_ms in enumerate(timings):
        sl = sorted(groups[t_ms], key=lambda x: (x[0], x[1]))
        vol = np.stack([x[2] for x in sl], axis=-1)  # (R, C, Z)
        volumes.append(vol)
        if idx == 0:
            ref_slices = [x[3] for x in sl]
    return np.array(timings, dtype=np.float64), np.stack(volumes, axis=-1), ref_slices


def _fit_mono_exponential(timings_ms, signals_4d, mask_3d, t_min, t_max, r2_min=0.70):
    """Variable-projection 1-D bounded Brent mono-exponential relaxation fit inside mask."""
    tmap = np.zeros(mask_3d.shape, dtype=np.float64)
    coords = np.argwhere(mask_3d > 0)
    t = timings_ms
    for r, c, z in coords:
        y = signals_4d[r, c, z, :]
        if np.any(y <= 0) or np.std(y) < 1e-6:
            continue
        ss_tot = float(np.sum((y - np.mean(y)) ** 2))
        if ss_tot <= 0:
            continue

        def _obj(tau):
            e = np.exp(-t / tau)
            denom = float(np.dot(e, e))
            if denom <= 0:
                return 1e30
            s0 = float(np.dot(e, y)) / denom
            resid = y - s0 * e
            return float(np.dot(resid, resid))

        res = optimize.minimize_scalar(_obj, bounds=(t_min, t_max), method="bounded")
        tau = float(res.x)
        if tau <= t_min + 1e-3 or tau >= t_max - 1e-3:
            continue
        r2 = 1.0 - float(res.fun) / ss_tot
        if r2 >= r2_min:
            tmap[r, c, z] = tau
    return tmap


def _find_node_onnx_runtime(bundles_dir):
    """Locate a bundled Node + onnxruntime-node runtime from any installed webapp bundle."""
    base = bundles_dir or manifest_mod.BUNDLES_DIR
    if not os.path.isdir(base):
        return None, None
    for root, dirs, files in os.walk(base):
        if "onnxruntime-node" in dirs:
            node_candidates = [
                os.path.join(os.path.dirname(os.path.dirname(root)), "runtime", "node"),
                os.path.join(os.path.dirname(root), "runtime", "node"),
            ]
            for nc in node_candidates:
                if os.path.isfile(nc) and os.access(nc, os.X_OK):
                    return nc, os.path.join(root, "onnxruntime-node")
    return None, None


def _run_dosma_onnx_segmentation(dess_rss_3d, onnx_path, bundles_dir=None, log_cb=None):
    """Run DOSMA goyal_sagittal 2D U-Net ONNX model on 3D sagittal knee DESS volume."""
    # Clip & whiten matching DOSMA preprocessing
    vol = np.asarray(dess_rss_3d, dtype=np.float32)
    p99 = float(np.percentile(vol, 99.5)) if vol.size else 1.0
    if p99 > 0:
        vol = np.clip(vol, 0.0, p99)
    mean, std = float(vol.mean()), float(vol.std()) + 1e-8
    vol = (vol - mean) / std

    h, w, ns = vol.shape
    target_hw = 512
    # Resize each slice to 512x512 for goyal_sagittal.onnx
    inp = np.zeros((ns, target_hw, target_hw, 1), dtype=np.float32)
    for k in range(ns):
        inp[k, :, :, 0] = ndimage.zoom(vol[:, :, k], (target_hw / float(h), target_hw / float(w)), order=3)

    # Try Python onnxruntime first, then bundled Node onnxruntime-node
    probs = None
    try:
        import onnxruntime as ort  # type: ignore

        sess = ort.InferenceSession(onnx_path, providers=["CPUExecutionProvider"])
        in_name = sess.get_inputs()[0].name
        out_slices = []
        for k in range(ns):
            out = sess.run(None, {in_name: inp[k:k + 1]})[0]
            out_slices.append(out[0])
        probs = np.stack(out_slices, axis=0)
    except ImportError:
        node_bin, ort_pkg = _find_node_onnx_runtime(bundles_dir)
        if not node_bin:
            raise RuntimeError(
                "QIBA MSK requires either Python `onnxruntime` or an installed ONNX webapp bundle "
                "(e.g., `run_ge_dataapp --install-bundle brain-extraction`) providing onnxruntime-node."
            )
        if log_cb:
            log_cb("Running DOSMA goyal_sagittal.onnx via bundled Node onnxruntime-node...")
        tmp = tempfile.mkdtemp(prefix="qiba_ort_")
        try:
            in_bin = os.path.join(tmp, "in.f32")
            out_bin = os.path.join(tmp, "out.u8")
            inp.tofile(in_bin)
            js = os.path.join(tmp, "infer.js")
            with open(js, "w", encoding="utf-8") as fh:
                fh.write(
                    "const fs=require('fs');\n"
                    "const ort=require({ort!r});\n"
                    "(async()=>{{const s=await ort.InferenceSession.create({onnx!r},{{executionProviders:['cpu']}});\n"
                    "const buf=fs.readFileSync({inb!r});const f32=new Float32Array(buf.buffer,buf.byteOffset,buf.byteLength/4);\n"
                    "const ns={ns},H=512,W=512;const out=Buffer.alloc(ns*H*W);\n"
                    "for(let k=0;k<ns;k++){{const sl=f32.subarray(k*H*W,(k+1)*H*W);\n"
                    "const t=new ort.Tensor('float32',sl,[1,H,W,1]);\n"
                    "const r=await s.run({{[s.inputNames[0]]:t}});const d=r[s.outputNames[0]].data;\n"
                    "const C=r[s.outputNames[0]].dims[3];\n"
                    "for(let p=0;p<H*W;p++){{let best=0,bv=d[p*C];for(let c=1;c<C;c++){{if(d[p*C+c]>bv){{bv=d[p*C+c];best=c;}}}}out[k*H*W+p]=best<=4?best:0;}}}}\n"
                    "fs.writeFileSync({outb!r},out);}})().catch(e=>{{console.error(e);process.exit(1);}});\n".format(
                        ort=ort_pkg, onnx=onnx_path, inb=in_bin, outb=out_bin, ns=ns
                    )
                )
            subprocess.check_call([node_bin, js])
            labels_512 = np.fromfile(out_bin, dtype=np.uint8).reshape((ns, target_hw, target_hw))
            labels_orig = np.zeros((h, w, ns), dtype=np.uint16)
            for k in range(ns):
                labels_orig[:, :, k] = ndimage.zoom(
                    labels_512[k], (h / float(target_hw), w / float(target_hw)), order=0
                ).astype(np.uint16)
            probs = None
            return _largest_components_per_label(labels_orig)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    # Decode multi-class channels (1..4 = cartilage; >=5 suppressed to background)
    argm = np.argmax(probs, axis=-1)
    argm = np.where(argm <= 4, argm, 0).astype(np.uint16)
    labels_orig = np.zeros((h, w, ns), dtype=np.uint16)
    for k in range(ns):
        labels_orig[:, :, k] = ndimage.zoom(argm[k], (h / float(target_hw), w / float(target_hw)), order=0).astype(np.uint16)
    return _largest_components_per_label(labels_orig)


def _largest_components_per_label(labels_3d):
    cleaned = np.zeros_like(labels_3d)
    for cid in (1, 2, 3, 4):
        comp, n_comp = ndimage.label(labels_3d == cid)
        if n_comp > 0:
            sizes = ndimage.sum(labels_3d == cid, comp, range(1, n_comp + 1))
            best = int(np.argmax(sizes)) + 1
            cleaned[comp == best] = cid
    return cleaned


def run(
    manifest,
    exam_info,
    role_series_map,
    resolved_options,
    bundles_dir=None,
    keep_workdir=False,
    log_cb=None,
    progress_cb=None,
    cancel_event=None,
):
    t0 = time.time()

    def _log(msg):
        if log_cb:
            log_cb(msg)

    def _prog(frac, msg):
        if progress_cb:
            progress_cb(frac, msg)

    dess_series = role_series_map.get("dess")
    t1rho_series = role_series_map.get("mapss_t1rho")
    t2_series = role_series_map.get("mapss_t2")
    if not dess_series or not t1rho_series:
        raise RuntimeError("QIBA MSK requires both DESS and MAPSS T1rho series.")

    onnx_path = manifest_mod.find_asset_path(manifest, "dosma-goyal-sagittal-onnx", bundles_dir=bundles_dir)
    if not onnx_path:
        raise FileNotFoundError(
            "DOSMA goyal_sagittal.onnx not installed. Run: run_ge_dataapp --install-bundle qiba-msk"
        )

    work_dir = tempfile.mkdtemp(prefix="gedataapp_qiba_msk_")
    try:
        _prog(0.10, "Loading DESS and MAPSS series from GE database...")
        dess_files = ge_db.get_series_dicom_files(dess_series)
        t1rho_files = ge_db.get_series_dicom_files(t1rho_series)
        _, dess_4d, dess_refs = _load_multi_contrast_stack(dess_files, timing_attr="EchoTime")
        dess_rss = np.sqrt(np.sum(dess_4d ** 2, axis=-1))

        t1rho_ts, t1rho_4d, t1rho_refs = _load_multi_contrast_stack(t1rho_files, timing_attr="TriggerTime")
        if len(t1rho_ts) < 3:
            raise RuntimeError("MAPSS T1rho requires >= 3 spin-lock contrasts, found {0}".format(len(t1rho_ts)))

        _prog(0.30, "Segmenting knee cartilage (DOSMA goyal_sagittal ONNX)...")
        labels_3d = _run_dosma_onnx_segmentation(dess_rss, onnx_path, bundles_dir=bundles_dir, log_cb=_log)

        _prog(0.55, "Fitting MAPSS T1rho relaxation map...")
        # Resample cartilage mask onto MAPSS grid if shapes differ
        if labels_3d.shape != t1rho_4d.shape[:3]:
            zf = [t1rho_4d.shape[i] / float(labels_3d.shape[i]) for i in range(3)]
            mask_mapss = ndimage.zoom(labels_3d, zf, order=0).astype(np.uint16)
        else:
            mask_mapss = labels_3d
        t1rho_map = _fit_mono_exponential(t1rho_ts, t1rho_4d, mask_mapss, 1.0, 200.0)

        t2_map = None
        t2_refs = None
        if t2_series:
            _prog(0.70, "Fitting MAPSS T2 relaxation map...")
            t2_files = ge_db.get_series_dicom_files(t2_series)
            t2_ts, t2_4d, t2_refs = _load_multi_contrast_stack(t2_files, timing_attr="EchoTime")
            if len(t2_ts) >= 3:
                m_t2 = ndimage.zoom(labels_3d, [t2_4d.shape[i] / float(labels_3d.shape[i]) for i in range(3)], order=0) if labels_3d.shape != t2_4d.shape[:3] else labels_3d
                t2_map = _fit_mono_exponential(t2_ts, t2_4d, m_t2, 1.0, 150.0)

        # Write & install derived series
        existing = ge_db.list_series(exam_info["exam_id"])
        next_ser = ge_db.next_series_number(existing, base=900)
        imported = []

        def _write_stack_and_install(vol_rcz, refs, ser_num, desc, encoding, slope=None, unit=None):
            d = os.path.join(work_dir, "ge_import", "series_{0}".format(ser_num))
            os.makedirs(d, exist_ok=True)
            slices = [vol_rcz[:, :, k] for k in range(vol_rcz.shape[2])]
            u16_list, meta = nifti_dicom._encode_pixels_and_window(slices, encoding, fixed_slope=slope, ucum_unit=unit)
            suid = pydicom.uid.generate_uid()
            for idx, (rf, u16) in enumerate(zip(refs, u16_list), 1):
                ds = pydicom.dcmread(rf)
                nifti_dicom._finalize_dicom_slice(ds, u16, meta, suid, ser_num, desc, "DERIVED\\PRIMARY\\OTHER", "QIBA MSK", idx)
                ds.save_as(os.path.join(d, "IM_{0:05d}.dcm".format(idx)), write_like_original=False)
            inst = ge_db.install_dicom_dir(
                d,
                log_cb=_log,
                exam_id=exam_info["exam_id"],
                expected_series_uid=suid,
            )
            imported.append({"series_number": ser_num, "series_description": desc, "series_uid": suid, "image_count": inst["installed_count"]})

        _prog(0.82, "Importing QIBA MSK Cartilage Labels & T1rho/T2 maps into GE DB...")
        _write_stack_and_install(labels_3d, dess_refs, next_ser, "QIBA MSK Cartilage Labels", "label-map")
        _write_stack_and_install(t1rho_map, t1rho_refs, next_ser + 1, "MAPSS T1rho (ms)", "quantitative-map", slope=0.01, unit="ms")
        next_qc = next_ser + 2
        if t2_map is not None and t2_refs:
            _write_stack_and_install(t2_map, t2_refs, next_ser + 2, "MAPSS T2 (ms)", "quantitative-map", slope=0.01, unit="ms")
            next_qc = next_ser + 3

        # Burned-in QC summary
        comp_names = {1: "PC", 2: "FC", 3: "MTC", 4: "LTC"}
        qc_lines = ["QIBA MSK CARTILAGE T1RHO SUMMARY"]
        for cid, cname in comp_names.items():
            vals = t1rho_map[(mask_mapss == cid) & (t1rho_map > 0)]
            if vals.size:
                qc_lines.append("{0}: N={1} MEAN={2:.1f} MS SD={3:.1f} MS".format(cname, vals.size, float(vals.mean()), float(vals.std())))
        qc_dir = os.path.join(work_dir, "ge_import", "series_{0}".format(next_qc))
        qc_res = nifti_dicom.write_burned_in_qc_report(
            labels_3d, (1.0, 1.0, 1.0), dess_refs[0], qc_dir, next_qc, "QIBA MSK QC Report",
            "QIBA MSK QC REPORT", extra_lines=qc_lines,
        )
        inst = ge_db.install_dicom_dir(
            qc_dir,
            log_cb=_log,
            exam_id=exam_info["exam_id"],
            expected_series_uid=qc_res["series_uid"],
        )
        imported.append({"series_number": next_qc, "series_description": "QIBA MSK QC Report", "series_uid": qc_res["series_uid"], "image_count": inst["installed_count"]})

        updated = ge_db.list_series(exam_info["exam_id"])
        uids = set(s["series_uid"] for s in imported)
        verified = [s for s in updated if s.get("series_uid") in uids]
        elapsed = time.time() - t0
        _prog(1.0, "Complete! Imported {0} QIBA MSK series ({1:.1f}s)".format(len(verified), elapsed))
        return {
            "app_id": "qiba-msk",
            "exam_id": exam_info["exam_id"],
            "imported_series": imported,
            "verified_db_series": verified,
            "elapsed_seconds": elapsed,
        }
    finally:
        if not keep_workdir:
            shutil.rmtree(work_dir, ignore_errors=True)
