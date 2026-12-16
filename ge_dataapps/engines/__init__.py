"""Engine dispatcher for all 15 Neurodesk GE SIGNAWorks Data Apps.

Engines are imported lazily inside `run_app()` so GUI startup and lightweight apps
(like `qsmxt` and `probe`) do not require optional dependencies such as SciPy.
"""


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
):
    """Dispatch execution for any declared app manifest."""
    if "webapp" in manifest:
        from . import webapp_nifti

        return webapp_nifti.run(
            manifest=manifest,
            exam_info=exam_info,
            role_series_map=role_series_map,
            resolved_options=resolved_options,
            bundles_dir=bundles_dir,
            keep_workdir=keep_workdir,
            log_cb=log_cb,
            progress_cb=progress_cb,
            cancel_event=cancel_event,
        )

    app_id = manifest["id"]
    if app_id == "qsmxt":
        from . import qsmxt

        return qsmxt.run(
            manifest=manifest,
            exam_info=exam_info,
            role_series_map=role_series_map,
            resolved_options=resolved_options,
            n_procs=n_procs,
            bundles_dir=bundles_dir,
            keep_workdir=keep_workdir,
            log_cb=log_cb,
            progress_cb=progress_cb,
            cancel_event=cancel_event,
        )
    if app_id == "probe":
        from . import probe

        return probe.run(
            manifest=manifest,
            exam_info=exam_info,
            role_series_map=role_series_map,
            resolved_options=resolved_options,
            log_cb=log_cb,
            progress_cb=progress_cb,
        )
    if app_id == "qiba-msk":
        from . import qiba_msk

        return qiba_msk.run(
            manifest=manifest,
            exam_info=exam_info,
            role_series_map=role_series_map,
            resolved_options=resolved_options,
            bundles_dir=bundles_dir,
            keep_workdir=keep_workdir,
            log_cb=log_cb,
            progress_cb=progress_cb,
            cancel_event=cancel_event,
        )

    raise ValueError("Unsupported GE Data App engine: {0}".format(app_id))
