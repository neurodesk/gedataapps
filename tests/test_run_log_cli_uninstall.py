#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Unit tests for per-run processing logs, QSMxT CLI automation args, GUI status overflow guards, and uninstall.sh."""

import os
import shutil
import stat
import subprocess
import sys
import tempfile
import types
import unittest
from unittest import mock

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)

from ge_dataapps import cli, engines, ge_db, launch, manifest as mmod, run_log


class TestRunLogging(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="test_run_log_")

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_build_log_filename_is_phi_free(self):
        exam = {
            "exam_id": 2,
            "dcm_exam_id": "6376",
            "patient_name": "Doe^Jane_SECRET",
            "patient_dcm_id": "MRN999888",
        }
        roles = {
            "complex": {"dcm_series_id": "5", "image_set_id": 9, "series_description": "QSM Ax SWAN"},
            "magnitude": None,
        }
        fname = run_log.build_log_filename("qsmxt", exam_info=exam, role_series_map=roles, timestamp="20261218_094500")
        self.assertEqual(fname, "20261218_094500_qsmxt_exam6376_s5.log")
        self.assertNotIn("Doe", fname)
        self.assertNotIn("SECRET", fname)
        self.assertNotIn("MRN999888", fname)

    def test_run_app_writes_success_log_with_header_progress_and_summary(self):
        m = mmod.load_manifest("probe")
        exam = {"exam_id": 2, "dcm_exam_id": "6376", "patient_name": "Test"}
        roles = {"primary": {"dcm_series_id": "5", "image_set_id": 9, "role": "complex", "image_count": 120, "series_description": "SWAN"}}

        def _fake_probe_run(manifest, exam_info, role_series_map, resolved_options, log_cb=None, progress_cb=None):
            if progress_cb:
                progress_cb(0.5, "Halfway there")
            if log_cb:
                log_cb("Inspecting series 5")
            return {
                "app_id": "probe",
                "exam_id": 2,
                "probe_json_path": "/tmp/probe.json",
                "imported_series": [
                    {"series_number": 500, "series_description": "QSMxT QSM ppb", "image_count": 64, "series_uid": "1.2.3.500"}
                ],
            }

        fake_probe_mod = types.ModuleType("ge_dataapps.engines.probe")
        fake_probe_mod.run = _fake_probe_run
        seen_logs = []
        seen_prog = []

        with mock.patch.dict(sys.modules, {"ge_dataapps.engines.probe": fake_probe_mod}):
            res = engines.run_app(
                manifest=m,
                exam_info=exam,
                role_series_map=roles,
                resolved_options={"opt_a": "1"},
                log_cb=seen_logs.append,
                progress_cb=lambda f, t: seen_prog.append((f, t)),
                log_dir=self.tmp,
            )

        log_path = res.get("log_file")
        self.assertTrue(log_path and os.path.isfile(log_path))
        self.assertEqual(os.path.dirname(log_path), os.path.abspath(self.tmp))
        if os.name == "posix":
            mode = stat.S_IMODE(os.stat(log_path).st_mode)
            self.assertEqual(mode, 0o600)

        with open(log_path, "r", encoding="utf-8") as fh:
            text = fh.read()

        self.assertIn("Neurodesk GE SIGNAWorks Data App Processing Log", text)
        self.assertIn("dcm_exam_id=6376", text)
        self.assertNotIn("patient_name", text)
        self.assertNotIn("Test", text)
        self.assertIn("[ 50%] Halfway there", text)
        self.assertIn("Inspecting series 5", text)
        self.assertIn("Status         : SUCCESS", text)
        self.assertIn("Series #500: QSMxT QSM ppb (64 imgs, uid=1.2.3.500)", text)
        self.assertTrue(any("Processing log file:" in ln for ln in seen_logs))
        self.assertEqual(seen_prog, [(0.5, "Halfway there")])

    def test_qsmxt_engine_source_does_not_log_patient_name(self):
        qsmxt_path = os.path.join(REPO_ROOT, "ge_dataapps", "engines", "qsmxt.py")
        with open(qsmxt_path, "r", encoding="utf-8") as fh:
            for line in fh:
                if "_log(" in line or "log_cb(" in line:
                    self.assertNotIn("patient_name", line)

    def test_keyboard_interrupt_and_cancel_event_status_handling(self):
        import threading

        m = mmod.load_manifest("probe")
        exam = {"exam_id": 2, "dcm_exam_id": "6376"}

        # 1) KeyboardInterrupt -> CANCELLED
        fake_mod_ki = types.ModuleType("ge_dataapps.engines.probe")

        def _raise_ki(**_kw):
            raise KeyboardInterrupt()

        fake_mod_ki.run = _raise_ki
        ki_log = os.path.join(self.tmp, "ki.log")
        with mock.patch.dict(sys.modules, {"ge_dataapps.engines.probe": fake_mod_ki}):
            with self.assertRaises(KeyboardInterrupt):
                engines.run_app(manifest=m, exam_info=exam, role_series_map={}, resolved_options={}, log_file=ki_log)
        with open(ki_log, "r", encoding="utf-8") as fh:
            self.assertIn("Status         : CANCELLED", fh.read())

        # 2) Non-cancel error containing the word "cancel" -> FAILED (not CANCELLED)
        fake_mod_err = types.ModuleType("ge_dataapps.engines.probe")

        def _raise_word(**_kw):
            raise RuntimeError("phase cancellation artifact detected")

        fake_mod_err.run = _raise_word
        err_log = os.path.join(self.tmp, "err_word.log")
        with mock.patch.dict(sys.modules, {"ge_dataapps.engines.probe": fake_mod_err}):
            with self.assertRaises(RuntimeError):
                engines.run_app(manifest=m, exam_info=exam, role_series_map={}, resolved_options={}, log_file=err_log)
        with open(err_log, "r", encoding="utf-8") as fh:
            self.assertIn("Status         : FAILED", fh.read())

        # 3) Error with cancel_event set -> CANCELLED
        ev = threading.Event()
        ev.set()
        cancel_log = os.path.join(self.tmp, "ev_cancel.log")
        with mock.patch.dict(sys.modules, {"ge_dataapps.engines.probe": fake_mod_err}):
            with self.assertRaises(RuntimeError):
                engines.run_app(
                    manifest=m, exam_info=exam, role_series_map={}, resolved_options={},
                    cancel_event=ev, log_file=cancel_log,
                )
        with open(cancel_log, "r", encoding="utf-8") as fh:
            self.assertIn("Status         : CANCELLED", fh.read())

    @unittest.skipUnless(os.name == "posix" and os.path.exists("/dev/null"), "POSIX /dev/null required")
    def test_log_file_dev_null_does_not_chmod_and_fallback_dir_is_0700(self):
        before_mode = stat.S_IMODE(os.stat("/dev/null").st_mode)
        logger = run_log.RunLogger.create("probe", log_file="/dev/null")
        logger.log("discard me")
        logger.close()
        after_mode = stat.S_IMODE(os.stat("/dev/null").st_mode)
        self.assertEqual(before_mode, after_mode)

        fake_home = os.path.join(self.tmp, "fake_home")
        os.makedirs(fake_home)
        with mock.patch.dict(os.environ, {"HOME": fake_home, "GE_DATAAPPS_LOG_DIR": ""}):
            with mock.patch.object(run_log, "_PACKAGE_ROOT", os.path.join(self.tmp, "nonexistent_pkg")):
                d = run_log.resolve_log_dir()
        self.assertEqual(d, os.path.join(fake_home, ".neurodesk_ge_dataapps", "logs"))
        self.assertEqual(stat.S_IMODE(os.stat(d).st_mode), 0o700)

    def test_run_app_writes_failure_log_and_attaches_log_file(self):
        m = mmod.load_manifest("probe")
        exam = {"exam_id": 2, "dcm_exam_id": "6376"}

        def _failing_probe_run(**_kw):
            raise RuntimeError("boom during processing")

        fake_probe_mod = types.ModuleType("ge_dataapps.engines.probe")
        fake_probe_mod.run = _failing_probe_run

        with mock.patch.dict(sys.modules, {"ge_dataapps.engines.probe": fake_probe_mod}):
            with self.assertRaises(RuntimeError) as ctx:
                engines.run_app(
                    manifest=m,
                    exam_info=exam,
                    role_series_map={},
                    resolved_options={},
                    log_dir=self.tmp,
                )

        log_path = getattr(ctx.exception, "log_file", None)
        self.assertTrue(log_path and os.path.isfile(log_path))
        with open(log_path, "r", encoding="utf-8") as fh:
            text = fh.read()
        self.assertIn("Status         : FAILED", text)
        self.assertIn("boom during processing", text)
        self.assertIn("Traceback:", text)

    def test_run_app_no_log_file_and_explicit_log_file(self):
        m = mmod.load_manifest("probe")
        exam = {"exam_id": 2, "dcm_exam_id": "6376"}

        fake_probe_mod = types.ModuleType("ge_dataapps.engines.probe")
        fake_probe_mod.run = lambda **_kw: {"app_id": "probe", "imported_series": []}

        with mock.patch.dict(sys.modules, {"ge_dataapps.engines.probe": fake_probe_mod}):
            res_disabled = engines.run_app(
                manifest=m,
                exam_info=exam,
                role_series_map={},
                resolved_options={},
                log_dir=self.tmp,
                save_log=False,
            )
            self.assertIsNone(res_disabled["log_file"])
            self.assertEqual(os.listdir(self.tmp), [])

            explicit = os.path.join(self.tmp, "custom", "my_run.log")
            res_explicit = engines.run_app(
                manifest=m,
                exam_info=exam,
                role_series_map={},
                resolved_options={},
                log_file=explicit,
            )
            self.assertEqual(res_explicit["log_file"], os.path.abspath(explicit))
            self.assertTrue(os.path.isfile(explicit))


