"""Check the dem2mesh that was just built on DSMs that crashed the pinned source.

Usage: check.py <dem2mesh program>

The SuperBuild runs this after it installs dem2mesh, so a build whose
dem2mesh crashes on them, or gives different bytes across runs and thread
counts, stops. It needs no package beyond Python's own.
"""

import re
import subprocess
import sys
import tempfile
from pathlib import Path


# 38 x 17 synthetic heights, found by fuzzing. With the tile length and the
# vertex count below, three neighbouring cells on a block seam become a
# doubled triangle whose centre is its middle vertex.
DOUBLED_TRIANGLE = Path(__file__).resolve().parent / "doubled-triangle.asc"

# One valid cell: the mesh has no triangle and no vertex.
NO_TRIANGLE = """\
ncols 4
nrows 4
xllcorner 0
yllcorner 0
cellsize 1
NODATA_value -9999
-9999 -9999 -9999 -9999
-9999 5 -9999 -9999
-9999 -9999 -9999 -9999
-9999 -9999 -9999 -9999
"""


def mesh_size(program, dsm, output, tile_length, vertex_count, concurrency=1):
    """Build a mesh with the options of modules/mesh.py; return its vertex and face counts."""
    command = [str(program), "-inputFile", str(dsm), "-outputFile", str(output),
               "-maxTileLength", str(tile_length), "-maxVertexCount", str(vertex_count),
               "-maxConcurrency", str(concurrency), "-edgeSwapThreshold", "0.15", "-verbose"]
    result = subprocess.run(command, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                            text=True, errors="replace", timeout=120)
    if result.returncode != 0:
        raise SystemExit(f"dem2mesh failed on {dsm.name} with exit code {result.returncode}\n{result.stdout}")
    header = output.read_bytes().split(b"end_header", 1)[0].decode()
    return tuple(int(re.search(rf"element {name} (\d+)", header).group(1))
                 for name in ("vertex", "face"))


def main(program):
    with tempfile.TemporaryDirectory(prefix="dem2mesh-check-") as folder:
        output = Path(folder) / "mesh-c1.ply"
        vertices, faces = mesh_size(program, DOUBLED_TRIANGLE, output, 16, 14)
        if vertices == 0 or faces == 0:
            raise SystemExit(f"dem2mesh wrote an empty mesh for {DOUBLED_TRIANGLE.name}")
        baseline = output.read_bytes()
        for run in (1, 2):
            multi_output = Path(folder) / f"mesh-c4-{run}.ply"
            mesh_size(program, DOUBLED_TRIANGLE, multi_output, 16, 14, concurrency=4)
            if multi_output.read_bytes() != baseline:
                raise SystemExit(
                    f"dem2mesh gave different bytes for {DOUBLED_TRIANGLE.name} "
                    f"with -maxConcurrency 4 on run {run}"
                )
        print(f"dem2mesh check: {DOUBLED_TRIANGLE.name} gives {vertices} vertices, {faces} faces")

        dsm = Path(folder) / "no-triangle.asc"
        dsm.write_text(NO_TRIANGLE)
        empty_output = Path(folder) / "mesh-empty.ply"
        if mesh_size(program, dsm, empty_output, 2000, 100) != (0, 0):
            raise SystemExit(f"dem2mesh made a mesh out of {dsm.name}")
        print(f"dem2mesh check: {dsm.name} gives an empty mesh")


if __name__ == "__main__":
    main(Path(sys.argv[1]))
