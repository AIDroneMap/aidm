import subprocess
import sys
import tempfile
import unittest
from pathlib import Path


PATCH = Path(__file__).resolve().parents[1] / "docker" / "remove_openmvs_parts.py"

# Lines of OpenMVS commit 988e582f, the commit External-OpenMVS.cmake pins
# (AGPL-3.0). Every line that the patch looks for is here, with the code around
# it cut short. The patch step of the image build runs on the whole source.
SOURCE = {
    "libs/MVS/SceneDensify.h": """\
	~DepthMapsData();

	bool SelectViews(IIndexArr& images, IIndexArr& imagesMap, IIndexArr& neighborsMap);
	bool SelectViews(DepthData& depthData);
""",
    "libs/MVS/SceneDensify.cpp": """\
#include "PatchMatchCUDA.h"
// MRF: view selection
#include "../Math/TRWS/MRFEnergy.h"

using namespace MVS;

// globally choose the best target view for each image,
// trying in the same time the selected image pairs to cover the whole scene;
bool DepthMapsData::SelectViews(IIndexArr& images, IIndexArr& imagesMap, IIndexArr& neighborsMap)
{
	typedef MRFEnergy<TypeGeneral> MRFEnergyType;
	return !images.IsEmpty();
} // SelectViews
/*----------------------------------------------------------------*/

// compute visibility for the reference image (the first image in "images")
bool DepthMapsData::SelectViews(DepthData& depthData)
{
	return true;
} // SelectViews

		// globally select a target view for each reference image
		if (OPTDENSE::nNumViews == 1 && !data.depthMaps.SelectViews(data.images, imagesMap, data.neighborsMap)) {
			VERBOSE("error: no valid images to be dense reconstructed");
			return false;
		}
		ASSERT(!data.images.IsEmpty());
""",
    "libs/MVS/SceneReconstruct.cpp": """\
#define DELAUNAY_WEAKSURF

// uncomment to use IBFS algorithm for max-flow
// (faster, but not clear license policy)
#define DELAUNAY_MAXFLOW_IBFS


// S T R U C T S ///////////////////////////////////////////////////

#ifdef DELAUNAY_MAXFLOW_IBFS
#include "../Math/IBFS/IBFS.h"
class MaxFlow
{
	typedef IBFS::IBFSGraph graph_type;
};
#else
#include <boost/graph/graph_traits.hpp>
class MaxFlow
{
	const node_type S;
	const node_type T;
};
#endif
/*----------------------------------------------------------------*/
""",
    "libs/MVS/SceneTexture.cpp": """\
#define TEXOPT_INFERENCE_LBP 1
#define TEXOPT_INFERENCE_TRWS 2
#define TEXOPT_INFERENCE TEXOPT_INFERENCE_LBP

#if TEXOPT_INFERENCE == TEXOPT_INFERENCE_LBP
#include "../Math/LBP.h"
#endif
#if TEXOPT_INFERENCE == TEXOPT_INFERENCE_TRWS
#include "../Math/TRWS/MRFEnergy.h"
struct TRWSInference {
	typedef MRFEnergy<TypePotts> MRFEnergyType;
};
#endif


// S T R U C T S ///////////////////////////////////////////////////

				#if TEXOPT_INFERENCE == TEXOPT_INFERENCE_LBP
				inference.Optimize();
				#endif

				#if TEXOPT_INFERENCE == TEXOPT_INFERENCE_TRWS
				#ifdef TEXOPT_USE_OPENMP
				#pragma omp parallel for schedule(dynamic)
				#endif
				CLISTDEFIDX(TRWSInference, FIndex) inferences(nComponents);
				#endif
			}
		}

		// create texture patches
""",
    "libs/Math/CMakeLists.txt": """\
FILE(GLOB LIBRARY_FILES_C "*.cpp")

FILE(GLOB IBFS_LIBRARY_FILES_C "IBFS/*.cpp")
FILE(GLOB IBFS_LIBRARY_FILES_H "IBFS/*.h" "IBFS/*.inl")
SOURCE_GROUP("IBFS" FILES ${IBFS_LIBRARY_FILES_C} ${IBFS_LIBRARY_FILES_H})

FILE(GLOB LMFit_LIBRARY_FILES_C "LMFit/*.cpp")

FILE(GLOB TRWS_LIBRARY_FILES_C "TRWS/*.cpp")
FILE(GLOB TRWS_LIBRARY_FILES_H "TRWS/*.h" "TRWS/*.inl")
SOURCE_GROUP("TRWS" FILES ${TRWS_LIBRARY_FILES_C} ${TRWS_LIBRARY_FILES_H})

cxx_library_with_type(Math "Libs" "" "${cxx_default}"
	${LIBRARY_FILES_C} ${LIBRARY_FILES_H}
	${IBFS_LIBRARY_FILES_C} ${IBFS_LIBRARY_FILES_H}
	${LMFit_LIBRARY_FILES_C} ${LMFit_LIBRARY_FILES_H}
	${TRWS_LIBRARY_FILES_C} ${TRWS_LIBRARY_FILES_H}
)

INSTALL(FILES ${LIBRARY_FILES_H} DESTINATION "${INSTALL_INCLUDE_DIR}/Math")
INSTALL(FILES ${IBFS_LIBRARY_FILES_H} DESTINATION "${INSTALL_INCLUDE_DIR}/Math/IBFS")
INSTALL(FILES ${LMFit_LIBRARY_FILES_H} DESTINATION "${INSTALL_INCLUDE_DIR}/Math/LMFit")
INSTALL(FILES ${TRWS_LIBRARY_FILES_H} DESTINATION "${INSTALL_INCLUDE_DIR}/Math/TRWS")
INSTALL(TARGETS Math
""",
    "COPYRIGHT.md": """\
*   __lmfit__<br />
    Copyright (c) Joachim Wuttke.

*   __TRWS__<br />
    Copyright (c) Vladimir Kolmogorov.

*   __ibfs__<br />
    Copyright (c) Haim Kaplan and Sagi Hed.

*   __loopy-belief-propagation__<br />
    Copyright (c) Michael Waechter.
""",
    "libs/Math/TRWS/MRFEnergy.h": "template <class T> class MRFEnergy;\n",
    "libs/Math/IBFS/IBFS.cpp": '#include "IBFS.h"\n',
    "libs/Math/LBP.h": "class LBPInference;\n",
}

