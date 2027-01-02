#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Unit tests for the thin GE QIBA MSK wrapper delegating to the unified webapps `qiba-msk` CLI."""

import json
import os
import shutil
import sys
import tempfile
import threading
import time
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

    def test_run_qiba_cli_drains_large_stdout_without_deadlock(self):
        # Emit >192 KiB to stdout (well above Linux 64 KiB pipe buffer) and verify prompt completion
        logged = []
        cmd = [
            sys.executable,
            "-c",
            "for i in range(2048): print('line-%04d-' % i + 'x' * 96)",
        ]
        rc = qiba_msk._run_qiba_cli(cmd, timeout_secs=15.0, log_cb=logged.append)
        self.assertEqual(rc, 0)
        self.assertEqual(len(logged), 2048)
        self.assertIn("line-0000-", logged[0])
        self.assertIn("line-2047-", logged[-1])

    def test_run_qiba_cli_cancel_and_report_path_confinement(self):
        cancel_ev = threading.Event()
        timer = threading.Timer(0.2, cancel_ev.set)
        timer.start()
        try:
            with self.assertRaises(RuntimeError) as ctx:
                qiba_msk._run_qiba_cli(
                    [sys.executable, "-c", "import time; time.sleep(30)"],
                    timeout_secs=15.0,
                    cancel_event=cancel_ev,
                )
            self.assertIn("Cancelled", str(ctx.exception))
        finally:
            timer.cancel()

        cli_out_dir = os.path.join(self.tmp, "qiba_out")
        os.makedirs(cli_out_dir)
        inside_file = os.path.join(cli_out_dir, "labels.nii")
        outside_file = os.path.join(self.tmp, "outside.nii")
        with open(inside_file, "wb") as fh:
            fh.write(b"ok")
        with open(outside_file, "wb") as fh:
            fh.write(b"outside")

        # Valid confined report
        rep_ok = os.path.join(self.tmp, "rep_ok.json")
        with open(rep_ok, "w", encoding="utf-8") as fh:
            json.dump({"artifacts": [{"role": "cartilage_labels", "path": "labels.nii"}]}, fh)
        arts = qiba_msk._load_report_artifacts(rep_ok, cli_out_dir, "qiba-msk")
        self.assertEqual(arts["cartilage_labels"], os.path.realpath(inside_file))

        # Relative traversal escape rejected
        rep_trav = os.path.join(self.tmp, "rep_trav.json")
        with open(rep_trav, "w", encoding="utf-8") as fh:
            json.dump({"artifacts": [{"role": "cartilage_labels", "path": "../outside.nii"}]}, fh)
        with self.assertRaises(RuntimeError):
            qiba_msk._load_report_artifacts(rep_trav, cli_out_dir, "qiba-msk")

        # Symlink inside cli_out_dir pointing outside rejected
        sym_path = os.path.join(cli_out_dir, "sym_escape.nii")
        os.symlink(outside_file, sym_path)
        rep_sym = os.path.join(self.tmp, "rep_sym.json")
        with open(rep_sym, "w", encoding="utf-8") as fh:
            json.dump({"artifacts": [{"role": "cartilage_labels", "path": sym_path}]}, fh)
        with self.assertRaises(RuntimeError):
            qiba_msk._load_report_artifacts(rep_sym, cli_out_dir, "qiba-msk")

    def test_run_qiba_cli_timeout_sigkills_sigterm_ignoring_child_and_group(self):
        # 1) Direct child ignores SIGTERM and holds stdout open: must escalate to SIGKILL promptly.
        t0 = time.monotonic()
        with self.assertRaises(RuntimeError) as ctx:
            qiba_msk._run_qiba_cli(
                [
                    sys.executable,
                    "-c",
                    "import signal, sys, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); "
                    "print('ready', flush=True); time.sleep(30)",
                ],
                timeout_secs=0.4,
            )
        elapsed = time.monotonic() - t0
        self.assertIn("timed out", str(ctx.exception))
        self.assertLess(elapsed, 2.5)

        # 2) Direct child exits on SIGTERM, while a grandchild ignores SIGTERM and holds stdout open:
        #    entire process group must be SIGKILL'd without blocking on pipe close.
        logged = []
        gc_script = (
            "import subprocess, sys, time; "
            "subprocess.Popen([sys.executable, '-c', "
            "'import os, signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); "
            "print(\"GCPID=%d\" % os.getpid(), flush=True); time.sleep(30)']); "
            "time.sleep(30)"
        )
        t1 = time.monotonic()
        with self.assertRaises(RuntimeError) as ctx2:
            qiba_msk._run_qiba_cli(
                [sys.executable, "-c", gc_script],
                timeout_secs=0.8,
                log_cb=logged.append,
            )
        elapsed2 = time.monotonic() - t1
        self.assertIn("timed out", str(ctx2.exception))
        self.assertLess(elapsed2, 3.5)
        gc_pids = [int(ln.split("GCPID=", 1)[1].strip()) for ln in logged if "GCPID=" in ln]
        self.assertEqual(len(gc_pids), 1)
        # Grandchild must have been terminated by SIGKILL to the process group.
        deadline_check = time.monotonic() + 1.0
        alive = True
        while time.monotonic() < deadline_check:
            try:
                os.kill(gc_pids[0], 0)
            except ProcessLookupError:
                alive = False
                break
            time.sleep(0.05)
        self.assertFalse(alive, "Grandchild process {0} survived timeout cleanup".format(gc_pids[0]))

        # 3) Child closes stdout early and keeps sleeping: must still honor timeout instead of hanging.
        t2 = time.monotonic()
        with self.assertRaises(RuntimeError) as ctx3:
            qiba_msk._run_qiba_cli(
                [
                    sys.executable,
                    "-c",
                    "import os, time; os.close(1); os.close(2); time.sleep(30)",
                ],
                timeout_secs=0.4,
            )
        elapsed3 = time.monotonic() - t2
        self.assertIn("timed out", str(ctx3.exception))
        self.assertLess(elapsed3, 2.5)


if __name__ == "__main__":
    unittest.main()