class TestQsmxtCliAutomation(unittest.TestCase):
    def test_qsmxt_cli_automation_command_resolves_complex_series_and_options(self):
        exams = [
            {"exam_id": 2, "dcm_exam_id": "6376", "exam_uid": "1.2.3.6376", "patient_name": "P1"},
        ]
        series = [
            {"image_set_id": 8, "dcm_series_id": "1", "series_description": "Localizer", "role": "magnitude"},
            {"image_set_id": 9, "dcm_series_id": "5", "series_description": "QSM Ax SWAN", "role": "complex"},
            {"image_set_id": 10, "dcm_series_id": "6", "series_description": "Phase", "role": "phase"},
        ]
        captured = {}

        def _fake_run_app(**kwargs):
            captured.update(kwargs)
            return {"app_id": "qsmxt", "imported_series": [], "log_file": None}

        argv = [
            "--app", "qsmxt",
            "--exam", "6376",
            "--series", "5",
            "--opt", "qsm_algorithm=rts",
            "--opt", "fft_padding=true",
            "--opt", "export_swi=true",
            "--opt", "export_t2star=true",
            "--no-log-file",
        ]
        self.assertFalse(launch._is_gui_invocation(argv))
        # Log flags alone must still launch GUI mode
        self.assertTrue(launch._is_gui_invocation(["--app", "qsmxt", "--log-dir", "/tmp/logs"]))

        with mock.patch.object(ge_db, "list_exams", return_value=exams), \
             mock.patch.object(ge_db, "list_series", return_value=series), \
             mock.patch.object(engines, "run_app", side_effect=_fake_run_app):
            rc = cli.main(argv)

        self.assertEqual(rc, 0)
        self.assertEqual(captured["manifest"]["id"], "qsmxt")
        self.assertEqual(captured["exam_info"]["dcm_exam_id"], "6376")
        self.assertEqual(captured["role_series_map"]["complex"]["dcm_series_id"], "5")
        for other_role in ("magnitude", "phase", "real", "imaginary"):
            self.assertIsNone(captured["role_series_map"][other_role])
        opts = captured["resolved_options"]
        self.assertEqual(opts["qsm_algorithm"], "rts")
        self.assertEqual(opts["fft_padding"], "true")
        self.assertEqual(opts["export_swi"], "true")
        self.assertEqual(opts["export_t2star"], "true")
        self.assertEqual(opts["export_r2star"], "false")
        self.assertFalse(captured["save_log"])


