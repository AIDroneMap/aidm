import unittest

from modules.rollingshutter import RS_DATABASE, get_rolling_shutter_readout, make_model_key


class StubPhoto:
    def __init__(self, camera_make, camera_model, megapixels):
        self.camera_make = camera_make
        self.camera_model = camera_model
        self._megapixels = megapixels

    def get_capture_megapixels(self):
        return self._megapixels


class TestRollingShutter(unittest.TestCase):
    def test_dji_mini_5_pro_in_database(self):
        self.assertIn(make_model_key("DJI", "FC9313"), RS_DATABASE)

    def test_dji_mini_5_pro_12_5mp(self):
        photo = StubPhoto("DJI", "FC9313", 12.5)
        self.assertEqual(get_rolling_shutter_readout(photo), 30.0)

    def test_dji_mini_5_pro_50mp(self):
        photo = StubPhoto("DJI", "FC9313", 50.0)
        self.assertEqual(get_rolling_shutter_readout(photo), 45.0)


if __name__ == '__main__':
    unittest.main()
