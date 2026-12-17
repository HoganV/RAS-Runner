"""Small synthetic project and result files shared by solver-free tests."""

from pathlib import Path

import h5py
import numpy as np


def write_modified_terrain(terrain: Path) -> Path:
    """Write local edits over a sibling terrain with a tile unrelated to either stem."""
    terrain.mkdir(parents=True, exist_ok=True)
    with h5py.File(terrain / "Base.hdf", "w") as base:
        base.create_group("Terrain/tile").attrs["File"] = b"elevation.tif"
    (terrain / "elevation.tif").write_bytes(b"synthetic tile")
    modified = terrain / "Modified.hdf"
    with h5py.File(modified, "w") as wrapper:
        wrapper.create_group("Modifications/Notch")
        wrapper["Terrain"] = h5py.ExternalLink("Base.hdf", "/Terrain")
    return modified


def write_synthetic_plan_hdf(
    hdf_path: Path,
    *,
    project_stem: str,
    plan_number: str,
    plan_title: str,
    complete: bool = True,
    volume_error_pct: float = 0.05,
    max_wsel_error: float = 0.02,
    extra_messages: list[str] | None = None,
    geom_ms: float = 1200.0,
    unsteady_ms: float = 4500.0,
) -> None:
    """Create a synthetic HEC-RAS 6.6-compatible plan HDF5 file via ``h5py``."""
    messages = [
        "Computation Task",
        "Preprocessing Geometry",
        "Unsteady Flow Computations",
    ]
    if extra_messages:
        messages.extend(extra_messages)
    if complete:
        messages.append("Complete Process")
    messages_text = "\n".join(messages) + "\n"

    with h5py.File(hdf_path, "w") as handle:
        plan_info = handle.create_group("Plan Data/Plan Information")
        plan_info.attrs["Plan Filename"] = np.bytes_(f"{project_stem}.p{plan_number}")
        plan_info.attrs["Plan Name"] = np.bytes_(plan_title)
        plan_info.attrs["Simulation Start Time"] = np.bytes_("01Jan2025 00:00:00")
        plan_info.attrs["Simulation End Time"] = np.bytes_("01Jan2025 06:00:00")

        summary = handle.create_group("Results/Summary")
        summary.create_dataset(
            "Compute Messages (text)",
            data=np.bytes_(messages_text),
        )
        process_dtype = np.dtype(
            [
                ("Process", "S48"),
                ("Filename", "S48"),
                ("Compute Time (ms)", "<f8"),
            ]
        )
        process_rows = np.array(
            [
                (
                    b"Preprocessing Geometry",
                    f"{project_stem}.g01.hdf".encode("ascii"),
                    geom_ms,
                ),
                (
                    b"Unsteady Flow Computations",
                    f"{project_stem}.p{plan_number}.hdf".encode("ascii"),
                    unsteady_ms,
                ),
            ],
            dtype=process_dtype,
        )
        summary.create_dataset("Compute Processes", data=process_rows)

        unsteady_summary = handle.create_group("Results/Unsteady/Summary")
        unsteady_summary.attrs["Maximum WSEL Error"] = float(max_wsel_error)

        vol_acct = unsteady_summary.create_group("Volume Accounting")
        vol_acct.attrs["Error Percent"] = float(volume_error_pct)
        vol_acct.attrs["Error"] = float(abs(volume_error_pct) * 2.0)
        vol_acct.attrs["Vol Accounting in"] = np.bytes_("Acre Feet")


def create_synthetic_project(
    tmp_path: Path,
    plan_numbers: list[str],
    *,
    stem: str = "SyntheticModel",
) -> Path:
    """Write only the source files. Tests supply their own executable."""
    project_dir = tmp_path / "source_project"
    project_dir.mkdir(parents=True, exist_ok=True)

    prj_lines = [
        f"Proj Title={stem} Workflow Test",
        f"Current Plan=p{plan_numbers[0]}",
        "English Units",
        "Geom File=g01",
    ]
    for num in plan_numbers:
        prj_lines.append(f"Unsteady File=u{num}")
    for num in plan_numbers:
        prj_lines.append(f"Plan File=p{num}")

    project_prj = project_dir / f"{stem}.prj"
    project_prj.write_text("\n".join(prj_lines) + "\n", encoding="utf-8")

    (project_dir / f"{stem}.g01").write_text(
        "Geom Title=Base Geometry\nProgram Version=6.60\n",
        encoding="utf-8",
    )
    with h5py.File(project_dir / f"{stem}.g01.hdf", "w") as geom_hdf:
        geom_hdf.create_group("Geometry")

    (project_dir / "Boundary.dss").write_bytes(b"SYNTHETIC-DSS-INPUT-DATA")
    (project_dir / f"{stem}.rasmap").write_text(
        "<RASMapper><Version>2.0.0</Version></RASMapper>\n",
        encoding="utf-8",
    )

    terrain_dir = project_dir / "Terrain"
    terrain_dir.mkdir(exist_ok=True)
    (terrain_dir / "dem.tif").write_bytes(b"SYNTHETIC-TERRAIN-RASTER")

    for num in plan_numbers:
        (project_dir / f"{stem}.u{num}").write_text(
            f"Flow Title=Event {num}\nProgram Version=6.60\nDSS File=Boundary.dss\n",
            encoding="utf-8",
        )
        (project_dir / f"{stem}.p{num}").write_text(
            "\n".join(
                [
                    f"Plan Title=Synthetic Plan {num}",
                    "Program Version=6.60",
                    f"Short Identifier=P{num}",
                    "Simulation Date=01JAN2025,0000,01JAN2025,0600",
                    "Geom File=g01",
                    f"Flow File=u{num}",
                    "Run HTab=-1",
                    "Run UNet=-1",
                    "Run PostProcess=-1",
                    "UNET D2 Cores=2",
                ]
            )
            + "\n",
            encoding="utf-8",
        )
    return project_prj


def project_with_placeholder(
    tmp_path: Path, plan_numbers: list[str], *, stem: str = "SyntheticModel"
) -> tuple[Path, Path]:
    """Add a non-runnable executable placeholder for tests with mocked workers."""
    project_prj = create_synthetic_project(tmp_path, plan_numbers, stem=stem)
    fake_ras_exe = tmp_path / "hecras" / "6.6" / "Ras.exe"
    fake_ras_exe.parent.mkdir(parents=True, exist_ok=True)
    fake_ras_exe.write_bytes(b"FAKE-RAS-EXECUTABLE")
    return project_prj, fake_ras_exe
