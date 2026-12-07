# QSMxT GE SIGNAWorks Data App

A native **GE SIGNAWorks (MR31.0 / Nuevo)** Data App that reads Magnitude and Phase MRI series directly from the GE Image Database (`dbexpress` / `/export/home1/sdc_image_pool`), reconstructs Quantitative Susceptibility Mapping (QSM) using **QSMxT**, and imports the resulting QSM DICOM series back into the same Exam in the GE database.

## Architecture

```
GE Nuevo Browser (Data Apps -> "QSMxT")
  │  writes $SDC_SELECTION_FILE
  ▼
/opt/gehc/mr_qsmxt_dataapp/run_qsmxt_dataapp
  ├── ge_db.py        Queries PostgreSQL dbexpress (v_exam, v_series), parses
  │                   $SDC_SELECTION_FILE, resolves /export/home1/sdc_image_pool
  │                   DICOM paths (with pathExtract fallback), and imports DICOMs
  │                   via GE's dbExpressInstall.
  ├── qsmxt_runner.py Converts Magnitude & Phase DICOMs to BIDS via dcm2niix,
  │                   runs `qsmxt run --export-dicom --source-dicom`, normalizes
  │                   exported DICOM headers for GE Study/Patient continuity, and
  │                   imports the QSM series back into dbexpress.
  ├── gui.py          Native GTK3 Data App window (Exam/Series browser, auto-matched
  │                   Magnitude & Phase pickers, pipeline options, live progress & log).
  └── cli.py          Unified GUI + headless CLI entrypoint (`--cli`, `--list-db`).
```

## Components

- [run_qsmxt_dataapp](run_qsmxt_dataapp): GE Data App launcher script registered in Nuevo `Applications.xml` and `SdCApplications`.
- [qsmxt_dataapp/ge_db.py](qsmxt_dataapp/ge_db.py): GE `dbexpress` query, selection-file parser, auto Magnitude/Phase classifier, and `dbExpressInstall` importer.
- [qsmxt_dataapp/qsmxt_runner.py](qsmxt_dataapp/qsmxt_runner.py): End-to-end `dcm2niix` → BIDS → `qsmxt run --export-dicom` → GE DICOM header normalization → `dbExpressInstall` pipeline.
- [qsmxt_dataapp/gui.py](qsmxt_dataapp/gui.py): GTK3 clinical Data App UI.
- [qsmxt_dataapp/cli.py](qsmxt_dataapp/cli.py): CLI/GUI router.
- [scripts/download_and_import_example.sh](scripts/download_and_import_example.sh): Downloads the official QSMxT example DICOM dataset (`osf.io/ru43c`, `GRE_2subj_1mm_TE20ms/sub1`) and imports Magnitude + Phase into GE `dbexpress`.
- [scripts/install_on_ge_vm.sh](scripts/install_on_ge_vm.sh): Installs the Data App to `/opt/gehc/mr_qsmxt_dataapp` and registers `QSMxT` in GE Nuevo Browser.

## Usage on the GE VM

### From the GE Browser (GUI)
1. Select an Exam or Series in the GE Patient Browser.
2. Open **Data Apps** and launch **QSMxT**.
3. Confirm the auto-selected **Magnitude** and **Phase** series and click **Run QSMxT & Import Result to GE Database**.
4. Once finished, refresh/view the Exam in the GE Browser to see the new `QSMxT QSM (...)` series.

### From the Command Line (Headless)
```bash
# Inspect exams and series in the GE database
/opt/gehc/mr_qsmxt_dataapp/run_qsmxt_dataapp --list-db

# Run QSMxT on Exam 1 (auto-detecting Magnitude & Phase) and import result back to DB
/opt/gehc/mr_qsmxt_dataapp/run_qsmxt_dataapp --cli --exam 1 --fft-padding

# Explicit series selection and algorithm options (rts, ilsqr, tv, tkd, star, medi, tgv)
/opt/gehc/mr_qsmxt_dataapp/run_qsmxt_dataapp --cli --exam 1 --mag-series 5 --phase-series 6 --qsm-algorithm rts --fft-padding
```

## Verification Screenshots (GE SignaWorksSDK MR31.0 VM)

### 1. GE SIGNAWorks Browser — Imported Dataset, QSM Result & Registered `QSMxT` Data App
![GE SIGNAWorks Browser](screenshots/01_ge_browser_data_apps.png)

### 2. QSMxT GE Data App GUI Launched Over GE Browser
![QSMxT Data App GUI](screenshots/02_qsmxt_dataapp_launched.png)

### 3. Reconstructed QSM Series Opened Natively in GE SIGNAWorks Viewer
![GE SIGNAWorks Viewer](screenshots/03_ge_viewer_qsm.png)

### 4. Multi-Slice Round-Trip Comparison (Magnitude, Raw Phase & QSM Susceptibility)
![Magnitude Phase QSM Montage](screenshots/04_mag_phase_qsm_montage.png)
