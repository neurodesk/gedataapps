# Neurodesk GE SIGNAWorks Data Apps

A native **GE SIGNAWorks (MR31.0 / Nuevo)** Data Apps adapter and offline suite supporting **63 MRI processing applications** (**61** drop-in `neurodesk/webapps` Linux x64 CLI archives + **2** built-in bundles `qsmxt` and `qiba-msk`, plus the built-in `probe` diagnostic) directly on GE scanners and SIGNAWorks workstations (`v0.3.3`).

Every app reads DICOM series strictly **read-only** from the GE Image Database (preferring GE's `pathExtract <Ex#> <Se#>` utility and copying inputs into an isolated `/tmp` workspace — never modifying or symlinking into `/export/home1/sdc_image_pool`), runs self-contained local Linux x64 processing (CPU WASM / ONNX Runtime / native CLI — no Docker or GPU required), and sends Classic MR DICOM results back into the same Exam via GE's `/export/home1/sdc_image_pool/import/*.sdcopen` hot-folder (`ImageImporter`, with automatic fallback to `dbExpressInstall`; override via `GE_DATAAPPS_IMPORT_MODE=auto|sdcopen|dbexpress`).

## Supported Applications (63 MRI Apps + Probe)

### Built-in Scanner Bundles

| App ID | GE App Name | Engine / Runtime | Inputs | Outputs | Description |
|---|---|---|---|---|---|
| `probe` | **Neurodesk Probe** | `probe` (Pure Python) | Exam / Series | De-identified JSON report | GE DICOM header, geometry, and private-tag inspector (included in the adapter) |
| `qiba-msk` | **QIBA MSK** | `qiba-msk` (DOSMA ONNX) | DESS + MAPSS T1rho (+ T2) | Cartilage Labels, T1rho/T2 Maps, QC Report | Knee cartilage segmentation & MAPSS T1rho/T2 relaxometry (`neurodesk-gedataapps-qiba-msk-v0.3.3-linux-x64.tar.gz`) |
| `qsmxt` | **QSMxT** | `qsmxt` (Native CLI) | Magnitude + Phase or Real + Imaginary GRE / GE SWAN | QSM (ppb), SWI / minIP, T2* (ms), R2* (Hz) | Quantitative Susceptibility Mapping (`rts`, `ilsqr`, `tv`, `tkd`, `star`, `medi`, `tgv`), CLEAR-SWI & ARLO T2*/R2* (`neurodesk-gedataapps-qsmxt-v0.3.3-linux-x64.tar.gz`) |

### Verified Drop-in `neurodesk/webapps` CLI Archives (61 MRI Apps)

Install any untouched Linux x64 CLI archive from [`neurodesk/webapps`](https://github.com/neurodesk/webapps/releases) verified against the Ed25519-signed [`scanner-catalog`](https://github.com/neurodesk/webapps/releases/tag/scanner-catalog) release:

| Domain | Drop-in `neurodesk/webapps` App IDs |
|---|---|
| **Structural & Pre-processing (10)** | `ants-denoise`, `brain-extraction`, `brain2print`, `deface`, `degibbs`, `easy-mp2rage`, `hmc`, `n4`, `niimath`, `synthsr` |
| **Segmentation & Atlases (8)** | `bison`, `brainchop`, `hippunfold`, `laynii`, `synthseg`, `topofit`, `vesselboost`, `vesselcharter` |
| **Neuro-oncology, Lesions & Stroke (8)** | `aria-report`, `aurora`, `calmar`, `gliomoda`, `lst-ai`, `openads`, `tumour-report`, `white-matter-lesions` |
| **Diffusion & Tractography (6)** | `dwi2trx`, `dwicorrect`, `dwidenoise`, `ivim-dki`, `noddi`, `sdc` |
| **Quantitative Relaxometry & Field Mapping (9)** | `b1-b0-mapping`, `cartilage-t1rho`, `cest-mri`, `dixon-fat`, `mt-mri`, `myelin-water`, `r2star-iron`, `t1-mapping`, `t2-mapping` |
| **Perfusion, Flow & Cardiac (6)** | `asl-perfusion`, `cardiac-cine`, `carotid-flow`, `dce-mri`, `dsc-mri`, `pc-flow` |
| **MSK, Spine, Body & Preclinical (6)** | `brainchomp`, `limbstack`, `musclemap`, `seedseg`, `spinalcordtoolbox`, `totalsegmentator` |
| **Registration & Quality Control (8)** | `ants`, `brainqcnet`, `browserqc`, `edgereg`, `elastix`, `fireants`, `greedy`, `syncro` |

## Architecture: App-Agnostic GE SIGNAWorks Adapter

This repository contains **only GE SIGNAWorks scanner wrapper code** (zero duplicated application manifests for `neurodesk/webapps` apps):

- **Install the adapter once** (`neurodesk-gedataapps-adapter-<tag>-linux-x64.tar.gz`, which includes the GE DB/DICOM runtime, built-in `probe`, and host-owned `dcm2niix`).
- **Drop in untouched `neurodesk/webapps` Linux x64 CLI archives** carrying a `scanner.json` descriptor via:
  ```bash
  /opt/gehc/mr_neurodesk_dataapps/run_ge_dataapp \
    --install-archive <app>-<ver>-linux-x64.tar.gz \
    --catalog scanner-catalog.json \
    --catalog-sig scanner-catalog.json.sig \
    --pubkey neurodesk-scanner.pub.pem \
    --register
  ```
  The adapter verifies the Ed25519 signature on `scanner-catalog.json`, checks the archive SHA-256 and upstream `manifest.json`, validates `scanner.json`, runs `--self-check`, creates `/opt/gehc/mr_neurodesk_dataapps/bin/run_<app>`, and registers the app in GE Nuevo Browser.
- **Single-file USB transfer (site kits):** For air-gapped hospitals that prefer one transfer tarball, bundle the adapter + chosen untouched `webapps` archives + signed catalog without rebuilding any app:
  ```bash
  python3 scripts/pack_site_kit.py \
    --out site-kit.tar.gz \
    --catalog scanner-catalog.json \
    --catalog-sig scanner-catalog.json.sig \
    --pubkey neurodesk-scanner.pub.pem \
    --archive n4-0.1.20261218-linux-x64.tar.gz
  ```
- **Site-specific series naming hints:** Place vendor/site series-description hints in `/opt/gehc/mr_neurodesk_dataapps/site_config.json` (or pass `--site-config <file>`).

```
GE Nuevo Browser (Data Apps -> "Neurodesk Apps" or individual app)
  │  writes $SDC_SELECTION_FILE
  ▼
/opt/gehc/mr_neurodesk_dataapps/run_ge_dataapp [--app <id>]
  ├── bundles/<id>/scanner.json  Upstream run contract stamped into untouched neurodesk/webapps CLI archives
  ├── host_tools/dcm2niix        Single host-owned dcm2niix capability
  ├── ge_dataapps/
  │   ├── scanner_descriptor.py  scanner.json validator, Ed25519 catalog verification, safe drop-in installer & built-in probe
  │   ├── host_tools.py          Host-owned dcm2niix pin & lookup
  │   ├── manifest.py            Discovers built-in probe + installed scanner.json archives + legacy manifests
  │   ├── ge_db.py               PostgreSQL dbexpress queries, $SDC_SELECTION_FILE parser, read-only pathExtract & .sdcopen/dbExpressInstall import
  │   ├── nifti_dicom.py         Pure-Python/NumPy/SciPy NIfTI-1 reader & GE Classic MR DICOM writer
  │   ├── engines/
  │   │   ├── webapp_nifti.py    Generic engine driving any scanner.json CLI with --report, grid-check & timeout enforcement
  │   │   └── probe.py           Built-in de-identified GE DICOM tag & geometry inspector
  │   ├── gui.py                 Native GTK3 Data App suite UI
  │   └── cli.py                 Unified GUI + headless CLI (--install-archive, --list-apps, --self-check, --cli)
  └── scripts/pack_site_kit.py   Single-file USB site-kit bundler
```

## Installation on GE SIGNAWorks (MR31.0 / SignaWorksSDK VM)

### Option A: Adapter + Drop-in Archive Installation (Recommended)

Download `neurodesk-gedataapps-adapter-v0.3.3-linux-x64.tar.gz` (plus any built-in bundle such as `neurodesk-gedataapps-qsmxt-v0.3.3-linux-x64.tar.gz` or `neurodesk-gedataapps-qiba-msk-v0.3.3-linux-x64.tar.gz`) and its `.sha256` from [GitHub Releases](https://github.com/neurodesk/gedataapps/releases/tag/v0.3.3):

```bash
# 1. Verify archive integrity
sha256sum -c neurodesk-gedataapps-adapter-v0.3.3-linux-x64.tar.gz.sha256

# 2. Extract and install the adapter (as root)
tar -xzf neurodesk-gedataapps-adapter-v0.3.3-linux-x64.tar.gz
cd neurodesk-gedataapps-adapter-v0.3.3-linux-x64
sudo ./install.sh

# 3. Drop in any verified neurodesk/webapps Linux x64 CLI archive offline
/opt/gehc/mr_neurodesk_dataapps/run_ge_dataapp \
  --install-archive n4-0.8.20261219-linux-x64.tar.gz \
  --catalog scanner-catalog.json \
  --catalog-sig scanner-catalog.json.sig \
  --pubkey neurodesk-scanner.pub.pem \
  --register
```

Installing the adapter alongside any number of drop-in archives or built-in bundles safely merges each app into `/opt/gehc/mr_neurodesk_dataapps`, registers **Neurodesk Apps** plus each installed app in GE Nuevo Browser, and runs a `--self-check`.

> **Platform notes (MR30.1 / MR31.0):**
> - Derived series numbers default to base `500` (configurable via `GE_DATAAPPS_SERIES_BASE`).
> - Each GUI or CLI processing run that enters execution saves a timestamped, mode-`0600` log file to `/opt/gehc/mr_neurodesk_dataapps/logs/` (falling back to `~/.neurodesk_ge_dataapps/logs` or a mode-`0700` temp directory if the install `logs/` folder is not writable; override with `--log-dir`, `--log-file`, `GE_DATAAPPS_LOG_DIR`, or disable with `--no-log-file`). Early CLI argument errors before processing starts are not written to a run log, logs are not auto-rotated, and repeated GUI runs with an explicit `--log-file` append to that file. Filenames and headers omit patient names, though log bodies contain exam/series numbers, series descriptions, DICOM UIDs, and tool output. Early GUI startup errors/tracebacks are also captured in `/tmp/neurodesk_ge_dataapp_<uid>.log` (`0600`).
> - **GE MR30.1:** Engines load lazily and `nifti_dicom` includes a pure-NumPy resampling fallback so the GUI, **QSMxT** (static `musl` binary), and **Neurodesk Probe** run without `scipy`. Note that some `neurodesk/webapps` CLI launchers require `glibc >= 2.32` (MR31.0 / SLES 15 SP4+), and **QIBA MSK** requires `scipy`.
> - **`synthsr`:** The upstream `synthsr` Linux x64 binary may trigger `SIGILL` on virtualized CPUs lacking required SIMD instruction flags (e.g. AVX2 in VirtualBox); check `/proc/cpuinfo` flags on the host.

### Option B: Developer Source Install (Online GE VM)

```bash
# As root inside the GE VM (sync repo to /media/sf_workspace/gedataapps first):
/media/sf_workspace/gedataapps/scripts/install_on_ge_vm.sh \
  /media/sf_workspace/gedataapps \
  --install-bundles n4,degibbs,brain-extraction \
  --register-all
```

- Installs the suite to `/opt/gehc/mr_neurodesk_dataapps` (and keeps legacy `/opt/gehc/mr_qsmxt_dataapp/run_qsmxt_dataapp` working).
- Generates clean per-app launchers in `/opt/gehc/mr_neurodesk_dataapps/bin/run_<app>` and registers **Neurodesk Apps** plus individual apps in GE Nuevo `Applications.xml` and `SdCApplications`.
- Bundles are downloaded on demand and verified against pinned SHA-256 digests (`bundles/` is gitignored).

### Uninstalling

Every offline bundle includes `uninstall.sh`, which is also installed (root-owned) at `/opt/gehc/mr_neurodesk_dataapps/uninstall.sh`:

```bash
# Uninstall all Neurodesk GE Data Apps and unregister them from GE Nuevo Browser
# (removes /opt/gehc/mr_neurodesk_dataapps including logs/, and legacy /opt/gehc/mr_qsmxt_dataapp):
sudo /opt/gehc/mr_neurodesk_dataapps/uninstall.sh

# Or uninstall a single app (leaves other installed apps and logs/ intact):
sudo /opt/gehc/mr_neurodesk_dataapps/uninstall.sh --app qsmxt

# Full uninstall while preserving saved processing logs under /opt/gehc/mr_neurodesk_dataapps/logs:
sudo /opt/gehc/mr_neurodesk_dataapps/uninstall.sh --keep-logs

# Custom install directory or skipping GE Nuevo addApp2System unregistration:
sudo /opt/gehc/mr_neurodesk_dataapps/uninstall.sh --install-dir /custom/path --skip-ge-unregister
```

Note that a full uninstall deletes `<install-dir>/logs` by default unless `--keep-logs` is passed (any fallback logs written to `~/.neurodesk_ge_dataapps/logs` or `/tmp` are left untouched). After uninstalling, restart the GE scanner (or Nuevo Browser) for Data Apps menu changes to take effect.

## Usage on the GE VM

### From the GE Browser (GUI)
1. Select an Exam or Series in the GE Patient Browser.
2. Open **Data Apps** and launch **Neurodesk Apps** (for the installed suite picker) or any individually registered app (e.g. **QSMxT**, **N4**, **Brain extraction**).
3. Confirm the auto-matched input series and options, then click **Run & Import Result to GE Database**.
4. Refresh/view the Exam in the GE Browser to inspect the derived series natively in the GE Viewer.

### From the Command Line (Headless)
```bash
# List installed apps and bundle status
/opt/gehc/mr_neurodesk_dataapps/run_ge_dataapp --list-apps

# Download & SHA-256 verify one or more Linux x64 app bundles (or "all")
/opt/gehc/mr_neurodesk_dataapps/run_ge_dataapp --install-bundle n4,degibbs,brain-extraction

# Run offline self-checks
/opt/gehc/mr_neurodesk_dataapps/run_ge_dataapp --self-check n4,degibbs,brain-extraction,qsmxt,probe

# Inspect exams and series in the GE database
/opt/gehc/mr_neurodesk_dataapps/run_ge_dataapp --list-db

# Run N4 bias correction on Exam 1, Series 5 and import result to GE dbexpress
/opt/gehc/mr_neurodesk_dataapps/run_ge_dataapp --cli --app n4 --exam 1 --series 5

# Run Brain Extraction (BET or SynthStrip) — writes both skull-stripped volume & binary mask
/opt/gehc/mr_neurodesk_dataapps/run_ge_dataapp --cli --app brain-extraction --exam 1 --series 5 --opt method=bet

# Run QSMxT on Exam 6376, combined GE SWAN Series 5 (QSM + SWI/minIP + T2*)
/opt/gehc/mr_neurodesk_dataapps/run_qsmxt_dataapp --exam 6376 --series 5 --opt qsm_algorithm=rts --opt fft_padding=true --opt export_swi=true --opt export_t2star=true

# Or auto-detect Magnitude & Phase / Real & Imaginary pairs on Exam 1 (custom log directory)
/opt/gehc/mr_neurodesk_dataapps/run_ge_dataapp --cli --app qsmxt --exam 1 --log-dir /tmp/qsmxt_logs --opt qsm_algorithm=rts --opt fft_padding=true --opt export_swi=true --opt export_t2star=true

# Run de-identified GE DICOM probe on Exam 1
/opt/gehc/mr_neurodesk_dataapps/run_ge_dataapp --cli --app probe --exam 1
```

## Running Unit Tests

```bash
python3 -m unittest discover -s tests -v
```

## Example Screenshots (GE SignaWorksSDK MR31.0 VM)

### 1. GE SIGNAWorks Browser — Imported Dataset, QSM Result & Registered Data Apps
![GE SIGNAWorks Browser](screenshots/01_ge_browser_data_apps.png)

### 2. Data App GUI Launched Over GE Browser
![QSMxT Data App GUI](screenshots/02_qsmxt_dataapp_launched.png)

### 3. Reconstructed QSM Series Opened Natively in GE SIGNAWorks Viewer
![GE SIGNAWorks Viewer](screenshots/03_ge_viewer_qsm.png)

### 4. Multi-Slice Round-Trip Comparison (Magnitude, Raw Phase & QSM Susceptibility)
![Magnitude Phase QSM Montage](screenshots/04_mag_phase_qsm_montage.png)
