# RAS Parallel Runner

![RAS Parallel Runner — Run HEC-RAS plans in parallel](.github/social-preview.jpg)

[![Latest release](https://img.shields.io/github/v/release/HoganV/RAS-Runner)](https://github.com/HoganV/RAS-Runner/releases/latest)
[![Windows CI](https://github.com/HoganV/RAS-Runner/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/HoganV/RAS-Runner/actions/workflows/ci.yml)
[![Release downloads](https://img.shields.io/github/downloads/HoganV/RAS-Runner/total)](https://github.com/HoganV/RAS-Runner/releases)
[![MIT license](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)

Run independent HEC-RAS plans side by side on Windows. Choose a CPU and memory budget, follow each plan as it runs, and open the verified results in HEC-RAS.

**[Download for Windows x64](https://github.com/HoganV/RAS-Runner/releases/latest)** · [User Guide](docs/user-guide.md) · [Changelog](CHANGELOG.md) · [Build from source](CONTRIBUTING.md)

![Monitor stage](docs/screenshots/monitor.png)

## What You Can Do

- **Smart Skip:** Skip plans whose inputs and HDF results are already current, or force a clean rerun when needed.
- **Match project versions:** Auto-select an installed HEC-RAS release matching the project's saved version, or switch manually in the header.
- **Share geometry preprocessing:** Reuse one geometry preprocessing pass across compatible unsteady plans instead of preprocessing each plan separately.
- **Control the live queue:** [Pause and resume local batches](docs/user-guide.md#monitor-inspect-and-retry), promote or cancel individual plans, reduce active workers mid-batch, drain after current runs, or cancel cleanly.
- **Resume unfinished** prepares failed or cancelled plans for another run. [Recovery manager](docs/user-guide.md#recovery-manager) finds retained workers, pending copy-backs and unfinished manifests.
- **Verify and export:** Check completed HDFs for volume and WSEL error, review logs, export CSV/Markdown/JSON, and open in HEC-RAS.
- **Scale workflows:** Run queues, core benchmarks, and parameter sweeps ([Batch Tools](docs/experiments.md)), or dispatch via [Remote Execution](docs/remote.md).

## Screenshots

| Welcome | Plans |
| --- | --- |
| ![Welcome](docs/screenshots/welcome.png) | ![Plans](docs/screenshots/plans.png) |

| Run Setup | Results |
| --- | --- |
| ![Run setup](docs/screenshots/setup.png) | ![Results](docs/screenshots/results.png) |

*Welcome illustration: Baxter River upper reach from the [USACE HEC-RAS 7.0.2 Example Projects](https://www.hec.usace.army.mil/software/hec-ras/download.aspx). Screenshots show v0.1.1 with example data.*

## Quick Start

Requires Windows 10 or 11 (64-bit) and HEC-RAS installed separately.

1. Open your chosen HEC-RAS version once interactively to accept its terms.
2. Download `RasParallelRunner.exe` to any local folder and run it. The desktop app works offline and needs no administrator rights. A startup window shows progress until the app opens.
3. Open, drop, or pick a recent `.prj` file, check the selected HEC-RAS version, pick independent plans, and set workers, cores per plan, and a fresh output folder.
4. Run the batch, follow live progress, inspect QA results, and choose **Open in HEC-RAS** on **Results** to review the local project.

### Updating Runner

- **v0.1.4 or earlier:** Download `RasParallelRunner.exe` from a v0.1.5 or later release once. Point your shortcuts at that EXE. The update ZIP is for Runner, not a standalone installation.
- **v0.1.5 or later:** Keep your EXE and shortcuts. When **Update available** appears next to the HEC-RAS selector, choose **Download update**, then **Restart now** or **Later**.

Use **⋯ → Application → About RAS Parallel Runner** to check the version actually running. See [updates and rollback](docs/user-guide.md#updates-and-rollback) for offline use, managed PCs and automatic check settings.

### Uninstalling Runner

In v0.1.6 or later, use **⋯ → Application → Uninstall instructions…** to [preview and remove cached builds, updates and logs](docs/user-guide.md#uninstalling-runner). Projects, results and scratch stay in place. Delete the downloaded EXE and your shortcuts separately.

If you're still running v0.1.5, you can save the [standalone PowerShell script](src/ras_parallel_runner/Cleanup-RasParallelRunner.ps1) and run it from its saved location after closing Runner.

## Storage & Outputs

Each **Working copy** batch that runs plans creates one full project copy with terrain in a fresh output folder, leaving the source intact. If Smart Skip verifies every plan, the output folder contains just the manifest. Skipped plans point to their source HDFs and retain any QA warnings. Scratch files clean up automatically while retaining failed workers or recovery files on error. Explicit **In-place copy-back** can publish verified results back when confirmed.

## Documentation

[User Guide](docs/user-guide.md) · [Batch Tools](docs/experiments.md) · [Remote Execution](docs/remote.md) · [Changelog](CHANGELOG.md) · [Contributing](CONTRIBUTING.md)

## Feedback and contributions

[Report a bug or request a feature](https://github.com/HoganV/RAS-Runner/issues/new/choose).
For vulnerabilities, follow the [security reporting instructions](SECURITY.md).

## Citation and license

If you use RAS Parallel Runner in a study, cite the [software](CITATION.cff) and record the Runner and HEC-RAS versions used.

RAS Parallel Runner is available under the [MIT License](LICENSE). HEC-RAS is installed separately. Third-party software and data retain their own terms.
