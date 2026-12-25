import json
import os
import tempfile
import unittest
from types import SimpleNamespace
from pyproj import CRS
from modules.gcp import GCPFile
from modules.osfm import OSFMContext, get_submodel_argv, get_submodel_args_dict
from modules import config, location
from modules.types import ODM_GeoRef, ODM_Reconstruction

class TestOSFM(unittest.TestCase):
    def setUp(self):
        pass

    def test_get_submodel_argv(self):
        # Base
        args = config.config(["--project-path", "/datasets"])
        
        self.assertEqual(get_submodel_argv(args)[1:], 
            ['--orthophoto-cutline', '--dem-euclidean-map', '--skip-3dmodel', '--skip-report'])
        self.assertEqual(get_submodel_argv(args, "/submodels", "submodel_0000")[1:], 
            ['--orthophoto-cutline', '--dem-euclidean-map', '--skip-3dmodel', '--skip-report', '--project-path', '/submodels', 'submodel_0000'])        

        # Base + project name
        args = config.config(["--project-path", "/datasets", "brighton"])
        self.assertEqual(get_submodel_argv(args)[1:], 
            ['--orthophoto-cutline', '--dem-euclidean-map', '--skip-3dmodel', '--skip-report'])
        self.assertEqual(get_submodel_argv(args, "/submodels", "submodel_0000")[1:], 
            ['--orthophoto-cutline', '--dem-euclidean-map', '--skip-3dmodel', '--skip-report', '--project-path', '/submodels', 'submodel_0000'])        

        # Project name + base
        args = config.config(["brighton", "--project-path", "/datasets"])
        self.assertEqual(get_submodel_argv(args)[1:], 
            ['--orthophoto-cutline', '--dem-euclidean-map', '--skip-3dmodel', '--skip-report'])
        self.assertEqual(get_submodel_argv(args, "/submodels", "submodel_0000")[1:], 
            ['--orthophoto-cutline', '--dem-euclidean-map', '--skip-3dmodel', '--skip-report', '--project-path', '/submodels', 'submodel_0000'])        

        # Crop
        args = config.config(["brighton", "--project-path", "/datasets", "--crop", "0"])
        self.assertEqual(get_submodel_argv(args)[1:], 
            ['--crop', '0.015625', '--orthophoto-cutline', '--dem-euclidean-map', '--skip-3dmodel', '--skip-report'])
        self.assertEqual(get_submodel_argv(args, "/submodels", "submodel_0000")[1:], 
            ['--crop', '0.015625', '--orthophoto-cutline', '--dem-euclidean-map', '--skip-3dmodel', '--skip-report', '--project-path', '/submodels', 'submodel_0000'])        

        # With sm-cluster, pc-csv and others
        args = config.config(["--project-path", "/datasets", "--split", "200", "--pc-csv"])
        self.assertEqual(get_submodel_argv(args)[1:], 
            ['--orthophoto-cutline', '--dem-euclidean-map', '--skip-3dmodel', '--skip-report'])
        self.assertEqual(get_submodel_argv(args, "/submodels", "submodel_0000")[1:], 
            ['--orthophoto-cutline', '--dem-euclidean-map', '--skip-3dmodel', '--skip-report', '--project-path', '/submodels', 'submodel_0000'])        

        # Cameras JSON
        args = config.config(["--project-path", "/datasets", "--cameras", os.path.join(os.path.dirname(os.path.realpath(__file__)), "assets", "sample.json")])
        self.assertEqual(get_submodel_argv(args)[1:], 
            ['--cameras', '{"test": "1"}', '--orthophoto-cutline', '--dem-euclidean-map', '--skip-3dmodel', '--skip-report'])
        
        # Camera JSON string
        args = config.config(["--project-path", "/datasets", "--cameras", '{"test": "1"}'])
        self.assertEqual(get_submodel_argv(args)[1:], 
            ['--cameras', '{"test": "1"}', '--orthophoto-cutline', '--dem-euclidean-map', '--skip-3dmodel', '--skip-report'])
    
    def test_get_submodel_argv_dict(self):
        # Base
        args = config.config(["--project-path", "/datasets"])
        
        self.assertEqual(get_submodel_args_dict(args), 
            {'orthophoto-cutline': True, 'skip-3dmodel': True, 'dem-euclidean-map': True, 'skip-report': True})

    def test_get_submodel_argv_drops_copy_to(self):
        args = config.config(["--project-path", "/datasets", "--copy-to", "/target", "--crop", "5", "--cog"])
        expected = ['--crop', '5.0', '--orthophoto-cutline', '--dem-euclidean-map', '--skip-3dmodel', '--skip-report']

        # No copy target reaches a submodel, and the other options are unchanged
        # (--cog is dropped as before)
        for argv in (get_submodel_argv(args),
                     get_submodel_argv(args, "/submodels", "submodel_0000")):
            self.assertNotIn('--copy-to', argv)
            self.assertNotIn('/target', argv)

        self.assertEqual(get_submodel_argv(args)[1:], expected)
        self.assertEqual(get_submodel_argv(args, "/submodels", "submodel_0000")[1:],
            expected + ['--project-path', '/submodels', 'submodel_0000'])

        self.assertNotIn('copy-to', get_submodel_args_dict(args))

    def test_get_submodel_argv_drops_split_image_groups(self):
        args = config.config(["--project-path", "/datasets", "--split-image-groups", "/datasets/groups.txt", "--crop", "5"])
        expected = ['--crop', '5.0', '--orthophoto-cutline', '--dem-euclidean-map', '--skip-3dmodel', '--skip-report']

        for argv in (get_submodel_argv(args),
                     get_submodel_argv(args, "/submodels", "submodel_0000")):
            self.assertNotIn('--split-image-groups', argv)
            self.assertNotIn('/datasets/groups.txt', argv)

        self.assertEqual(get_submodel_argv(args)[1:], expected)
        self.assertEqual(get_submodel_argv(args, "/submodels", "submodel_0000")[1:],
            expected + ['--project-path', '/submodels', 'submodel_0000'])

        self.assertNotIn('split-image-groups', get_submodel_args_dict(args))


