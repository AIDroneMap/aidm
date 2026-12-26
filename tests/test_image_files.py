import os
import shutil
import tempfile
import unittest

from modules import image_files


class TestImageFiles(unittest.TestCase):
    def setUp(self):
        self.project = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.project, ignore_errors=True)
        self.images = os.path.join(self.project, "images")
        os.mkdir(self.images)

    def write(self, name, content="x"):
        with open(os.path.join(self.images, name), "w") as f:
            f.write(content)

    def test_scan_takes_only_files_of_the_user(self):
        for name in ["a.JPG", "b.tif", "video.mp4", "b_mask.png", "c_mask.JPG", "notes.txt", "video.srt",
                     "video_0_0.jpg", "video_1_30.jpg", "photo_1_30.jpg"]:
            self.write(name)
        os.mkdir(os.path.join(self.images, "folder.jpg"))
        expected = {"a.JPG": 1, "b.tif": 1, "video.mp4": 1, "photo_1_30.jpg": 1}

        # The list of the frames is missing or cut off when an extraction was stopped
        self.assertEqual(image_files.scan(self.images), expected)
        self.write("frames.json", '["video_0_0')
        self.assertEqual(image_files.scan(self.images), expected)
        self.write("frames.json", '["video_0_0.jpg", "video_1_30.jpg"]')
        self.assertEqual(image_files.scan(self.images), expected)
        self.assertEqual(image_files.scan(os.path.join(self.project, "missing")), {})

    def test_frames_list_holds_plain_file_names(self):
        for name in ["video.mp4", "video_0_0.jpg", "other.jpg"]:
            self.write(name)
        self.write("frames.json", '["other.jpg", "gone.jpg"]')
        self.assertEqual(image_files.video_frames(self.images), ["other.jpg", "gone.jpg"])
        self.write("frames.json", "[]")
        self.assertEqual(image_files.video_frames(self.images), [])

        for content in ['["other.jpg", "folder/other.jpg"]', '["../other.jpg"]', '["/other.jpg"]', '["other.jpg", 1]',
                        '[["other.jpg"]]', '[null]', '[""]', '{"other.jpg": 1}', '"other.jpg"', 'null']:
            with self.subTest(content=content):
                self.write("frames.json", content)
                self.assertEqual(image_files.video_frames(self.images), ["video_0_0.jpg"])

    def test_log_names_a_few_files(self):
        changes = image_files.Changes(added=["%d.jpg" % i for i in range(9, 0, -1)], replaced=["b.jpg", "a.jpg"])
        self.assertEqual(str(changes), "9 added (1.jpg, 2.jpg, 3.jpg and 6 more), 2 replaced (a.jpg, b.jpg)")

    def test_unreadable_record_is_no_record(self):
        self.write("a.jpg")
        with open(os.path.join(self.project, image_files.FILENAME), "w") as f:
            f.write('{"files": ')
        self.assertFalse(image_files.find_changes(self.project))

        image_files.save(self.project, {}, {})
        self.assertEqual(image_files.find_changes(self.project).added, ["a.jpg"])


if __name__ == "__main__":
    unittest.main()
