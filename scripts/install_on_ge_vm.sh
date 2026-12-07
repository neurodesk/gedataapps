#!/bin/bash
# Install and register the QSMxT GE SIGNAWorks Data App on the GE VM.
# Run as root inside SignaWorksSDK-MR31.0.
set -euo pipefail

SRC_DIR="${1:-/media/sf_workspace/gedataapps}"
INSTALL_DIR="/opt/gehc/mr_qsmxt_dataapp"
APP_NAME="QSMxT"
APP_DESC="Quantitative Susceptibility Mapping (QSMxT)"
LAUNCHER="${INSTALL_DIR}/run_qsmxt_dataapp"

echo "Installing QSMxT Data App from ${SRC_DIR} to ${INSTALL_DIR}..."
mkdir -p "${INSTALL_DIR}"
rm -rf "${INSTALL_DIR}/qsmxt_dataapp"
cp -r "${SRC_DIR}/qsmxt_dataapp" "${INSTALL_DIR}/"
cp "${SRC_DIR}/run_qsmxt_dataapp" "${LAUNCHER}"

# Normalize line endings in case source came from Windows shared folder
sed -i 's/\r$//' "${LAUNCHER}"
find "${INSTALL_DIR}/qsmxt_dataapp" -name '*.py' -exec sed -i 's/\r$//' {} +

chmod 755 "${LAUNCHER}"
chown -R sdc:informix "${INSTALL_DIR}"

echo "Registering '${APP_NAME}' in GE Nuevo Browser Data Apps..."
# 1. Register in Nuevo Applications.xml (mode=FLOAT -> Data App, selection=SELECTED -> writes $SDC_SELECTION_FILE)
sudo -u sdc env \
  HOME=/export/home/sdc \
  NUEVO_HOME=/export/home/sdc/nuevo \
  /export/home/sdc/nuevo/scripts/install/addApp2System \
    --description="${APP_DESC}" \
    --instances=ONE_INST_ONLY \
    --mode=FLOAT \
    --selection=SELECTED \
    --verify \
    "${APP_NAME}" \
    "${LAUNCHER}"

# 2. Register in legacy SdCApplications if not already present
if [ -x /export/home/sdc/scripts/add_application ]; then
  sudo -u sdc env \
    HOME=/export/home/sdc \
    SDC_APP_FILE=/export/home/sdc/Prefs/SdCApplications \
    /export/home/sdc/scripts/add_application \
      "${APP_NAME}" \
      "${LAUNCHER}" \
      1 1 "${APP_DESC}" || true
fi

echo "Done! '${APP_NAME}' is installed at ${INSTALL_DIR} and registered in GE Data Apps."
