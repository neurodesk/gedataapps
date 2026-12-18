#!/bin/bash
# Uninstall Neurodesk GE SIGNAWorks Data Apps (one app or the full suite)
# and unregister them from GE Nuevo Browser (addApp2System).
#
# Usage (as root on the GE SIGNAWorks workstation/VM):
#   sudo ./uninstall.sh [--app <id[,id2]>] [--install-dir /opt/gehc/mr_neurodesk_dataapps] [--skip-ge-unregister] [--keep-logs]
set -euo pipefail

DEFAULT_INSTALL_DIR="/opt/gehc/mr_neurodesk_dataapps"
SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
INSTALL_DIR=""
INSTALL_DIR_EXPLICIT=0
APP_FLAG_GIVEN=0
RAW_APP_ARGS=()
SKIP_GE_UNREGISTER=0
KEEP_LOGS=0
UNREG_WARNINGS=0

usage() {
  cat << 'EOF'
Usage: sudo ./uninstall.sh [OPTIONS]

Options:
  --app <id[,id2]>       Uninstall only the specified installed app ID(s) (e.g. qsmxt,n4).
                         If no apps remain afterwards, removes the shared suite too.
                         When omitted, uninstalls all installed Neurodesk apps.
  --install-dir <dir>    Installation directory (default: script directory if installed there,
                         otherwise /opt/gehc/mr_neurodesk_dataapps).
  --skip-ge-unregister   Skip calling GE Nuevo addApp2System -m FLOAT -r.
  --keep-logs            Preserve <install-dir>/logs when removing the installation.
  -h, --help             Show this help message and exit.
EOF
}

while [ $# -gt 0 ]; do
  case "$1" in
    --app)
      if [ $# -lt 2 ]; then
        echo "Error: missing argument for --app" >&2
        exit 1
      fi
      APP_FLAG_GIVEN=1
      RAW_APP_ARGS+=("$2")
      shift 2
      ;;
    --install-dir)
      if [ $# -lt 2 ]; then
        echo "Error: missing argument for --install-dir" >&2
        exit 1
      fi
      if [ -z "$2" ]; then
        echo "Error: --install-dir must not be empty" >&2
        exit 1
      fi
      INSTALL_DIR="$2"
      INSTALL_DIR_EXPLICIT=1
      shift 2
      ;;
    --skip-ge-unregister|--skip-ge-register)
      SKIP_GE_UNREGISTER=1
      shift
      ;;
    --keep-logs)
      KEEP_LOGS=1
      shift
      ;;
    -h|--help)
      usage
      exit 0
      ;;
    *)
      echo "Error: unknown option: $1" >&2
      usage >&2
      exit 1
      ;;
  esac
done

# Default to script's own directory when running an installed copy (not an extracted tarball containing install.sh)
if [ "${INSTALL_DIR_EXPLICIT}" -eq 0 ]; then
  if [ -f "${SCRIPT_DIR}/run_ge_dataapp" ] && [ -d "${SCRIPT_DIR}/ge_dataapps" ] && [ ! -f "${SCRIPT_DIR}/install.sh" ]; then
    INSTALL_DIR="${SCRIPT_DIR}"
  else
    INSTALL_DIR="${DEFAULT_INSTALL_DIR}"
  fi
fi

# Canonicalize INSTALL_DIR (resolves relative paths, trailing slashes, //, and .. before any cd /)
if command -v readlink >/dev/null 2>&1 && readlink -m / >/dev/null 2>&1; then
  INSTALL_DIR="$(readlink -m "${INSTALL_DIR}")"
elif command -v python3 >/dev/null 2>&1; then
  INSTALL_DIR="$(python3 -c 'import os, sys; print(os.path.realpath(sys.argv[1]))' "${INSTALL_DIR}")"
else
  echo "Error: cannot canonicalize --install-dir '${INSTALL_DIR}' (readlink -m / python3 unavailable)" >&2
  exit 1
fi

