#!/bin/bash
# Install the unified Neurodesk GE SIGNAWorks Data Apps suite (15 MRI processing apps)
# onto the GE SignaWorksSDK MR31.0 VM and register them in GE Nuevo Browser.
#
# Usage (as root inside the GE VM):
#   ./install_on_ge_vm.sh [SRC_DIR] [--install-bundles app1,app2|all] [--register-all]
set -euo pipefail

SRC_DIR="/media/sf_workspace/gedataapps"
BUNDLES_TO_INSTALL=""
REGISTER_ALL=0

while [ $# -gt 0 ]; do
  case "$1" in
    --install-bundles)
      BUNDLES_TO_INSTALL="$2"
      shift 2
      ;;
    --register-all)
      REGISTER_ALL=1
      shift
      ;;
    *)
      SRC_DIR="$1"
      shift
      ;;
  esac
done

INSTALL_DIR="/opt/gehc/mr_neurodesk_dataapps"
LAUNCHER="${INSTALL_DIR}/run_ge_dataapp"

echo "Installing Neurodesk GE Data Apps suite from ${SRC_DIR} to ${INSTALL_DIR}..."
mkdir -p "${INSTALL_DIR}/bundles" "${INSTALL_DIR}/bin" "${INSTALL_DIR}/logs" "${INSTALL_DIR}/apps" "${INSTALL_DIR}/host_tools"
rm -rf "${INSTALL_DIR}/ge_dataapps" "${INSTALL_DIR}/apps"
cp -r "${SRC_DIR}/ge_dataapps" "${INSTALL_DIR}/"
if [ -d "${SRC_DIR}/apps" ]; then
  cp -r "${SRC_DIR}/apps" "${INSTALL_DIR}/"
else
  mkdir -p "${INSTALL_DIR}/apps"
fi
if [ -d "${SRC_DIR}/host_tools" ]; then
  cp -r "${SRC_DIR}/host_tools/." "${INSTALL_DIR}/host_tools/"
fi
cp "${SRC_DIR}/run_ge_dataapp" "${LAUNCHER}"
cp "${SRC_DIR}/run_qsmxt_dataapp" "${INSTALL_DIR}/run_qsmxt_dataapp"
if [ -f "${SRC_DIR}/scripts/uninstall_on_ge_vm.sh" ]; then
  cp "${SRC_DIR}/scripts/uninstall_on_ge_vm.sh" "${INSTALL_DIR}/uninstall.sh"
fi

# Normalize CRLF -> LF in case files came from Windows shared folder
sed -i 's/\r$//' "${LAUNCHER}" "${INSTALL_DIR}/run_qsmxt_dataapp"
if [ -f "${INSTALL_DIR}/uninstall.sh" ]; then
  sed -i 's/\r$//' "${INSTALL_DIR}/uninstall.sh"
  chmod 755 "${INSTALL_DIR}/uninstall.sh"
fi
find "${INSTALL_DIR}/ge_dataapps" -name '*.py' -exec sed -i 's/\r$//' {} +
find "${INSTALL_DIR}/apps" -name '*.toml' -exec sed -i 's/\r$//' {} +

# Generate clean argument-free wrapper scripts in ${INSTALL_DIR}/bin/ for GE Nuevo addApp2System --verify
python3 - << PY
import os, stat, sys
sys.path.insert(0, "${INSTALL_DIR}")
from ge_dataapps import manifest as mmod
bin_dir = "${INSTALL_DIR}/bin"
for m in mmod.load_all_manifests("${INSTALL_DIR}/apps", bundles_dir="${INSTALL_DIR}/bundles"):
    aid = m["id"]
    wrapper = os.path.join(bin_dir, "run_" + aid.replace("-", "_"))
    with open(wrapper, "w", newline="\n") as fh:
        fh.write("#!/bin/bash\n")
        fh.write('exec "${INSTALL_DIR}/run_ge_dataapp" --app ' + aid + ' "$@"\n')
    os.chmod(wrapper, 0o755)
PY

chmod 755 "${LAUNCHER}" "${INSTALL_DIR}/run_qsmxt_dataapp"
touch "${INSTALL_DIR}/.neurodesk_install"
chmod 644 "${INSTALL_DIR}/.neurodesk_install"
SDC_OWNER="sdc"
if getent group informix >/dev/null 2>&1; then
  SDC_OWNER="sdc:informix"