class TestSetupReferenceLLA(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.images_path = os.path.join(self.tmp.name, "images")
        self.opensfm_path = os.path.join(self.tmp.name, "opensfm")
        os.makedirs(self.images_path)
        os.makedirs(self.opensfm_path)

        photo = SimpleNamespace(
            filename="a.jpg",
            latitude=44.0581,
            longitude=-121.3155,
            altitude=2019.8,
            has_geo=lambda: True,
            has_altitude=lambda: True,
            mask=None,
            width=4000,
            height=3000,
            band_name="RGB",
            band_index=0,
        )
        self.photos = [photo]
        self.args = config.config(["--project-path", self.tmp.name])
        self.reconstruction = ODM_Reconstruction(self.photos)
        self.reconstruction.georef = ODM_GeoRef(
            location.parse_srs_header("WGS84 UTM 10N"), 634900.0, 4879800.0
        )
        self.reconstruction.gcp = GCPFile(None)
        self.octx = OSFMContext(self.opensfm_path)

    def _expected_reference_lla(self):
        lon, lat = location.transform2(
            CRS.from_proj4(self.reconstruction.georef.proj4()),
            CRS.from_epsg("4326"),
            self.reconstruction.georef.utm_east_offset,
            self.reconstruction.georef.utm_north_offset,
        )
        return {"latitude": lat, "longitude": lon, "altitude": 0.0}

    def _read_reference_lla(self):
        with open(self.octx.path("reference_lla.json")) as f:
            return json.load(f)

    def _write_sentinel_reference(self):
        sentinel = {"latitude": 10.0, "longitude": 20.0, "altitude": 5.0}
        with open(self.octx.path("reference_lla.json"), "w") as f:
            json.dump(sentinel, f)
        return sentinel

    def test_setup_keeps_existing_reference_lla(self):
        sentinel = self._write_sentinel_reference()
        self.octx.setup(self.args, self.images_path, self.photos, self.reconstruction, rerun=False)
        self.assertTrue(os.path.isfile(self.octx.path("image_list.txt")))
        self.assertTrue(os.path.isfile(self.octx.get_config_file_path()))
        self.assertEqual(self._read_reference_lla(), sentinel)

    def test_setup_writes_reference_lla_for_new_project(self):
        self.octx.setup(self.args, self.images_path, self.photos, self.reconstruction, rerun=False)
        self.assertEqual(self._read_reference_lla(), self._expected_reference_lla())

    def test_setup_rewrites_reference_lla_on_rerun(self):
        self._write_sentinel_reference()
        self.octx.setup(self.args, self.images_path, self.photos, self.reconstruction, rerun=True)
        self.assertEqual(self._read_reference_lla(), self._expected_reference_lla())

if __name__ == '__main__':
    unittest.main()