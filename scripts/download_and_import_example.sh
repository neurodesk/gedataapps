#!/bin/bash
# Download the official QSMxT example DICOM dataset (OSF ru43c: GRE_2subj_1mm_TE20ms/sub1)
# containing matched 1mm isotropic GRE Magnitude & Phase series and import it into
# the GE SIGNAWorks Image Database (dbexpress).
set -euo pipefail

DEST="${1:-/export/home/sdc/qsmxt_example_dicoms}"
mkdir -p "${DEST}/mag" "${DEST}/phase"

MAG_ZIP="${DEST}/GR_M_5_QSM_p2_1mmIso_TE20.zip"
PHS_ZIP="${DEST}/GR_P_6_QSM_p2_1mmIso_TE20.zip"

if [ ! -f "${MAG_ZIP}" ]; then
  echo "Downloading Magnitude DICOM archive from OSF (ru43c)..."
  curl -fL "https://osf.io/download/4z35g/" -o "${MAG_ZIP}"
fi
if [ ! -f "${PHS_ZIP}" ]; then
  echo "Downloading Phase DICOM archive from OSF (ru43c)..."
  curl -fL "https://osf.io/download/yhk7g/" -o "${PHS_ZIP}"
fi

echo "Extracting DICOMs..."
python3 -c "
import zipfile, os
for zp, out in [('${MAG_ZIP}', '${DEST}/mag'), ('${PHS_ZIP}', '${DEST}/phase')]:
    with zipfile.ZipFile(zp) as zf:
        for m in zf.infolist():
            if not m.is_dir():
                target = os.path.join(out, os.path.basename(m.filename))
                with zf.open(m) as src, open(target, 'wb') as dst:
                    dst.write(src.read())
"

chown -R sdc:informix "${DEST}"
chmod -R u+rwX,g+rX "${DEST}"

echo "Importing Magnitude series into GE Image Database..."
sudo -u sdc env TERM=vt100 /bin/csh -c "source /export/home/sdc/.cshrc; /export/home/sdc/nuevo/bin/dbExpressInstall -d ${DEST}/mag"

echo "Importing Phase series into GE Image Database..."
sudo -u sdc env TERM=vt100 /bin/csh -c "source /export/home/sdc/.cshrc; /export/home/sdc/nuevo/bin/dbExpressInstall -d ${DEST}/phase"

echo "Verifying imported exam and series in dbexpress..."
sudo -u sdc env NUEVO_HOME=/export/home/sdc/nuevo SDCUSER=sdc PATH="/export/home/sdc/nuevo/scripts/util:/usr/bin:/bin" \
  /export/home/sdc/nuevo/scripts/util/executequery.sh -c \
  "SELECT image_set_id, exam_id, dcm_series_id, image_type, convert_from(series_description, 'UTF8') AS series_desc, image_count FROM v_series ORDER BY image_set_id;"
