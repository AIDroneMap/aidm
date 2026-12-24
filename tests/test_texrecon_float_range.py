"""Check that texrecon keeps float textures in the range of their images.

It runs the installed texrecon. The unit test job runs in the last published
image, whose texrecon can be older than the pin of the branch, so the test
runs only where AIDM_TEST_TEXRECON=1 is set. Dockerfile and gpu.Dockerfile set
it on the image they just built.
"""
import os
from pathlib import Path
import subprocess
import tempfile
import unittest


@unittest.skipUnless(os.environ.get("AIDM_TEST_TEXRECON") == "1",
                     "AIDM_TEST_TEXRECON=1 is set where the image is built")
class TestTexreconFloatRange(unittest.TestCase):
    """Two cameras look straight down at a flat model and share its middle. One
    image is brighter, so texrecon darkens it and brightens the other. The
    lowest value lies in the bright image and the highest in the dark one, so
    both corrections push past the range."""

    SIZE = 400          # pixels, also the focal length
    HEIGHT = 10.0       # each image covers 10 x 10 units
    CAMERAS = {"dark": -3.0, "bright": 3.0}

    def write_images(self, folder):
        import numpy as np
        import rasterio

        noise = np.random.default_rng(234).uniform(-0.02, 0.02, (self.SIZE, self.SIZE))
        dark = (0.3 + noise).astype(np.float32)
        bright = (0.7 + noise).astype(np.float32)
        # On the model, away from the part that both cameras see. 0 is also the
        # value of the empty areas of a texture, so they stay in the range.
        dark[180:220, 100:140] = 1.0
        bright[180:220, 260:300] = 0.0
        for name, image in (("dark", dark), ("bright", bright)):
            with rasterio.open(folder / (name + ".tif"), "w", driver="GTiff", width=self.SIZE,
                               height=self.SIZE, count=1, dtype="float32") as f:
                f.write(image, 1)
        return min(dark.min(), bright.min()), max(dark.max(), bright.max())

    def write_scene(self, folder):
        # Half a turn around x: the camera looks down.
        lines = ["%s %s 0 1 0 0 %s 0 %s 0 0" % (folder / (name + ".tif"), self.SIZE, x, self.HEIGHT)
                 for name, x in self.CAMERAS.items()]
        (folder / "scene.nvm").write_text("NVM_V3\n\n%d\n%s\n\n0\n" % (len(lines), "\n".join(lines)))

    def write_model(self, folder):
        columns, rows = 25, 13      # vertices, 0.5 units apart
        vertices = ["%s %s 0" % (x * 0.5 - 6, y * 0.5 - 3) for y in range(rows) for x in range(columns)]
        faces = []
        for y in range(rows - 1):
            for x in range(columns - 1):
                a = y * columns + x
                faces += ["3 %d %d %d" % (a, a + 1, a + columns + 1),
                          "3 %d %d %d" % (a, a + columns + 1, a + columns)]
        (folder / "model.ply").write_text("\n".join([
            "ply", "format ascii 1.0", "element vertex %d" % len(vertices),
            "property float x", "property float y", "property float z",
            "element face %d" % len(faces), "property list uchar int vertex_indices",
            "end_header", *vertices, *faces]) + "\n")

    def test_no_value_leaves_the_range_of_the_images(self):
        import numpy as np
        import rasterio
        from modules import context

        for mode in ([], ["--nadir_mode"]):
            with self.subTest(mode=mode), tempfile.TemporaryDirectory() as tmp:
                folder = Path(tmp)
                lowest, highest = self.write_images(folder)
                self.write_scene(folder)
                self.write_model(folder)
                (folder / "out").mkdir()
                # The options of stages/mvstex.py.
                result = subprocess.run(
                    [context.mvstex_path, str(folder / "scene.nvm"), str(folder / "model.ply"),
                     str(folder / "out" / "model"), "-d", "gmi", "-o", "gauss_clamping", "-t", "none",
                     "--no_intermediate_results", "--num_threads=2", "--max_texture_size=8192", *mode],
                    text=True, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
                self.assertEqual(result.returncode, 0, result.stdout)

                textures = sorted((folder / "out").glob("*_map_Kd.tif"))
                self.assertTrue(textures, result.stdout)
                values = []
                for texture in textures:
                    with rasterio.open(texture) as f:
                        self.assertEqual(f.dtypes[0], "float32")
                        values.append(f.read().ravel())
                values = np.concatenate(values)

                # Both images were moved to the brightness between them.
                textured = values[values > 0.1]
                evened = np.mean((textured > 0.4) & (textured < 0.6))
                self.assertGreater(evened, 0.5, "texrecon did not even out the brightness")
                self.assertGreaterEqual(values.min(), lowest)
                self.assertLessEqual(values.max(), highest)


if __name__ == "__main__":
    unittest.main()
