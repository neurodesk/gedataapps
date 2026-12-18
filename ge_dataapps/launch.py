#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Stdlib-only startup wrapper for Neurodesk GE SIGNAWorks Data Apps.

Captures early import errors, GTK3 startup tracebacks, and fatal signals into a
per-user mode-0600 log file (`/tmp/neurodesk_ge_dataapp_<uid>.log`) when launched
in GUI mode from GE Nuevo Browser (where stderr is otherwise hidden).
"""

import faulthandler
import os
import sys
import time
import traceback

_CLI_FLAGS = {
    "--cli", "--list-apps", "--list-db", "--self-check", "--install-bundle", "--install-archive",
    "--exam", "--series", "--role", "--complex-series", "--mag-series", "--phase-series",
    "--real-series", "--imag-series", "--version", "-h", "--help",
}


def _is_gui_invocation(argv):
    for tok in argv:
        flag = tok.split("=", 1)[0]
        if flag in _CLI_FLAGS:
            return False
    return True


def _open_user_log():
    uid = os.getuid() if hasattr(os, "getuid") else 0
    path = "/tmp/neurodesk_ge_dataapp_{0}.log".format(uid)
    flags = os.O_WRONLY | os.O_CREAT | os.O_APPEND
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    fd = os.open(path, flags, 0o600)
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass
    return path, fd


def main(argv=None):
    args = list(sys.argv[1:] if argv is None else argv)
    gui_mode = _is_gui_invocation(args)
    log_path = None
    log_fd = None

    if gui_mode:
        try:
            log_path, log_fd = _open_user_log()
            banner = "\n=== Launch {0} | python={1} | argv={2!r} ===\n".format(
                time.strftime("%Y-%m-%d %H:%M:%S"), sys.version.split()[0], args
            )
            os.write(log_fd, banner.encode("utf-8", errors="replace"))
            os.dup2(log_fd, 2)
            faulthandler.enable(file=sys.stderr, all_threads=True)
        except Exception:
            log_path = None
            log_fd = None

    try:
        from . import cli

        return cli.main(args)
    except SystemExit as exc:
        code = exc.code
        return code if isinstance(code, int) else (0 if code is None else 1)
    except Exception:
        tb = traceback.format_exc()
        sys.stderr.write(tb)
        sys.stderr.flush()
        if log_path is None:
            try:
                _, fd = _open_user_log()
                try:
                    os.write(fd, tb.encode("utf-8", errors="replace"))
                finally:
                    os.close(fd)
            except Exception:
                pass
        return 1
    finally:
        if log_fd is not None:
            try:
                os.close(log_fd)
            except OSError:
                pass


if __name__ == "__main__":
    sys.exit(main())