class TestGuiOverflowGuards(unittest.TestCase):
    def test_gui_status_label_and_progress_bar_have_ellipsize_and_wrap_guards(self):
        gui_path = os.path.join(REPO_ROOT, "ge_dataapps", "gui.py")
        with open(gui_path, "r", encoding="utf-8") as fh:
            src = fh.read()
        self.assertIn("self.status_label.set_line_wrap(True)", src)
        self.assertIn("self.status_label.set_lines(2)", src)
        self.assertIn("self.status_label.set_ellipsize(Pango.EllipsizeMode.END)", src)
        self.assertIn("self.status_label.set_max_width_chars(80)", src)
        self.assertIn("self.progress_bar.set_ellipsize(Pango.EllipsizeMode.END)", src)
        self.assertIn("self.status_label.set_tooltip_text(", src)
        self.assertIn("see Execution Log for details", src)


@unittest.skipUnless(os.name == "posix" and os.path.isfile("/bin/bash"), "POSIX /bin/bash required")
class TestUninstallScript(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="test_uninstall_")
        self.script = os.path.join(REPO_ROOT, "scripts", "uninstall_on_ge_vm.sh")

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _make_fake_install(self, install_dir, app_ids):
        os.makedirs(os.path.join(install_dir, "ge_dataapps"), exist_ok=True)
        os.makedirs(os.path.join(install_dir, "bin"), exist_ok=True)
        os.makedirs(os.path.join(install_dir, "logs"), exist_ok=True)
        shutil.copy2(self.script, os.path.join(install_dir, "uninstall.sh"))
        os.chmod(os.path.join(install_dir, "uninstall.sh"), 0o755)
        with open(os.path.join(install_dir, "run_ge_dataapp"), "w", encoding="utf-8") as fh:
            fh.write("#!/bin/bash\n")
        with open(os.path.join(install_dir, ".neurodesk_install"), "w", encoding="utf-8") as fh:
            fh.write("")
        with open(os.path.join(install_dir, "logs", "sample.log"), "w", encoding="utf-8") as fh:
            fh.write("log line\n")
        for aid in app_ids:
            src_app = os.path.join(REPO_ROOT, "apps", aid)
            dst_app = os.path.join(install_dir, "apps", aid)
            if os.path.isdir(src_app):
                shutil.copytree(src_app, dst_app)
            else:
                os.makedirs(dst_app, exist_ok=True)
                with open(os.path.join(dst_app, "app.toml"), "w", encoding="utf-8") as fh:
                    fh.write('id = "{0}"\n[ge]\napp_name = "{1}"\ndescription = "{0}"\n'.format(aid, aid.upper()))
            os.makedirs(os.path.join(install_dir, "bundles", aid), exist_ok=True)
            wrapper = os.path.join(install_dir, "bin", "run_" + aid.replace("-", "_"))
            with open(wrapper, "w", encoding="utf-8") as fh:
                fh.write("#!/bin/bash\n")
            if aid == "qsmxt":
                with open(os.path.join(install_dir, "run_qsmxt_dataapp"), "w", encoding="utf-8") as fh:
                    fh.write("#!/bin/bash\n")

    def test_bash_syntax_and_all_15_fallback_app_names(self):
        subprocess.check_call(["/bin/bash", "-n", self.script])
        with open(self.script, "r", encoding="utf-8") as fh:
            text = fh.read()
        for m in mmod.load_all_manifests():
            expected = '{0}) echo "{1}" ;;'.format(m["id"], m["ge"]["app_name"])
            self.assertIn(expected, text)

    def test_single_app_uninstall_keeps_other_apps_then_full_cleanup_on_last(self):
        inst = os.path.join(self.tmp, "mr_neurodesk_dataapps")
        self._make_fake_install(inst, ["qsmxt", "n4"])

        # Uninstall only qsmxt -> n4, runtime, and logs remain
        subprocess.check_call(
            ["/bin/bash", os.path.join(inst, "uninstall.sh"), "--app", "qsmxt", "--install-dir", inst, "--skip-ge-unregister"],
            cwd=inst,
        )
        self.assertFalse(os.path.exists(os.path.join(inst, "apps", "qsmxt")))
        self.assertFalse(os.path.exists(os.path.join(inst, "bundles", "qsmxt")))
        self.assertFalse(os.path.exists(os.path.join(inst, "bin", "run_qsmxt")))
        self.assertFalse(os.path.exists(os.path.join(inst, "run_qsmxt_dataapp")))
        self.assertTrue(os.path.isdir(os.path.join(inst, "apps", "n4")))
        self.assertTrue(os.path.isfile(os.path.join(inst, "logs", "sample.log")))

        # Uninstall last remaining app (n4) -> entire install dir removed
        subprocess.check_call(
            ["/bin/bash", os.path.join(inst, "uninstall.sh"), "--app", "n4", "--install-dir", inst, "--skip-ge-unregister"],
            cwd=inst,
        )
        self.assertFalse(os.path.exists(inst))

    def test_full_uninstall_with_keep_logs_and_safety_guards(self):
        inst = os.path.join(self.tmp, "mr_neurodesk_dataapps")
        self._make_fake_install(inst, ["qsmxt"])

        subprocess.check_call(
            ["/bin/bash", os.path.join(inst, "uninstall.sh"), "--install-dir", inst, "--skip-ge-unregister", "--keep-logs"],
            cwd=inst,
        )
        self.assertTrue(os.path.isfile(os.path.join(inst, "logs", "sample.log")))
        self.assertTrue(os.path.isfile(os.path.join(inst, ".neurodesk_install")))
        self.assertFalse(os.path.exists(os.path.join(inst, "apps")))
        self.assertFalse(os.path.exists(os.path.join(inst, "ge_dataapps")))
        self.assertFalse(os.path.exists(os.path.join(inst, "uninstall.sh")))

        # Subsequent full uninstall cleans up the remaining logs-only install dir cleanly
        subprocess.check_call(
            ["/bin/bash", self.script, "--install-dir", inst, "--skip-ge-unregister"],
        )
        self.assertFalse(os.path.exists(inst))

        # Guard against dangerous --install-dir values (including trailing slashes, //, and unrelated dirs)
        unrelated = os.path.join(self.tmp, "unrelated_ge_app")
        os.makedirs(unrelated)
        with open(os.path.join(unrelated, "keep.txt"), "w", encoding="utf-8") as fh:
            fh.write("important\n")
        for bad in ("/", "//", "/opt", "/opt/", "/opt/gehc", "/opt/gehc/", unrelated, unrelated + "/"):
            proc = subprocess.run(
                ["/bin/bash", self.script, "--install-dir", bad, "--skip-ge-unregister"],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
            )
            self.assertNotEqual(proc.returncode, 0, msg="Should refuse --install-dir " + bad)
        self.assertTrue(os.path.isfile(os.path.join(unrelated, "keep.txt")))

    def test_app_validation_prevents_traversal_empty_and_typos(self):
        inst = os.path.join(self.tmp, "mr_neurodesk_dataapps")
        sibling = os.path.join(self.tmp, "ge_other")
        os.makedirs(sibling)
        with open(os.path.join(sibling, "keep.txt"), "w", encoding="utf-8") as fh:
            fh.write("precious\n")
        self._make_fake_install(inst, ["qsmxt", "n4"])

        for bad_app in ("", " , ", "../../ge_other", "../apps", "QSMxT", "typo"):
            proc = subprocess.run(
                ["/bin/bash", os.path.join(inst, "uninstall.sh"), "--app", bad_app, "--install-dir", inst, "--skip-ge-unregister"],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
            )
            self.assertNotEqual(proc.returncode, 0, msg="Should reject --app {!r}".format(bad_app))

        self.assertTrue(os.path.isfile(os.path.join(sibling, "keep.txt")))
        self.assertTrue(os.path.isdir(os.path.join(inst, "apps", "qsmxt")))
        self.assertTrue(os.path.isdir(os.path.join(inst, "apps", "n4")))

    def test_relative_install_dir_custom_autodetect_and_stub_ge_unregister(self):
        # 1) Relative --install-dir works despite internal cd /
        rel_parent = os.path.join(self.tmp, "rel_parent")
        rel_inst = os.path.join(rel_parent, "custom_inst")
        self._make_fake_install(rel_inst, ["qsmxt"])
        subprocess.check_call(
            ["/bin/bash", self.script, "--install-dir", "./custom_inst", "--skip-ge-unregister"],
            cwd=rel_parent,
        )
        self.assertFalse(os.path.exists(rel_inst))

        # 2) Running <custom>/uninstall.sh without --install-dir auto-detects <custom> and calls addApp2System
        custom_inst = os.path.join(self.tmp, "custom_auto")
        self._make_fake_install(custom_inst, ["qsmxt", "n4"])
        stub_log = os.path.join(self.tmp, "addapp_calls.txt")
        stub_bin = os.path.join(self.tmp, "stub_addApp2System")
        with open(stub_bin, "w", encoding="utf-8", newline="\n") as fh:
            fh.write('#!/bin/bash\nprintf "%s\\n" "$*" >> "{0}"\n'.format(stub_log))
        os.chmod(stub_bin, 0o755)

        env = os.environ.copy()
        env["GE_DATAAPPS_ADD_APP_BIN"] = stub_bin
        subprocess.check_call(
            ["/bin/bash", os.path.join(custom_inst, "uninstall.sh")],
            cwd=self.tmp,
            env=env,
        )
        self.assertFalse(os.path.exists(custom_inst))
        with open(stub_log, "r", encoding="utf-8") as fh:
            calls = [ln.strip() for ln in fh if ln.strip()]
        self.assertIn("-m FLOAT -r QSMxT", calls)
        self.assertIn("-m FLOAT -r N4", calls)
        self.assertIn("-m FLOAT -r Neurodesk Apps", calls)

    def test_offline_installer_sets_go_rx_under_umask_077_and_preserves_0600_logs(self):
        sys.path.insert(0, os.path.join(REPO_ROOT, "scripts"))
        import package_offline_bundle as pob

        out_dir = os.path.join(self.tmp, "dist")
        res = pob.package_app("probe", tag="test", out_dir=out_dir, verify=False)
        extract_dir = os.path.join(self.tmp, "extracted")
        os.makedirs(extract_dir)
        import tarfile
        with tarfile.open(res["tar_path"], "r:gz") as tf:
            tf.extractall(extract_dir)

        bundle_root = os.path.join(extract_dir, "neurodesk-gedataapps-probe-test-linux-x64")
        target = os.path.join(self.tmp, "umask077_install")
        os.makedirs(os.path.join(target, "logs"), exist_ok=True)
        existing_log = os.path.join(target, "logs", "existing.log")
        with open(existing_log, "w", encoding="utf-8") as fh:
            fh.write("existing\n")
        os.chmod(existing_log, 0o600)

        subprocess.check_call(
            ["/bin/bash", "-c", 'umask 077 && "$1" --install-dir "$2" --skip-ge-register', "_", os.path.join(bundle_root, "install.sh"), target],
        )

        # Shared dirs and files must be readable/traversable by group/other (sdc) even under umask 077
        for d in (target, os.path.join(target, "apps"), os.path.join(target, "bin"), os.path.join(target, "ge_dataapps")):
            mode = stat.S_IMODE(os.stat(d).st_mode)
            self.assertEqual(mode & 0o055, 0o055, msg="Expected go+rx on {0}, got {1:o}".format(d, mode))
        for f in (os.path.join(target, "ge_dataapps", "__init__.py"), os.path.join(target, "ge_dataapps", "scanner_descriptor.py")):
            mode = stat.S_IMODE(os.stat(f).st_mode)
            self.assertEqual(mode & 0o044, 0o044, msg="Expected go+r on {0}, got {1:o}".format(f, mode))
        for x in (os.path.join(target, "run_ge_dataapp"), os.path.join(target, "bin", "run_probe"), os.path.join(target, "uninstall.sh")):
            mode = stat.S_IMODE(os.stat(x).st_mode)
            self.assertEqual(mode & 0o055, 0o055, msg="Expected go+rx on {0}, got {1:o}".format(x, mode))
        # Existing 0600 log files must remain 0600
        self.assertEqual(stat.S_IMODE(os.stat(existing_log).st_mode), 0o600)


if __name__ == "__main__":
    unittest.main()