# Refuse empty or protected system directories
case "${INSTALL_DIR}" in
  ""|"/"|"/bin"|"/boot"|"/dev"|"/etc"|"/export"|"/export/home"|"/export/home/sdc"|"/home"|"/lib"|"/lib64"|"/opt"|"/opt/gehc"|"/proc"|"/root"|"/run"|"/sbin"|"/srv"|"/sys"|"/tmp"|"/usr"|"/var")
    echo "Error: refusing unsafe --install-dir: '${INSTALL_DIR}'" >&2
    exit 1
    ;;
esac

is_neurodesk_install_dir() {
  local dir="$1"
  if [ -f "${dir}/.neurodesk_install" ] || [ -f "${dir}/logs/.neurodesk_install" ]; then
    return 0
  fi
  if [ -d "${dir}/ge_dataapps" ] && [ -f "${dir}/run_ge_dataapp" ]; then
    return 0
  fi
  if [ -d "${dir}/apps" ]; then
    local found
    found="$(find "${dir}/apps" -mindepth 2 -maxdepth 2 -name 'app.toml' 2>/dev/null | head -n 1)"
    if [ -n "${found}" ]; then
      return 0
    fi
  fi
  if [ -d "${dir}/bundles" ]; then
    local found_desc
    found_desc="$(find "${dir}/bundles" -mindepth 2 -maxdepth 3 -name 'scanner.json' 2>/dev/null | head -n 1)"
    if [ -n "${found_desc}" ]; then
      return 0
    fi
  fi
  return 1
}

if [ -e "${INSTALL_DIR}" ]; then
  if [ ! -d "${INSTALL_DIR}" ]; then
    echo "Error: --install-dir exists and is not a directory: '${INSTALL_DIR}'" >&2
    exit 1
  fi
  if ! is_neurodesk_install_dir "${INSTALL_DIR}"; then
    echo "Error: '${INSTALL_DIR}' does not appear to be a Neurodesk GE Data Apps installation (missing ge_dataapps/run_ge_dataapp or installation marker); refusing to delete." >&2
    exit 1
  fi
fi

ADD_APP="${GE_DATAAPPS_ADD_APP_BIN:-/export/home/sdc/nuevo/scripts/install/addApp2System}"

fallback_ge_app_name() {
  case "$1" in
    bison) echo "BISON" ;;
    brain-extraction) echo "BrainExtraction" ;;
    brainchop) echo "Brainchop" ;;
    degibbs) echo "Degibbs" ;;
    dwidenoise) echo "DWIDenoise" ;;
    flames) echo "FLAMeS" ;;
    musclemap) echo "MuscleMap" ;;
    n4) echo "N4" ;;
    probe) echo "Neurodesk Probe" ;;
    qiba-msk) echo "QIBA MSK" ;;
    qsmxt) echo "QSMxT" ;;
    synthseg) echo "SynthSeg" ;;
    synthsr) echo "SynthSR" ;;
    totalsegmentator) echo "TotalSegmentator" ;;
    tumour-report) echo "TumourReport" ;;
    *) echo "" ;;
  esac
}

