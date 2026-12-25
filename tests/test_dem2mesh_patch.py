import subprocess
import sys
import tempfile
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parent.parent
PATCH = ROOT / "docker" / "patch_dem2mesh.py"
SOURCES = Path("vendor/jmeshlib/src/MESH_STRUCTURE")

# Parts of two files of dem2mesh at commit 623c8536, the commit
# SuperBuild/CMakeLists.txt pins (JMeshLib, GPL-2.0-or-later). The files have
# CRLF line endings, which setUp() writes.
CHECK_AND_REPAIR = """\
int Triangulation::removeDuplicatedTriangles()
{
 Edge *e;
 Node *n;
 Point p;
 int i=0;

 FOREACHEDGE(e, n)
  if (!e->isOnBoundary() && e->t1->oppositeVertex(e) == e->t2->oppositeVertex(e))
  {
   p = e->t2->getCenter();
   splitTriangle(e->t2, &p, 1);
   i++;
  }

 if (i)  d_boundaries = d_handles = d_shells = 1;

 return i;
}
"""
REMOVE = """\
int Triangulation::remove%(kind)s()
{
 Node *n;
 %(type)s *%(var)s;
 int r = 0;

 n = %(list)s.head();
 do
 {
  %(var)s = (%(type)s *)n->data;
  n = n->next();
 } while (n != NULL);

 return r;
}
"""
TIN = """\
Triangulation::~Triangulation()
{
 T.freeNodes();
 V.freeNodes();
 E.freeNodes();
}
""" + "".join(REMOVE % dict(kind=kind, type=name, var=name[0].lower(), list=name[0])
              for kind, name in (("Triangles", "Triangle"), ("Edges", "Edge"), ("Vertices", "Vertex")))


class TestDem2meshPatch(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory(prefix="dem2mesh patch ")
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.check_and_repair = self.root / SOURCES / "checkAndRepair.cpp"
        self.tin = self.root / SOURCES / "tin.cpp"
        self.check_and_repair.parent.mkdir(parents=True)
        self.write(self.check_and_repair, CHECK_AND_REPAIR)
        self.write(self.tin, TIN)

    def write(self, path, text):
        path.write_bytes(text.replace("\n", "\r\n").encode())

    def read_all(self):
        return self.check_and_repair.read_bytes(), self.tin.read_bytes()

    def patch(self):
        return subprocess.run([sys.executable, str(PATCH), str(self.root)],
                              capture_output=True, text=True)

    def test_repairs_every_function_and_keeps_line_endings(self):
        result = self.patch()

        self.assertEqual(result.returncode, 0, result.stderr)
        repair, tin = self.read_all()
        self.assertIn(b"if (splitTriangle(e->t2, &p, 1) == NULL)\r\n", repair)
        self.assertIn(b"if (unlinked) removeUnlinkedElements();\r\n", repair)
        self.assertEqual(tin.count(b".head();\r\n if (n == NULL) return 0;\r\n do\r\n"), 3)
        self.assertNotIn(b"freeNodes", tin)
        for content in (repair, tin):
            self.assertEqual(content.count(b"\n"), content.count(b"\r\n"))

    def test_repeated_patch_changes_nothing(self):
        self.assertEqual(self.patch().returncode, 0)
        patched = self.read_all()

        result = self.patch()

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.read_all(), patched)

    def test_changed_source_stops_the_build_and_writes_nothing(self):
        changes = [
            (self.check_and_repair, CHECK_AND_REPAIR, "splitTriangle(e->t2, &p, 1)", "splitTriangle(e->t2, &p)"),
            (self.check_and_repair, CHECK_AND_REPAIR, " int i=0;\n", " int i = 0;\n"),
            (self.tin, TIN, " T.freeNodes();\n", ""),
            (self.tin, TIN, " n = T.head();\n", " n = T.tail();\n"),
            (self.tin, TIN, " n = E.head();\n", " n = E.tail();\n"),
            (self.tin, TIN, " n = V.head();\n", " n = V.tail();\n"),
            (self.tin, TIN, TIN, TIN + TIN),
        ]
        for path, text, before, after in changes:
            with self.subTest(before=before, after=after):
                self.write(self.check_and_repair, CHECK_AND_REPAIR)
                self.write(self.tin, TIN)
                self.write(path, text.replace(before, after))
                changed = self.read_all()

                result = self.patch()

                self.assertNotEqual(result.returncode, 0)
                self.assertIn("dem2mesh source changed", result.stderr)
                self.assertIn(path.name, result.stderr)
                self.assertEqual(self.read_all(), changed)


if __name__ == "__main__":
    unittest.main()
