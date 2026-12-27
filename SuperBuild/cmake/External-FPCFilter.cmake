set(_proj_name fpcfilter)
set(_SB_BINARY_DIR "${SB_BINARY_DIR}/${_proj_name}")

ExternalProject_Add(${_proj_name}
  PREFIX            ${_SB_BINARY_DIR}
  TMP_DIR           ${_SB_BINARY_DIR}/tmp
  STAMP_DIR         ${_SB_BINARY_DIR}/stamp
  #--Download step--------------
  DOWNLOAD_DIR      ${SB_DOWNLOAD_DIR}
  GIT_REPOSITORY    https://github.com/WebODM/FPCFilter
  GIT_TAG           5c188e12b051b1c4d35bf03a3b99c7186722b0bc
  #--Update/Patch step----------
  UPDATE_COMMAND    ""
  # The pinned source gives another spacing in every run (#331). The patch says why.
  PATCH_COMMAND     "${PYTHON_EXE_PATH}" "${SB_ROOT_DIR}/../docker/patch_fpcfilter.py" "<SOURCE_DIR>"
  #--Configure step-------------
  SOURCE_DIR        ${SB_SOURCE_DIR}/${_proj_name}
  CMAKE_ARGS
	-DCMAKE_BUILD_TYPE=${CMAKE_BUILD_TYPE}
    -DCMAKE_INSTALL_PREFIX:PATH=${SB_INSTALL_DIR}
  #--Build step-----------------
  BINARY_DIR        ${_SB_BINARY_DIR}
  #--Install step---------------
  INSTALL_DIR       ${SB_INSTALL_DIR}
  #--Test step------------------
  # Runs after the install step, on the installed program.
  TEST_COMMAND      "${PYTHON_EXE_PATH}" "${SB_ROOT_DIR}/fpcfilter/check.py"
                    "${SB_INSTALL_DIR}/bin/FPCFilter${CMAKE_EXECUTABLE_SUFFIX}"
  #--Output logging-------------
  LOG_DOWNLOAD      OFF
  LOG_CONFIGURE     OFF
  LOG_BUILD         OFF
)
