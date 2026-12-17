"""Test-only Windows launcher. No Runner, RAS Commander or HDF dependencies."""

import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path


def main() -> int:
    root = Path(os.environ["RPR_SIM_ROOT"])
    if sys.argv[1:] == ["--child"]:
        time.sleep(150)  # Safety stop if a broken supervisor leaks this descendant.
        return 1

    flag, project_arg, plan_arg = sys.argv[1:]
    project, plan = Path(project_arg), Path(plan_arg)
    if not (
        flag == "-c"
        and project.parent == plan.parent == Path.cwd()
        and project.resolve().is_relative_to(root / "scratch")
        and plan.resolve().is_relative_to(root / "scratch")
        and project.is_file()
        and plan.is_file()
        and project.stem == plan.stem
    ):
        raise ValueError(f"Expected a staged project and plan, got {sys.argv!r} in {Path.cwd()}")

    number = plan.suffix.removeprefix(".p")
    scenario = json.loads((root / "scenarios.json").read_text())[number]
    flags = dict(
        line.lower().split("=", 1) for line in plan.read_text().splitlines() if "=" in line
    )
    if flags["run unet"].strip() == "0":
        # The geometry-only invocation must not compute a plan result.
        with (root / "geometry.log").open("a") as log:
            log.write(f"{number}\n")
        shutil.copyfile(root / "geometry.hdf", project.with_suffix(".g01.hdf"))
        project.with_suffix(".c01").write_bytes(b"compiled tables")
        return 0

    record = {
        "pid": os.getpid(),
        "worker": os.getppid(),
        "project": project_arg,
        "plan": plan_arg,
        "affinity": os.environ.get("KMP_AFFINITY"),
        "reuse": flags["run htab"].strip() == "0"
        and flags.get("unet use existing ib tables", "").strip() == "-1",
    }
    child = None
    if scenario == "hang":
        child = subprocess.Popen([sys.executable, "--child"])
        record["child"] = child.pid

    (root / f"{number}.json").write_text(json.dumps(record))
    bco = project.with_suffix(f".bco{number}")
    bco.write_text("Starting Unsteady Flow Computations\n01JAN2025 03:00:00\n")
    if child is not None:
        return child.wait()
    if scenario == "wait":
        # The test releases the solver after receiving live progress over IPC.
        deadline = time.monotonic() + 120
        while not (root / f"{number}.go").exists():
            if time.monotonic() > deadline:
                raise TimeoutError("No acknowledgement of live progress")
            time.sleep(0.02)
    elif scenario == "crash":
        os._exit(42)
    elif scenario == "missing":
        return 0
    elif scenario not in {"complete", "incomplete", "mismatch"}:
        raise ValueError(scenario)

    # Copy bytes, not timestamps: the result must be fresh for this execution.
    shutil.copyfile(root / f"{number}.hdf", plan.with_suffix(plan.suffix + ".hdf"))
    with bco.open("a") as stream:
        stream.write("01JAN2025 06:00:00\nComplete Process\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
