"""Check that the FPCFilter that was just built gives one spacing for one cloud.

Usage: check.py <FPCFilter program>

The SuperBuild runs this after it installs FPCFilter, so a build whose
FPCFilter gives another spacing across runs or thread counts stops. It needs
no package beyond Python's own.
"""

import json
import subprocess
import sys
import tempfile
from pathlib import Path


# Two flat grids with the same number of points. The spacing of the first is
# 4 cm and that of the second 5 cm, so both are equally frequent, and a random
# sample gives either.
GRID_STEPS = (0.05, 0.065)
GRID_SIDE = 100
SPACING = 0.04


def write_cloud(path):
    """Write the two grids, 100 m apart, as an ASCII PLY file."""
    points = [(grid * 100 + i * step, j * step)
              for grid, step in enumerate(GRID_STEPS)
              for i in range(GRID_SIDE) for j in range(GRID_SIDE)]
    with open(path, "w", newline="\n") as f:
        f.write("ply\nformat ascii 1.0\n")
        f.write(f"element vertex {len(points)}\n")
        f.write("property float x\nproperty float y\nproperty float z\n")
        f.write("property uchar red\nproperty uchar green\nproperty uchar blue\n")
        f.write("property uchar views\nend_header\n")
        for x, y in points:
            f.write(f"{x:.3f} {y:.3f} 0.000 128 128 128 3\n")


def spacing(program, cloud, folder, concurrency):
    """Filter the cloud with the options of modules/point_cloud.py; return its spacing."""
    stats = folder / "stats.json"
    command = [str(program), "--input", str(cloud), "--output", str(folder / "filtered.ply"),
               "--concurrency", str(concurrency), "--meank", "16", "--std", "2.5",
               "--stats", str(stats)]
    result = subprocess.run(command, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                            text=True, errors="replace", timeout=120)
    if result.returncode != 0:
        raise SystemExit(f"FPCFilter failed with exit code {result.returncode}\n{result.stdout}")
    return json.loads(stats.read_text())["spacing"]


def main(program):
    with tempfile.TemporaryDirectory(prefix="fpcfilter-check-") as name:
        folder = Path(name)
        cloud = folder / "cloud.ply"
        write_cloud(cloud)
        for run in range(1, 9):
            for concurrency in (1, 4):
                found = spacing(program, cloud, folder, concurrency)
                if found != SPACING:
                    raise SystemExit(f"FPCFilter gave the spacing {found} and not {SPACING} "
                                     f"with --concurrency {concurrency} on run {run}")
        print(f"FPCFilter check: the spacing is {SPACING} in every run")


if __name__ == "__main__":
    main(Path(sys.argv[1]))
