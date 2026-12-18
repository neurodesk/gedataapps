"""Engine dispatcher for all 15 Neurodesk GE SIGNAWorks Data Apps.

Engines are imported lazily inside `run_app()` so GUI startup and lightweight apps
(like `qsmxt` and `probe`) do not require optional dependencies such as SciPy.
"""

import time
import traceback

from ..run_log import RunLogger


def run_app(
    manifest,
    exam_info,
    role_series_map,
    resolved_options,
    n_procs=4,
    bundles_dir=None,
    keep_workdir=False,
    log_cb=None,
    progress_cb=None,
    cancel_event=None,
    log_dir=None,
    log_file=None,
    save_log=True,
):
    """Dispatch execution for any declared app manifest, saving a per-run log file by default."""
    t0 = time.time()
    run_logger = None
    if save_log:
        try:
            run_logger = RunLogger.create(
                app_id=manifest["id"],
                exam_info=exam_info,
                role_series_map=role_series_map,
                log_dir=log_dir,
                log_file=log_file,
            )
            run_logger.write_header(
                manifest=manifest,
                exam_info=exam_info,
                role_series_map=role_series_map,
                resolved_options=resolved_options,
                n_procs=n_procs,
                bundles_dir=bundles_dir,
            )
            if log_cb:
                log_cb("Processing log file: " + run_logger.path)
        except Exception as exc:
            run_logger = None
            if log_cb:
                log_cb("WARNING: Could not open processing log file ({0}); continuing without file log.".format(exc))

    def _tee_log(msg):
        if run_logger is not None:
            run_logger.log(msg)
        if log_cb:
            log_cb(msg)

    def _tee_progress(frac, text):
        if run_logger is not None:
            run_logger.progress(frac, text)
        if progress_cb:
            progress_cb(frac, text)

    try:
        if "webapp" in manifest:
            from . import webapp_nifti

            res = webapp_nifti.run(
                manifest=manifest,
                exam_info=exam_info,
                role_series_map=role_series_map,
                resolved_options=resolved_options,
                bundles_dir=bundles_dir,
                keep_workdir=keep_workdir,
                log_cb=_tee_log,
                progress_cb=_tee_progress,
                cancel_event=cancel_event,
            )
        else:
            app_id = manifest["id"]
            if app_id == "qsmxt":
                from . import qsmxt

                res = qsmxt.run(
                    manifest=manifest,
                    exam_info=exam_info,
                    role_series_map=role_series_map,
                    resolved_options=resolved_options,
                    n_procs=n_procs,
                    bundles_dir=bundles_dir,
                    keep_workdir=keep_workdir,
                    log_cb=_tee_log,
                    progress_cb=_tee_progress,
                    cancel_event=cancel_event,
                )
            elif app_id == "probe":
                from . import probe

                res = probe.run(
                    manifest=manifest,
                    exam_info=exam_info,
                    role_series_map=role_series_map,
                    resolved_options=resolved_options,
                    log_cb=_tee_log,
                    progress_cb=_tee_progress,
                )
            elif app_id == "qiba-msk":
                from . import qiba_msk

                res = qiba_msk.run(
                    manifest=manifest,
                    exam_info=exam_info,
                    role_series_map=role_series_map,
                    resolved_options=resolved_options,
                    bundles_dir=bundles_dir,
                    keep_workdir=keep_workdir,
                    log_cb=_tee_log,
                    progress_cb=_tee_progress,
                    cancel_event=cancel_event,
                )
            else:
                raise ValueError("Unsupported GE Data App engine: {0}".format(app_id))

        elapsed = time.time() - t0
        if run_logger is not None:
            run_logger.write_success(res, elapsed)
            if isinstance(res, dict):
                res["log_file"] = run_logger.path
        elif isinstance(res, dict):
            res.setdefault("log_file", None)
        return res
    except KeyboardInterrupt as exc:
        elapsed = time.time() - t0
        if run_logger is not None:
            run_logger.write_error(exc, traceback.format_exc(), elapsed, cancelled=True)
            if log_cb:
                log_cb("Processing log saved to: " + run_logger.path)
        raise
    except Exception as exc:
        elapsed = time.time() - t0
        is_cancelled = bool(cancel_event is not None and cancel_event.is_set())
        if run_logger is not None:
            run_logger.write_error(exc, traceback.format_exc(), elapsed, cancelled=is_cancelled)
            try:
                setattr(exc, "log_file", run_logger.path)
            except Exception:
                pass
            if log_cb:
                log_cb("Processing log saved to: " + run_logger.path)
        raise
    finally:
        if run_logger is not None:
            run_logger.close()