# Validate --app values upfront before modifying registration or files
PARSED_APPS=()
if [ "${APP_FLAG_GIVEN}" -ne 0 ]; then
  for raw_arg in "${RAW_APP_ARGS[@]+"${RAW_APP_ARGS[@]}"}"; do
    IFS=',' read -ra TOKENS <<< "${raw_arg}"
    for raw_tok in "${TOKENS[@]+"${TOKENS[@]}"}"; do
      aid="$(printf '%s' "${raw_tok}" | sed -e 's/^[[:space:]]*//' -e 's/[[:space:]]*$//')"
      [ -z "${aid}" ] && continue
      if [[ ! "${aid}" =~ ^[a-z0-9][a-z0-9-]*$ ]]; then
        echo "Error: invalid app ID '${aid}' (expected lowercase letters, digits, and hyphens only)." >&2
        exit 1
      fi
      if [ -d "${INSTALL_DIR}/apps" ] || [ -d "${INSTALL_DIR}/bundles" ]; then
        if [ ! -d "${INSTALL_DIR}/apps/${aid}" ] && [ ! -d "${INSTALL_DIR}/bundles/${aid}" ]; then
          echo "Error: app '${aid}' is not installed in ${INSTALL_DIR}/apps or ${INSTALL_DIR}/bundles." >&2
          exit 1
        fi
      else
        if [ -z "$(fallback_ge_app_name "${aid}")" ]; then
          echo "Error: unknown app ID '${aid}'." >&2
          exit 1
        fi
      fi
      # Deduplicate preserving order
      already=0
      for existing in "${PARSED_APPS[@]+"${PARSED_APPS[@]}"}"; do
        if [ "${existing}" = "${aid}" ]; then
          already=1
          break
        fi
      done
      if [ "${already}" -eq 0 ]; then
        PARSED_APPS+=("${aid}")
      fi
    done
  done

  if [ "${#PARSED_APPS[@]}" -eq 0 ]; then
    echo "Error: --app was specified with an empty app ID list." >&2
    exit 1
  fi
fi

# Determine upfront whether the install directory itself will be removed, and check write permissions
# BEFORE unregistering any apps from GE Nuevo Browser.
WILL_REMOVE_INSTALL_DIR=0
if [ "${APP_FLAG_GIVEN}" -eq 0 ]; then
  WILL_REMOVE_INSTALL_DIR=1
elif [ -d "${INSTALL_DIR}/apps" ] || [ -d "${INSTALL_DIR}/bundles" ]; then
  REMAINING=0
  for marker in "${INSTALL_DIR}"/apps/*/app.toml "${INSTALL_DIR}"/bundles/*/scanner.json "${INSTALL_DIR}"/bundles/*/*/scanner.json; do
    [ -f "${marker}" ] || continue
    cand="$(basename "$(dirname "${marker}")")"
    if [ "$(basename "$(dirname "$(dirname "${marker}")")")" != "apps" ] && [ "$(basename "$(dirname "$(dirname "${marker}")")")" != "bundles" ]; then
      cand="$(basename "$(dirname "$(dirname "${marker}")")")"
    fi
    matched=0
    for target in "${PARSED_APPS[@]+"${PARSED_APPS[@]}"}"; do
      if [ "${cand}" = "${target}" ]; then
        matched=1
        break
      fi
    done
    if [ "${matched}" -eq 0 ]; then
      REMAINING=1
      break
    fi
  done
  if [ "${REMAINING}" -eq 0 ]; then
    WILL_REMOVE_INSTALL_DIR=1
  fi
fi

if [ -d "${INSTALL_DIR}" ]; then
  if [ "${WILL_REMOVE_INSTALL_DIR}" -ne 0 ]; then
    if [ "${KEEP_LOGS}" -ne 0 ] && [ -d "${INSTALL_DIR}/logs" ]; then
      if [ ! -w "${INSTALL_DIR}" ]; then
        echo "Error: insufficient permissions to modify ${INSTALL_DIR} (try running with sudo)." >&2
        exit 1
      fi
    else
      PARENT_DIR="$(dirname "${INSTALL_DIR}")"
      if [ ! -w "${PARENT_DIR}" ] || [ ! -w "${INSTALL_DIR}" ]; then
        echo "Error: insufficient permissions to remove ${INSTALL_DIR} (try running with sudo)." >&2
        exit 1
      fi
    fi
  else
    if [ ! -w "${INSTALL_DIR}" ] || { [ -d "${INSTALL_DIR}/apps" ] && [ ! -w "${INSTALL_DIR}/apps" ]; }; then
      echo "Error: insufficient permissions to modify ${INSTALL_DIR} (try running with sudo)." >&2
      exit 1
    fi
  fi
fi

