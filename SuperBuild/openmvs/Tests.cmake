add_executable(aidm-weighted-patch-test "${CMAKE_CURRENT_LIST_DIR}/WeightedPatchTest.cpp")
find_package(Python3 REQUIRED COMPONENTS Interpreter)
add_custom_target(aidm-weighted-patch-check ALL
    COMMAND ${Python3_EXECUTABLE} "${CMAKE_CURRENT_LIST_DIR}/test_patch.py"
    COMMAND $<TARGET_FILE:aidm-weighted-patch-test>
    DEPENDS aidm-weighted-patch-test
    VERBATIM)

# TRWS and IBFS stay out of the source and of what the link step made of it.
add_custom_target(aidm-removed-parts-check ALL
    COMMAND ${Python3_EXECUTABLE} "${CMAKE_CURRENT_LIST_DIR}/../../docker/remove_openmvs_parts.py"
        --check "${OpenMVS_SOURCE_DIR}" $<TARGET_FILE:Math> $<TARGET_FILE:MVS>
        $<TARGET_FILE:DensifyPointCloud> $<TARGET_FILE:ReconstructMesh> $<TARGET_FILE:RefineMesh>
    VERBATIM)
add_dependencies(aidm-removed-parts-check Math MVS DensifyPointCloud ReconstructMesh RefineMesh)
