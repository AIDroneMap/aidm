# Pins and retries every archive the SuperBuild downloads. Depends on
# ExternalProject. Included by SuperBuild/CMakeLists.txt.
include(ExternalProject)

set(_AIDM_FETCH_ARCHIVE_TEMPLATE "${CMAKE_CURRENT_LIST_DIR}/FetchArchive.cmake.in")

# Call it after the last ExternalProject_Add of the directory. It stops the
# configure step when a project of the directory downloads by URL without
# URL_HASH SHA256=. It gives every other project that downloads by URL a step
# that fetches the archive before the download step does. ExternalProject
# gives up at once on an HTTP error such as 429, and it skips its own download
# when the archive is there with the pinned hash. The arguments are the
# seconds to wait before each new attempt.
function(aidm_fetch_pinned_archives)
    get_property(targets DIRECTORY PROPERTY BUILDSYSTEM_TARGETS)
    set(unpinned "")
    foreach(name IN LISTS targets)
        get_property(urls TARGET ${name} PROPERTY _EP_URL)
        if(NOT urls)
            continue()
        endif()

        get_property(hash TARGET ${name} PROPERTY _EP_URL_HASH)
        # CMake regular expressions have no counted repetition, so the length
        # is checked on its own: "SHA256=" and 64 digits.
        string(LENGTH "${hash}" length)
        if(NOT hash MATCHES "^SHA256=([0-9a-f]+)$" OR NOT length EQUAL 71)
            string(APPEND unpinned "\n  ${name}: ${urls}")
            continue()
        endif()
        set(sha256 "${CMAKE_MATCH_1}")

        # The file ExternalProject looks for: DOWNLOAD_NAME, or else the last
        # part of the first URL.
        ExternalProject_Get_Property(${name} DOWNLOAD_DIR STAMP_DIR)
        get_property(file_name TARGET ${name} PROPERTY _EP_DOWNLOAD_NAME)
        if(NOT file_name)
            list(GET urls 0 url)
            get_filename_component(file_name "${url}" NAME)
        endif()
        set(file "${DOWNLOAD_DIR}/${file_name}")
        set(delays ${ARGN})
        set(script "${STAMP_DIR}/fetch-${name}.cmake")
        configure_file("${_AIDM_FETCH_ARCHIVE_TEMPLATE}" "${script}" @ONLY)
        ExternalProject_Add_Step(${name} fetch
            COMMAND ${CMAKE_COMMAND} -P ${script}
            COMMENT "Fetching the pinned archive of '${name}'"
            DEPENDS ${script}
            DEPENDEES mkdir
            DEPENDERS download
            INDEPENDENT ON)
    endforeach()

    if(unpinned)
        message(FATAL_ERROR "These SuperBuild projects download by URL without a pinned hash:${unpinned}\n"
                            "Add URL_HASH SHA256=<64 lowercase hex digits> of the archive to each recipe.")
    endif()
endfunction()
