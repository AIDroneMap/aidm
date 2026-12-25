# Shared by the SuperBuild and the Texturing and opc project hooks.
include_guard(GLOBAL)
include(ExternalProject)

set(AIDM_EIGEN_REPOSITORY https://github.com/AIDroneMap/aidm-eigen-mirror.git)

# mvs-texturing downloads Eigen 3.3.2 from GitLab as an archive. Redirect
# that ExternalProject to the same commit in the mirror, without editing
# third-party sources. Leave its paths and build steps intact.
#
# mvs-texturing also clones mapmap by a short hash and rayint by a branch.
# Clone both by the full hash of the commit that each name stands for. Stop
# when mvs-texturing asks for another repository or another name.
function(ExternalProject_Add name)
    # The keywords of the caller that this function replaces, with their values.
    set(replaced "")
    if(name STREQUAL "ext_eigen")
        cmake_parse_arguments(PARSE_ARGV 1 eigen "" "URL;URL_MD5" "")
        if(NOT eigen_URL STREQUAL "https://gitlab.com/libeigen/eigen/-/archive/3.3.2/eigen-3.3.2.tar.gz"
           OR NOT eigen_URL_MD5 STREQUAL "02edfeec591ae09848223d622700a10b")
            message(FATAL_ERROR "The mvs-texturing Eigen pin changed. Update the mirror and EigenMirror.cmake.")
        endif()
        set(replaced URL URL_MD5)
    elseif(name STREQUAL "ext_mapmap" OR name STREQUAL "ext_rayint")
        if(name STREQUAL "ext_mapmap")
            set(expected_repository https://github.com/dthuerck/mapmap_cpu.git)
            set(expected_tag fa526e0)
            set(commit fa526e0963ca3e431a02aa7b9e87b85ba8a8e304)
        else()
            set(expected_repository https://github.com/pierotofy/rayint.git)
            set(expected_tag cuda)
            set(commit ad9f826a8b134090511709e5813a8ba56dc2e837) # head of branch cuda on 2026-12-24
        endif()
        cmake_parse_arguments(PARSE_ARGV 1 git "" "GIT_REPOSITORY;GIT_TAG" "")
        if(NOT git_GIT_REPOSITORY STREQUAL expected_repository OR NOT git_GIT_TAG STREQUAL expected_tag)
            message(FATAL_ERROR "The mvs-texturing ${name} pin changed: it was ${expected_repository} at ${expected_tag}, "
                                "and is now ${git_GIT_REPOSITORY} at ${git_GIT_TAG}. Update the commit in EigenMirror.cmake.")
        endif()
        set(replaced GIT_TAG)
    endif()

    # Expanding ARGN as a list drops empty arguments, which would turn
    # INSTALL_COMMAND "" back into the default install command. Forward
    # each argument with bracket quoting, including empty and list values.
    set(call "_ExternalProject_Add(")
    set(skip_value FALSE)
    math(EXPR last "${ARGC} - 1")
    foreach(index RANGE 0 ${last})
        set(arg "${ARGV${index}}")
        if(skip_value)
            set(skip_value FALSE)
            continue()
        endif()
        # mvs-texturing sets policies from before if(IN_LIST).
        list(FIND replaced "${arg}" found)
        if(index GREATER 0 AND NOT found EQUAL -1)
            set(skip_value TRUE)
            continue()
        endif()
        set(delimiter "=")
        string(FIND "${arg}" "]${delimiter}]" closing)
        while(NOT closing EQUAL -1)
            string(APPEND delimiter "=")
            string(FIND "${arg}" "]${delimiter}]" closing)
        endwhile()
        string(APPEND call " [${delimiter}[${arg}]${delimiter}]")
    endforeach()

    if(name STREQUAL "ext_eigen")
        string(APPEND call "
            GIT_REPOSITORY ${AIDM_EIGEN_REPOSITORY}
            GIT_TAG 477d1e81928a8514d2cca6a6e1e7e478eecd8634
            UPDATE_COMMAND [=[]=]")
    elseif(name STREQUAL "ext_mapmap" OR name STREQUAL "ext_rayint")
        string(APPEND call " GIT_TAG ${commit}")
    elseif(name STREQUAL "lightgbm")
        # OpenPointClass downloads LightGBM, whose Eigen submodule is named
        # "eigen" and lives at external_libs/eigen.
        string(APPEND call " GIT_CONFIG submodule.eigen.url=${AIDM_EIGEN_REPOSITORY}")
    endif()
    cmake_language(EVAL CODE "${call})")
endfunction()