fi
# Keep installation root, runtime code, and uninstall.sh root-owned (read/exec by sdc)
# while granting sdc write access only to bundles/ and logs/.
# Explicitly set go+rX on shared code/manifests/wrappers so restrictive root umasks (027/077)
# do not block sdc, without altering 0600 permissions on existing files inside logs/.
chmod 755 "${INSTALL_DIR}"
chmod -R u+rwX,go+rX,go-w "${INSTALL_DIR}/ge_dataapps" "${INSTALL_DIR}/apps" "${INSTALL_DIR}/bin"
if [ "$(id -u)" -eq 0 ]; then
  chown -R root:root "${INSTALL_DIR}"
  chown -R "${SDC_OWNER}" "${INSTALL_DIR}/bundles" "${INSTALL_DIR}/logs"
  chmod 750 "${INSTALL_DIR}/logs"
fi

# Keep legacy /opt/gehc/mr_qsmxt_dataapp/run_qsmxt_dataapp pointing at the unified launcher
mkdir -p /opt/gehc/mr_qsmxt_dataapp
cp "${INSTALL_DIR}/run_qsmxt_dataapp" /opt/gehc/mr_qsmxt_dataapp/run_qsmxt_dataapp
chmod 755 /opt/gehc/mr_qsmxt_dataapp /opt/gehc/mr_qsmxt_dataapp/run_qsmxt_dataapp
if [ "$(id -u)" -eq 0 ]; then
  chown -R root:root /opt/gehc/mr_qsmxt_dataapp
fi

# Optionally download & SHA-256 verify Linux x64 bundles for selected apps
if [ -n "${BUNDLES_TO_INSTALL}" ]; then
  echo "Installing Linux x64 app bundles: ${BUNDLES_TO_INSTALL}..."
  sudo -u sdc "${LAUNCHER}" --install-bundle "${BUNDLES_TO_INSTALL}"
fi

register_ge_app() {
  local name="$1"
  local exe="$2"
  local desc="$3"
  sudo -u sdc env \
    HOME=/export/home/sdc \
    NUEVO_HOME=/export/home/sdc/nuevo \
    /export/home/sdc/nuevo/scripts/install/addApp2System \
      --description="${desc}" \
      --instances=ONE_INST_ONLY \
      --mode=FLOAT \
      --selection=SELECTED \
      --verify \
      "${name}" \
      "${exe}"
  if [ -x /export/home/sdc/scripts/add_application ]; then
    sudo -u sdc env \
      HOME=/export/home/sdc \
      SDC_APP_FILE=/export/home/sdc/Prefs/SdCApplications \
      /export/home/sdc/scripts/add_application \
        "${name}" \
        "${exe}" \
        1 1 "${desc}" || true
  fi
}

echo "Registering unified 'Neurodesk Apps' and individual Data Apps in GE Nuevo Browser..."
register_ge_app "Neurodesk Apps" "${LAUNCHER}" "Neurodesk MRI Processing Suite (15 Apps)"
register_ge_app "QSMxT" "${INSTALL_DIR}/bin/run_qsmxt" "Quantitative Susceptibility Mapping (QSMxT)"

# Register every app whose bundle is installed (or all 15 if --register-all)
python3 - << PY
import os, subprocess, sys
sys.path.insert(0, "${INSTALL_DIR}")
from ge_dataapps import manifest as mmod

register_all = bool(${REGISTER_ALL})
for m in mmod.load_all_manifests("${INSTALL_DIR}/apps", bundles_dir="${INSTALL_DIR}/bundles"):
    aid = m["id"]
    if aid == "qsmxt":
        continue
    ready = (aid == "probe")
    if "webapp" in m:
        ready = mmod.find_asset_path(m, m["webapp"]["cli_asset_id"], bundles_dir="${INSTALL_DIR}/bundles") is not None
    elif aid == "qiba-msk":
        ready = mmod.find_asset_path(m, "dosma-goyal-sagittal-onnx", bundles_dir="${INSTALL_DIR}/bundles") is not None
    if register_all or ready:
        name = m["ge"]["app_name"]
        desc = m["ge"]["description"]
        exe = os.path.join("${INSTALL_DIR}/bin", "run_" + aid.replace("-", "_"))
        print("Registering GE Data App: %s (%s) -> %s" % (name, aid, exe))
        subprocess.check_call([
            "sudo", "-u", "sdc", "env",
            "HOME=/export/home/sdc",
            "NUEVO_HOME=/export/home/sdc/nuevo",
            "/export/home/sdc/nuevo/scripts/install/addApp2System",
            "--description=" + desc,
            "--instances=ONE_INST_ONLY",
            "--mode=FLOAT",
            "--selection=SELECTED",
            "--verify",
            name,
            exe,
        ])
PY

echo "Done! Neurodesk GE Data Apps suite installed at ${INSTALL_DIR}."
echo "Processing logs: ${INSTALL_DIR}/logs"
echo "To uninstall:    sudo ${INSTALL_DIR}/uninstall.sh [--app <id>] [--keep-logs]"
