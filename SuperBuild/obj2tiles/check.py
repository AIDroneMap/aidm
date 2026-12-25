"""Check the Obj2Tiles that was just installed on small models of its own.

Usage: check.py <Obj2Tiles program> <install folder of the SuperBuild>

The SuperBuild runs this after it installs Obj2Tiles, so a build stops when

- a model with an 8-bit, a 16-bit or a float texture gives no tileset, a
  black texture, a tilted model, or leaves scratch files behind;
- an input that Obj2Tiles cannot read ends with exit code 0 or leaves a
  tileset;
- libktx is in the install folder or inside the program. The release brings
  it, and the engine never uses it.

It needs no package beyond Python's own.
"""

import json
import math
import os
import re
import struct
import subprocess
import sys
import tempfile
import zlib
from pathlib import Path


TEXTURE_SIZE = 64
# The model is a grid of GRID x GRID cells of 1 m, HEIGHT m high in the middle.
GRID = 8
HEIGHT = 2
LAT, LON, ALT = 45.0, 9.0, 100.0

KTX_LIBRARY = re.compile(r"^(lib)?ktx.*\.(dll|so|dylib)", re.IGNORECASE)


def png(level):
    """An 8-bit RGB PNG, as the texturing writes for photos."""
    rows = b"".join(b"\0" + bytes(int(255 * level(x, y)) for x in range(TEXTURE_SIZE) for _ in range(3))
                    for y in range(TEXTURE_SIZE))
    chunks = ((b"IHDR", struct.pack(">IIBBBBB", TEXTURE_SIZE, TEXTURE_SIZE, 8, 2, 0, 0, 0)),
              (b"IDAT", zlib.compress(rows)), (b"IEND", b""))
    return b"\x89PNG\r\n\x1a\n" + b"".join(
        struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))
        for kind, data in chunks)


def tiff(level, code, bits, sample_format, scale):
    """A one-band TIFF in one deflate strip, with the tags the texturing writes:
    RGB with one sample per pixel."""
    values = [scale(level(x, y)) for y in range(TEXTURE_SIZE) for x in range(TEXTURE_SIZE)]
    strip = zlib.compress(struct.pack("<%d%s" % (len(values), code), *values))
    short, long = 3, 4
    tags = ((256, long, TEXTURE_SIZE), (257, long, TEXTURE_SIZE), (258, short, bits),
            (259, short, 8), (262, short, 2), (273, long, 8), (277, short, 1),
            (278, long, TEXTURE_SIZE), (279, long, len(strip)), (284, short, 1),
            (339, short, sample_format))
    strip += b"\0" * (len(strip) % 2)
    return (struct.pack("<2sHI", b"II", 42, 8 + len(strip)) + strip + struct.pack("<H", len(tags))
            + b"".join(struct.pack("<HHII", tag, kind, 1, value) for tag, kind, value in tags)
            + struct.pack("<I", 0))


