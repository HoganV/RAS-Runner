# RAS Parallel Runner

Run independent HEC-RAS plans side by side on Windows. Choose a CPU and memory budget, follow each plan as it runs, and open the verified results in HEC-RAS.

**[Download Windows x64 Portable](https://github.com/HoganV/RAS-Runner/releases)** · [User Guide](docs/user-guide.md) · [Changelog](CHANGELOG.md)

Stable download: 0.1.0 · [Download 1.0.0rc2 pre-release](https://github.com/HoganV/RAS-Runner/releases/tag/v1.0.0rc2) · Screenshots below: 1.0.0rc1 ([build from source](CONTRIBUTING.md)).

![Monitor stage](docs/screenshots/monitor.png)

## What You Can Do

- **Smart Skip:** Skip plans whose inputs and HDF results are already current, or force a clean rerun when needed.
- **Match project versions:** Auto-select an installed HEC-RAS release matching the project's saved version, or switch manually in the header.
- **Share geometry preprocessing:** Reuse one geometry preprocessing pass across compatible unsteady plans instead of preprocessing each plan separately.
- **Control the live queue:** Promote or cancel individual plans, reduce active workers mid-batch, drain after current runs, or cancel cleanly.
- **Verify and export:** Check completed HDFs for volume and WSEL error, review logs, export CSV/Markdown/JSON, and open in HEC-RAS.
- **Scale workflows:** Run queues, core benchmarks, and parameter sweeps ([Batch Tools](docs/experiments.md)), or dispatch via [Remote Execution](docs/remote.md).

## Screenshots

| Welcome | Plans |
| --- | --- |
| ![Welcome](docs/screenshots/welcome.png) | ![Plans](docs/screenshots/plans.png) |

| Run Setup | Results |
| --- | --- |
| ![Run setup](docs/screenshots/setup.png) | ![Results](docs/screenshots/results.png) |

*Welcome illustration: Baxter River upper reach from the [USACE HEC-RAS 7.0.2 Example Projects](https://www.hec.usace.army.mil/software/hec-ras/download.aspx). Screenshots show example data.*

## Quick Start

Requires Windows 10 or 11 (64-bit) and HEC-RAS installed separately.

1. Open your chosen HEC-RAS version once interactively to accept its terms.
2. Download and extract the entire portable ZIP to a short local folder outside OneDrive or SharePoint, then run `RasParallelRunner.exe`.
3. Open, drop, or pick a recent `.prj` file, check the selected HEC-RAS version, pick independent plans, and set workers, cores per plan, and a fresh output folder.
4. Run the batch, follow live progress, inspect QA results, and use **Open Output Folder** in `0.1.0` (or **Open in HEC-RAS** from `1.0.0rc1`) to review outputs.

## Storage & Outputs

Each **Working copy** batch creates one full project copy with terrain in a fresh output folder, leaving the source intact. Scratch files clean up automatically while retaining failed workers or recovery files on error. Skipped plans point to their verified source HDFs. Explicit **In-place copy-back** can publish verified results back when confirmed.

## Documentation

[User Guide](docs/user-guide.md) · [Batch Tools](docs/experiments.md) · [Remote Execution](docs/remote.md) · [Changelog](CHANGELOG.md) · [Contributing](CONTRIBUTING.md)