# What must be left of the files above.
PATCHED = {
    "libs/MVS/SceneDensify.h": """\
	~DepthMapsData();

	bool SelectViews(DepthData& depthData);
""",
    "libs/MVS/SceneDensify.cpp": """\
#include "PatchMatchCUDA.h"

using namespace MVS;

// compute visibility for the reference image (the first image in "images")
bool DepthMapsData::SelectViews(DepthData& depthData)
{
	return true;
} // SelectViews

		// AIDM: the choice of one target view per image is not in this build
		if (OPTDENSE::nNumViews == 1) {
			VERBOSE("error: --number-views 1 is not available in this build of OpenMVS, use 0 or a value above 1");
			exit(EXIT_FAILURE);
		}
		ASSERT(!data.images.IsEmpty());
""",
    "libs/MVS/SceneReconstruct.cpp": """\
#define DELAUNAY_WEAKSURF



// S T R U C T S ///////////////////////////////////////////////////

#include <boost/graph/graph_traits.hpp>
class MaxFlow
{
	const node_type S;
	const node_type T;
};
/*----------------------------------------------------------------*/
""",
    "libs/MVS/SceneTexture.cpp": """\
#define TEXOPT_INFERENCE_LBP 1
#define TEXOPT_INFERENCE TEXOPT_INFERENCE_LBP

#if TEXOPT_INFERENCE == TEXOPT_INFERENCE_LBP
#include "../Math/LBP.h"
#endif


// S T R U C T S ///////////////////////////////////////////////////

				#if TEXOPT_INFERENCE == TEXOPT_INFERENCE_LBP
				inference.Optimize();
				#endif

			}
		}

		// create texture patches
""",
    "libs/Math/CMakeLists.txt": """\
FILE(GLOB LIBRARY_FILES_C "*.cpp")

FILE(GLOB LMFit_LIBRARY_FILES_C "LMFit/*.cpp")

cxx_library_with_type(Math "Libs" "" "${cxx_default}"
	${LIBRARY_FILES_C} ${LIBRARY_FILES_H}
	${LMFit_LIBRARY_FILES_C} ${LMFit_LIBRARY_FILES_H}
)

INSTALL(FILES ${LIBRARY_FILES_H} DESTINATION "${INSTALL_INCLUDE_DIR}/Math")
INSTALL(FILES ${LMFit_LIBRARY_FILES_H} DESTINATION "${INSTALL_INCLUDE_DIR}/Math/LMFit")
INSTALL(TARGETS Math
""",
    "COPYRIGHT.md": """\
*   __lmfit__<br />
    Copyright (c) Joachim Wuttke.

*   __loopy-belief-propagation__<br />
    Copyright (c) Michael Waechter.
""",
    "libs/Math/LBP.h": "class LBPInference;\n",
}