def reflectance(x, y):
    """Low values, as a calibrated band has: read by the range of their type they come out black."""
    return 0.02 + 0.2 * ((x // 8 + y // 8) % 2)


def black(x, y):
    return 0


TEXTURES = {
    "8-bit": ("texture.png", png(reflectance)),
    "16-bit": ("texture.tif", tiff(reflectance, "H", 16, 1, lambda value: int(10000 * value))),
    "float": ("texture.tif", tiff(reflectance, "f", 32, 3, float)),
}


def write_model(folder, texture_name, texture):
    """Write a textured OBJ whose Z axis points up, and return its path."""
    folder.mkdir()
    (folder / texture_name).write_bytes(texture)
    (folder / "model.mtl").write_text("newmtl material0\nKd 1 1 1\nmap_Kd %s\n" % texture_name)
    lines = ["mtllib model.mtl"]
    side = range(GRID + 1)
    for y in side:
        for x in side:
            z = HEIGHT * math.sin(math.pi * x / GRID) * math.sin(math.pi * y / GRID)
            lines.append("v %f %f %f" % (x, y, z))
    lines += ["vt %f %f" % (x / GRID, y / GRID) for y in side for x in side]
    lines.append("usemtl material0")
    for y in range(GRID):
        for x in range(GRID):
            a = y * (GRID + 1) + x + 1
            b, c, d = a + 1, a + GRID + 2, a + GRID + 1
            lines += ["f %d/%d %d/%d %d/%d" % (a, a, b, b, c, c), "f %d/%d %d/%d %d/%d" % (a, a, c, c, d, d)]
    model = folder / "model.obj"
    model.write_text("\n".join(lines) + "\n")
    return model


def run(program, model, output):
    """Run Obj2Tiles with the options of modules/ogctiles.py."""
    command = [str(program), str(model), str(output), "-t", "--divisions", "0",
               "--lat", str(LAT), "--lon", str(LON), "--alt", str(ALT)]
    return subprocess.run(command, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                          text=True, errors="replace", timeout=300)


def stop(name, reason, result=None):
    raise SystemExit("Obj2Tiles check, %s: %s%s" % (name, reason, "\n" + result.stdout if result else ""))


def tile_uris(tile):
    """Return the content files that a tile of tileset.json and its children name."""
    uris = {tile["content"]["uri"]} if tile.get("content") else set()
    for child in tile.get("children") or ():
        uris |= tile_uris(child)
    return uris


def read_tile(path):
    """Return the glTF JSON and the binary data of a b3dm tile."""
    data = path.read_bytes()
    lengths = struct.unpack_from("<4s6I", data)
    glb = data[28 + sum(lengths[3:7]):]
    size = struct.unpack_from("<I", glb, 12)[0]
    return json.loads(glb[20:20 + size]), glb[28 + size:]


def tile_image(path):
    """Return the bytes of the first image of a b3dm tile."""
    gltf, binary = read_tile(path)
    view = gltf["bufferViews"][gltf["images"][0]["bufferView"]]
    start = view.get("byteOffset", 0)
    return binary[start:start + view["byteLength"]]


def check_level(name, root, tile):
    """Stop unless the Z axis of the OBJ points away from the Earth at LAT, LON."""
    gltf, _ = read_tile(tile)
    positions = gltf["accessors"][gltf["meshes"][0]["primitives"][0]["attributes"]["POSITION"]]
    height = positions["max"][2] - positions["min"][2]
    if abs(height - HEIGHT) > 1e-3:
        stop(name, "the tile's Z axis is not the height of the model: it spans %s" % height)
    # A viewer turns the Y axis of glTF up first, which takes Z to -Y, the
    # second column of the transform. -t is what makes up for that.
    transform = root["transform"]
    up = [-value for value in transform[4:7]]
    lat, lon = math.radians(LAT), math.radians(LON)
    expected = (math.cos(lat) * math.cos(lon), math.cos(lat) * math.sin(lon), math.sin(lat))
    if any(abs(a - b) > 1e-6 for a, b in zip(up, expected)):
        stop(name, "the model is not level: its Z axis points to %s, not to %s" % (up, expected))


def make_tiles(program, folder, name, texture_name, texture):
    """Tile a model with the given texture, check what is written and return the image of a tile."""
    model = write_model(folder / name, texture_name, texture)
    output = folder / (name + "-tiles")
    result = run(program, model, output)
    if result.returncode != 0:
        stop(name, "exit code %d" % result.returncode, result)
    if not (output / "tileset.json").is_file():
        stop(name, "no tileset.json", result)
    root = json.loads((output / "tileset.json").read_text(encoding="utf-8"))["root"]
    tiles = tile_uris(root)
    expected = tiles | {"tileset.json"}
    written = {path.relative_to(output).as_posix() for path in output.rglob("*") if path.is_file()}
    if written != expected or (output / ".temp").exists():
        stop(name, "tileset.json names %s, the output holds %s" % (sorted(expected), sorted(written)), result)
    # The first name is a tile of LOD-0, which has every vertex of the model.
    tile = output / min(tiles)
    check_level(name, root, tile)
    return tile_image(tile)


def check_textures(program, folder):
    black_image = make_tiles(program, folder, "black", "texture.png", png(black))
    for name, (texture_name, texture) in TEXTURES.items():
        if make_tiles(program, folder, name, texture_name, texture) == black_image:
            stop(name, "the texture comes out black")
        print("Obj2Tiles check: %s texture gives a level tileset" % name)


def check_unreadable(program, folder):
    broken = write_model(folder / "broken-texture", "texture.tif", TEXTURES["float"][1][:64])
    no_model = folder / "not-a-model.obj"
    no_model.write_text("not a model\n")
    for name, model in (("unreadable texture", broken), ("unreadable model", no_model)):
        output = folder / (model.stem + "-" + model.parent.name)
        result = run(program, model, output)
        if result.returncode == 0:
            stop(name, "exit code 0", result)
        if (output / "tileset.json").exists():
            stop(name, "a tileset.json for an input it refused", result)
        print("Obj2Tiles check: %s gives exit code %d" % (name, result.returncode))


def check_no_ktx(program, install):
    found = [os.path.join(parent, name) for parent, _, files in os.walk(install)
             for name in files if KTX_LIBRARY.match(name)]
    if found:
        stop("libktx", "it is in the install folder: %s" % ", ".join(found))
    # The program is a .NET single file. It ends with a list of the files inside
    # it, where each name follows a byte with its length.
    content = program.read_bytes()
    inside = [name for name in ("Obj2Tiles.dll", "ktx.dll", "libktx.so", "libktx.dylib")
              if bytes([len(name)]) + name.encode() in content]
    if inside != ["Obj2Tiles.dll"]:
        stop("libktx", "expected Obj2Tiles.dll and no libktx inside %s, found %s" % (program, inside))
    print("Obj2Tiles check: no libktx")


def main(program, install):
    check_no_ktx(program, install)
    with tempfile.TemporaryDirectory(prefix="obj2tiles-check-") as folder:
        check_textures(program, Path(folder))
        check_unreadable(program, Path(folder))


if __name__ == "__main__":
    main(Path(sys.argv[1]), Path(sys.argv[2]))
