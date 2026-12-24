"""Repair the memory errors of the pinned dem2mesh in its source tree.

Usage: patch_dem2mesh.py <dem2mesh source folder>

The repairs are in jmeshlib, the mesh library dem2mesh carries:

- removeDuplicatedTriangles() splits a doubled triangle at its centre. When
  the centre is one of its vertices, splitTriangle() does nothing and the
  doubled triangle stayed in the mesh. An edge swap then made an edge from a
  vertex to itself, and the next walk around that vertex read through a null
  pointer. Such a triangle has no area, so the pair is now removed.
- removeTriangles(), removeEdges() and removeVertices() read the first node
  of an empty list, which is what a DSM with no triangle gives them.
- The destructor released with free() what new had allocated.

Every text replaced must occur exactly once. If one does not, the script
stops the build and writes nothing. It accepts files it has already patched.
"""

import sys
from pathlib import Path


SOURCES = "vendor/jmeshlib/src/MESH_STRUCTURE/"

SPLIT = ("""\
   splitTriangle(e->t2, &p, 1);
   i++;
  }

 if (i)  d_boundaries = d_handles = d_shells = 1;
""", """\
   if (splitTriangle(e->t2, &p, 1) == NULL)
   {
    unlinkTriangle(e->t2);
    unlinkTriangle(e->t1);
    unlinked = true;
   }
   i++;
  }

 if (unlinked) removeUnlinkedElements();
 if (i)  d_boundaries = d_handles = d_shells = 1;
""")

SPLIT_FLAG = ("""\
 Edge *e;
 Node *n;
 Point p;
 int i=0;

 FOREACHEDGE(e, n)
""", """\
 Edge *e;
 Node *n;
 Point p;
 int i=0;
 bool unlinked = false;

 FOREACHEDGE(e, n)
""")

DESTRUCTOR = ("""\
 T.freeNodes();
 V.freeNodes();
 E.freeNodes();
""", """\
 Node *n;
 Triangle *t;
 Vertex *v;
 Edge *e;
 FOREACHTRIANGLE(t, n) delete t;
 FOREACHVERTEX(v, n) delete v;
 FOREACHEDGE(e, n) delete e;
""")


def empty_list(name):
    """The replacement that returns early when the list called name is empty."""
    return (f" n = {name}.head();\n do\n {{\n",
            f" n = {name}.head();\n if (n == NULL) return 0;\n do\n {{\n")


REPAIRS = {
    SOURCES + "checkAndRepair.cpp": [SPLIT_FLAG, SPLIT],
    SOURCES + "tin.cpp": [DESTRUCTOR, empty_list("T"), empty_list("E"), empty_list("V")],
}


def repair(content, replacements, name):
    """Return content with every replacement applied once, or stop the build."""
    for before, after in replacements:
        # The pinned files have CRLF line endings.
        before, after = (text.replace("\n", "\r\n").encode() for text in (before, after))
        if content.count(before) == 1 and after not in content:
            content = content.replace(before, after)
        elif before in content or content.count(after) != 1:
            raise SystemExit(f"dem2mesh source changed; check {name} before building. "
                             f"Not found exactly once:\n{before.decode()}")
    return content


def main(source):
    contents = {path: (source / path).read_bytes() for path in REPAIRS}
    repaired = {path: repair(contents[path], REPAIRS[path], path) for path in REPAIRS}
    for path, content in repaired.items():
        if content != contents[path]:
            (source / path).write_bytes(content)


if __name__ == "__main__":
    main(Path(sys.argv[1]))