unregister_ge_app() {
  local name="$1"
  if [ -z "${name}" ] || [ "${SKIP_GE_UNREGISTER}" -ne 0 ]; then
    return 0
  fi
  if [ ! -x "${ADD_APP}" ]; then
    return 0
  fi
  echo "Unregistering '${name}' from GE Nuevo Browser..."
  local rc=0
  if [ "$(id -u)" -eq 0 ] && id -u sdc >/dev/null 2>&1; then
    sudo -u sdc env \
      HOME=/export/home/sdc \
      NUEVO_HOME=/export/home/sdc/nuevo \
      "${ADD_APP}" -m FLOAT -r "${name}" || rc=$?
  else
    env \
      HOME="${HOME:-/export/home/sdc}" \
      NUEVO_HOME="${NUEVO_HOME:-/export/home/sdc/nuevo}" \
      "${ADD_APP}" -m FLOAT -r "${name}" || rc=$?
  fi
  if [ "${rc}" -ne 0 ]; then
    echo "WARNING: '${ADD_APP} -m FLOAT -r ${name}' exited with status ${rc} (app may already be unregistered)." >&2
    UNREG_WARNINGS=$((UNREG_WARNINGS + 1))
  fi
}

read_ge_app_name() {
  local aid="$1"
  local toml="${INSTALL_DIR}/apps/${aid}/app.toml"
  local name=""
  if [ -f "${toml}" ]; then
    name="$(sed -n 's/^[[:space:]]*app_name[[:space:]]*=[[:space:]]*"\([^"]*\)".*/\1/p' "${toml}" | head -n 1)"
  fi
  if [ -z "${name}" ] && [ -d "${INSTALL_DIR}/bundles/${aid}" ] && command -v python3 >/dev/null 2>&1; then
    local desc=""
    if [ -f "${INSTALL_DIR}/bundles/${aid}/scanner.json" ]; then
      desc="${INSTALL_DIR}/bundles/${aid}/scanner.json"
    else
      desc="$(find "${INSTALL_DIR}/bundles/${aid}" -maxdepth 2 -name 'scanner.json' 2>/dev/null | head -n 1)"
    fi
    if [ -n "${desc}" ]; then
      name="$(python3 -c 'import json,sys; d=json.load(open(sys.argv[1],"r",encoding="utf-8")); print(d.get("displayName") or d.get("id") or "")' "${desc}" 2>/dev/null || true)"
    fi
  fi
  if [ -z "${name}" ]; then
    name="$(fallback_ge_app_name "${aid}")"
  fi
  printf '%s' "${name}"
}

remove_single_app() {
  local aid="$1"
  local ge_name
  ge_name="$(read_ge_app_name "${aid}")"
  local wrapper_name="run_${aid//-/_}"

  if [ -n "${ge_name}" ]; then
    unregister_ge_app "${ge_name}"
  fi

  rm -rf \
    "${INSTALL_DIR}/apps/${aid}" \
    "${INSTALL_DIR}/bundles/${aid}" \
    "${INSTALL_DIR}/bin/${wrapper_name}"

  if [ "${aid}" = "qsmxt" ]; then
    rm -f "${INSTALL_DIR}/run_qsmxt_dataapp"
    if [ "${INSTALL_DIR}" = "${DEFAULT_INSTALL_DIR}" ] && [ -d /opt/gehc/mr_qsmxt_dataapp ]; then
      echo "Removing legacy QSMxT launcher directory /opt/gehc/mr_qsmxt_dataapp..."
      rm -rf /opt/gehc/mr_qsmxt_dataapp
    fi
  fi
  echo "Removed app '${aid}'."
}

remove_install_dir() {
  # Move out of INSTALL_DIR before deleting it (in case invoked as ${INSTALL_DIR}/uninstall.sh)
  cd /
  if [ -d "${INSTALL_DIR}" ]; then
    if [ "${KEEP_LOGS}" -ne 0 ] && [ -d "${INSTALL_DIR}/logs" ]; then
      echo "Removing installation files from ${INSTALL_DIR} (preserving ${INSTALL_DIR}/logs)..."
      if [ ! -L "${INSTALL_DIR}/.neurodesk_install" ]; then
        touch "${INSTALL_DIR}/.neurodesk_install" 2>/dev/null || true
      fi
      find "${INSTALL_DIR}" -mindepth 1 -maxdepth 1 ! -name 'logs' ! -name '.neurodesk_install' -exec rm -rf {} +
    else
      echo "Removing installation directory ${INSTALL_DIR}..."
      rm -rf "${INSTALL_DIR}"
    fi
  fi
  if [ "${INSTALL_DIR}" = "${DEFAULT_INSTALL_DIR}" ] && [ -d /opt/gehc/mr_qsmxt_dataapp ]; then
    echo "Removing legacy QSMxT launcher directory /opt/gehc/mr_qsmxt_dataapp..."
    rm -rf /opt/gehc/mr_qsmxt_dataapp
  fi
}

if [ "${SKIP_GE_UNREGISTER}" -eq 0 ] && [ ! -x "${ADD_APP}" ]; then
  echo "Skipping GE Nuevo Browser unregistration (${ADD_APP} not present)."
fi

if [ "${APP_FLAG_GIVEN}" -ne 0 ]; then
  for aid in "${PARSED_APPS[@]+"${PARSED_APPS[@]}"}"; do
    remove_single_app "${aid}"
  done

  if [ "${WILL_REMOVE_INSTALL_DIR}" -ne 0 ]; then
    echo "No Neurodesk apps remain installed; removing shared suite and 'Neurodesk Apps' entry..."
    unregister_ge_app "Neurodesk Apps"
    remove_install_dir
  fi
else
  echo "Uninstalling all Neurodesk GE Data Apps from ${INSTALL_DIR}..."
  if [ -d "${INSTALL_DIR}/apps" ] || [ -d "${INSTALL_DIR}/bundles" ]; then
    for toml in "${INSTALL_DIR}"/apps/*/app.toml; do
      [ -f "${toml}" ] || continue
      aid="$(basename "$(dirname "${toml}")")"
      ge_name="$(read_ge_app_name "${aid}")"
      if [ -n "${ge_name}" ]; then
        unregister_ge_app "${ge_name}"
      fi
    done
    for desc in "${INSTALL_DIR}"/bundles/*/scanner.json "${INSTALL_DIR}"/bundles/*/*/scanner.json; do
      [ -f "${desc}" ] || continue
      aid="$(basename "$(dirname "${desc}")")"
      if [ "$(basename "$(dirname "$(dirname "${desc}")")")" != "bundles" ]; then
        aid="$(basename "$(dirname "$(dirname "${desc}")")")"
      fi
      ge_name="$(read_ge_app_name "${aid}")"
      if [ -n "${ge_name}" ]; then
        unregister_ge_app "${ge_name}"
      fi
    done
  else
    # Install directory already removed: still attempt to unregister known GE app entries cleanly
    for aid in bison brain-extraction brainchop degibbs dwidenoise flames musclemap n4 probe qiba-msk qsmxt synthseg synthsr totalsegmentator tumour-report; do
      ge_name="$(fallback_ge_app_name "${aid}")"
      if [ -n "${ge_name}" ]; then
        unregister_ge_app "${ge_name}"
      fi
    done
  fi
  unregister_ge_app "Neurodesk Apps"
  remove_install_dir
fi

echo ""
if [ "${UNREG_WARNINGS}" -gt 0 ]; then
  echo "Uninstall complete (with ${UNREG_WARNINGS} GE unregistration warning(s) above)."
else
  echo "Uninstall complete."
fi
if [ "${SKIP_GE_UNREGISTER}" -eq 0 ] && [ -x "${ADD_APP}" ]; then
  echo "Remember to restart the GE scanner (or Nuevo Browser) for Data Apps menu changes to take effect."
fi
