"""Take TRWS and IBFS out of the OpenMVS source that AIDM builds.

Both parts have narrower terms than the AGPL-3.0 of AIDM. TRWS may be used "for
any non-commercial purpose" (libs/Math/TRWS/LICENSE.TXT), and IBFS "can be used
for research purposes only" (libs/Math/IBFS/license.txt).

remove_openmvs_parts.py SOURCE_DIR
    The patch step. Deletes both folders and the code that uses them:
    - DensifyPointCloud chose one target view per image with TRWS, only for
      --number-views 1. That option value now stops the program.
    - ReconstructMesh cut its graph with IBFS. OpenMVS has a second version of
      that step on the Boost Graph Library, which now runs.
    - The texturing code had an unused TRWS version.
    Stops before it writes anything when the source is not the one it knows.

remove_openmvs_parts.py --check SOURCE_DIR FILE...
    The build step after the link. Stops when the source, or one of the built
    libraries and programs FILE, holds one of the parts.
"""
import shutil
import sys
from pathlib import Path


FOLDERS = ("libs/Math/TRWS", "libs/Math/IBFS")
# Names of the parts in the source, and of their classes in compiled code.
SOURCE_NAMES = (b"TRWS", b"IBFS", b"ibfs", b"MRFEnergy")
BUILT_NAMES = (b"IBFSGraph", b"MRFEnergy")

# file: [(first text to cut, text after the cut, replacement)]
CUTS = {
    "libs/MVS/SceneDensify.h": [
        ("\tbool SelectViews(IIndexArr& images, IIndexArr& imagesMap, IIndexArr& neighborsMap);\n",
         "\tbool SelectViews(DepthData& depthData);\n", ""),
    ],
    "libs/MVS/SceneDensify.cpp": [
        ("// MRF: view selection\n", "\nusing namespace MVS;\n", ""),
        ("// globally choose the best target view for each image,\n",
         "// compute visibility for the reference image", ""),
        ("\t\t// globally select a target view for each reference image\n",
         "\t\tASSERT(!data.images.IsEmpty());\n", """\
		// AIDM: the choice of one target view per image is not in this build
		if (OPTDENSE::nNumViews == 1) {
			VERBOSE("error: --number-views 1 is not available in this build of OpenMVS, use 0 or a value above 1");
			exit(EXIT_FAILURE);
		}
"""),
    ],
    "libs/MVS/SceneReconstruct.cpp": [
        ("// uncomment to use IBFS algorithm for max-flow\n", "\n\n// S T R U C T S", ""),
        ("#ifdef DELAUNAY_MAXFLOW_IBFS\n", "#include <boost/graph/graph_traits.hpp>\n", ""),
        ("\tconst node_type T;\n};\n#endif\n", "/*---", "\tconst node_type T;\n};\n"),
    ],
    "libs/MVS/SceneTexture.cpp": [
        ("#define TEXOPT_INFERENCE_TRWS 2\n", "#define TEXOPT_INFERENCE ", ""),
        ('#if TEXOPT_INFERENCE == TEXOPT_INFERENCE_TRWS\n#include "../Math/TRWS/MRFEnergy.h"\n',
         "\n\n// S T R U C T S", ""),
        ("\t\t\t\t#if TEXOPT_INFERENCE == TEXOPT_INFERENCE_TRWS\n",
         "\t\t\t}\n\t\t}\n\n\t\t// create texture patches\n", ""),
    ],
    "libs/Math/CMakeLists.txt": [
        ('FILE(GLOB IBFS_LIBRARY_FILES_C "IBFS/*.cpp")\n', "FILE(GLOB LMFit_LIBRARY_FILES_C", ""),
        ('FILE(GLOB TRWS_LIBRARY_FILES_C "TRWS/*.cpp")\n', "cxx_library_with_type(Math", ""),
        ("\t${IBFS_LIBRARY_FILES_C} ${IBFS_LIBRARY_FILES_H}\n", "\t${LMFit_LIBRARY_FILES_C}", ""),
        ("\t${TRWS_LIBRARY_FILES_C} ${TRWS_LIBRARY_FILES_H}\n", ")\n", ""),
        ("INSTALL(FILES ${IBFS_LIBRARY_FILES_H}", "INSTALL(FILES ${LMFit_LIBRARY_FILES_H}", ""),
        ("INSTALL(FILES ${TRWS_LIBRARY_FILES_H}", "INSTALL(TARGETS Math\n", ""),
    ],
    # The Windows package ships this list of the works that OpenMVS includes.
    "COPYRIGHT.md": [
        ("*   __TRWS__<br />\n", "*   __loopy-belief-propagation__<br />\n", ""),
    ],
}


def cut(text, first, after, replacement):
    """Replace the text from first up to after, or return None when first is
    not there exactly once or after does not follow it."""
    if text.count(first) != 1:
        return None
    start = text.index(first)
    end = text.find(after, start + len(first))
    return None if end == -1 else text[:start] + replacement + text[end:]


def leftovers(source):
    """What is still in the source: folders of the parts, files that name them."""
    found = [folder for folder in FOLDERS if (source / folder).exists()]
    for path in sorted(source.rglob("*")):
        name = path.relative_to(source)
        if name.parts[0] == ".git" or not path.is_file() or name.as_posix().startswith(FOLDERS):
            continue
        content = path.read_bytes()
        if any(word in content for word in SOURCE_NAMES):
            found.append(name.as_posix())
    return found


def remove(source):
    if not leftovers(source):
        return
    patched = {}
    for name, cuts in CUTS.items():
        path = source / name
        text = path.read_bytes().decode("utf-8") if path.is_file() else ""
        if "\r\n" in text:
            raise SystemExit("OpenMVS %s has CRLF line endings; clone OpenMVS with core.autocrlf=false" % name)
        for first, after, replacement in cuts:
            text = cut(text, first, after, replacement)
            if text is None:
                raise SystemExit("OpenMVS %s changed near %r; check docker/remove_openmvs_parts.py "
                                 "before building" % (name, first.splitlines()[0].strip()))
        patched[name] = text.encode("utf-8")
    others = [name for name in leftovers(source) if name not in FOLDERS and name not in patched]
    others += [name for name, content in patched.items() if any(word in content for word in SOURCE_NAMES)]
    if others:
        raise SystemExit("OpenMVS uses TRWS or IBFS in a new place: %s; check "
                         "docker/remove_openmvs_parts.py before building" % ", ".join(others))
    for name, content in patched.items():
        (source / name).write_bytes(content)
    for folder in FOLDERS:
        if (source / folder).exists():
            shutil.rmtree(source / folder)
    print("Removed TRWS and IBFS from the OpenMVS source")


def check(source, built):
    problems = ["the source holds %s" % name for name in leftovers(source)]
    for path in built:
        content = path.read_bytes()
        problems += ["%s holds %s" % (path, word.decode()) for word in BUILT_NAMES if word in content]
    if problems:
        raise SystemExit("TRWS or IBFS is back in the OpenMVS build: %s" % "; ".join(problems))
    print("No TRWS and no IBFS in the OpenMVS source, nor in %s" % ", ".join(path.name for path in built))


if __name__ == "__main__":
    if sys.argv[1] == "--check":
        check(Path(sys.argv[2]), [Path(name) for name in sys.argv[3:]])
    else:
        remove(Path(sys.argv[1]))