class TestOpenMvsRemovedParts(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory(prefix="openmvs parts ")
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name) / "source"
        self.built = Path(directory.name) / "DensifyPointCloud"
        self.built.write_bytes(b"\x7fELF\0LBPInference\0")
        for name, text in SOURCE.items():
            self.write(name, text)

    def write(self, name, text):
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(text.encode())

    def files(self):
        return {path.relative_to(self.root).as_posix(): path.read_bytes().decode()
                for path in self.root.rglob("*") if path.is_file()}

    def run_script(self, *arguments):
        return subprocess.run([sys.executable, str(PATCH), *map(str, arguments)],
                              capture_output=True, text=True)

    def test_takes_both_parts_out_and_leaves_the_rest(self):
        result = self.run_script(self.root)

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.files(), PATCHED)
        self.assertFalse((self.root / "libs/Math/TRWS").exists())
        self.assertFalse((self.root / "libs/Math/IBFS").exists())

    def test_repeated_patch_changes_nothing(self):
        self.assertEqual(self.run_script(self.root).returncode, 0)

        result = self.run_script(self.root)

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.files(), PATCHED)

    def assert_stops_unchanged(self, message):
        before = self.files()

        result = self.run_script(self.root)

        self.assertNotEqual(result.returncode, 0)
        self.assertIn(message, result.stderr)
        self.assertEqual(self.files(), before)

    def test_changed_source_stops_the_build_and_writes_nothing(self):
        changes = [
            ("libs/MVS/SceneDensify.h", "IIndexArr& neighborsMap", "IIndexArr& neighbors"),
            ("libs/MVS/SceneDensify.cpp", "// MRF: view selection\n", ""),
            ("libs/MVS/SceneDensify.cpp", "// compute visibility for", "// find"),
            ("libs/MVS/SceneReconstruct.cpp", "#ifdef DELAUNAY_MAXFLOW_IBFS", "#if 1"),
            ("libs/MVS/SceneTexture.cpp", "_TRWS 2\n", "_TRWS 3\n"),
            ("libs/Math/CMakeLists.txt", "INSTALL(FILES ${TRWS_", "install(FILES ${TRWS_"),
            ("COPYRIGHT.md", "__TRWS__", "__TRW-S__"),
        ]
        for name, before, after in changes:
            with self.subTest(name=name, before=before):
                self.assertIn(before, SOURCE[name])
                self.write(name, SOURCE[name].replace(before, after))
                self.assert_stops_unchanged("OpenMVS %s changed near" % name)
                self.write(name, SOURCE[name] + SOURCE[name])
                self.assert_stops_unchanged("OpenMVS %s changed near" % name)
                self.write(name, SOURCE[name])

    def test_missing_file_stops_the_build(self):
        (self.root / "libs/MVS/SceneTexture.cpp").unlink()
        self.assert_stops_unchanged("OpenMVS libs/MVS/SceneTexture.cpp changed near")

    def test_new_use_stops_the_build_and_names_the_file(self):
        self.write("libs/MVS/Mesh.cpp", '#include "../Math/TRWS/MRFEnergy.h"\n')
        self.assert_stops_unchanged("OpenMVS uses TRWS or IBFS in a new place: libs/MVS/Mesh.cpp;")

    def test_crlf_source_stops_and_names_line_endings(self):
        name = "libs/MVS/SceneDensify.cpp"
        self.write(name, SOURCE[name].replace("\n", "\r\n"))
        self.assert_stops_unchanged("OpenMVS %s has CRLF line endings" % name)

    def test_check_passes_on_the_patched_source_and_programs(self):
        self.assertEqual(self.run_script(self.root).returncode, 0)

        result = self.run_script("--check", self.root, self.built)

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("DensifyPointCloud", result.stdout)

    def test_check_stops_when_a_part_is_back(self):
        self.assertEqual(self.run_script(self.root).returncode, 0)
        self.write("libs/Math/IBFS/IBFS.h", "")
        self.write("libs/MVS/Mesh.cpp", "MRFEnergy<TypePotts> energy;\n")
        # The names that GCC and MSVC give one method of each class.
        for name, symbol in (("IBFSGraph", b"_ZN4IBFS9IBFSGraph14computeMaxFlowEv"),
                             ("MRFEnergy", b"??0?$MRFEnergy@VTypeGeneral@@@@QEAA@XZ")):
            with self.subTest(name=name):
                self.built.write_bytes(b"\0" + symbol + b"\0")

                result = self.run_script("--check", self.root, self.built)

                self.assertNotEqual(result.returncode, 0)
                self.assertIn("the source holds libs/Math/IBFS;", result.stderr)
                self.assertIn("the source holds libs/MVS/Mesh.cpp;", result.stderr)
                self.assertIn("%s holds %s" % (self.built, name), result.stderr)


if __name__ == "__main__":
    unittest.main()
