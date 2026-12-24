#!/bin/bash

# Ensure the DEBIAN_FRONTEND environment variable is set for apt-get calls
APT_GET="env DEBIAN_FRONTEND=noninteractive $(command -v apt-get)"

check_version(){  
  UBUNTU_VERSION=$(lsb_release -r)
  case "$UBUNTU_VERSION" in
    *"24.04"*)
      echo "Ubuntu: $UBUNTU_VERSION, good!"
      ;;
    *)
      echo "You are not on a supported Ubuntu version (detected: $UBUNTU_VERSION)"
      echo "AIDM might run on a newer version of Ubuntu, but this script does not support it."
      exit 1
      ;;
  esac
}

if [[ $2 =~ ^[0-9]+$ ]] ; then
    processes=$2
else
    processes=$(nproc)
fi

# Installs Ubuntu packages. The first argument names the step, the others go
# to apt-get install. A failed install refreshes the package index and tries
# again: a mirror answers 404 for the packages of an index older than itself.
# After the last attempt the whole script stops.
installpackages() {
    local step=$1 attempts=20 sudo="" i
    shift
    if command -v sudo &> /dev/null; then
        sudo=sudo
    fi

    for ((i = 1; i <= attempts; i++)); do
        if $sudo apt-get install -y "$@"; then
            return 0
        fi
        echo "Installing the $step failed (attempt $i of $attempts)" >&2
        if [ "$i" -lt "$attempts" ]; then
            sleep 30
            $sudo apt-get update
        fi
    done
    echo "ERROR: cannot install the $step after $attempts attempts. See the apt-get errors above." >&2
    exit 1
}

ensure_prereqs() {
    export DEBIAN_FRONTEND=noninteractive

    if ! command -v sudo &> /dev/null; then
        echo "Installing sudo"
        apt-get update
        installpackages "sudo package" --no-install-recommends sudo
    else
        sudo apt-get update
    fi

    if ! command -v lsb_release &> /dev/null; then
        echo "Installing lsb_release"
        installpackages "lsb-release package" --no-install-recommends lsb-release
    fi

    if ! command -v pkg-config &> /dev/null; then
        echo "Installing pkg-config"
        installpackages "pkg-config package" --no-install-recommends pkg-config
    fi

    echo "Installing tzdata"
    installpackages "tzdata package" tzdata

    # UBUNTU_VERSION=$(lsb_release -r)
    # if [[ "$UBUNTU_VERSION" == *"24.04"* ]]; then
    #     echo "Enabling PPA for Ubuntu GIS"
    #     sudo apt-get install -y --no-install-recommends software-properties-common
    #     sudo add-apt-repository ppa:ubuntugis/ppa
    #     sudo apt-get update
    # fi

    echo "Installing Python PIP"
    installpackages "Python packages" --no-install-recommends \
        python3-pip \
        python3-setuptools
    sudo pip3 install -U pip
}

installruntimedeps() {
    echo "Installing runtime dependencies"
    ensure_prereqs
    check_version

    installpackages "runtime dependencies" --no-install-recommends \
        gdal-bin \
        libgdal34t64 \
        libgeotiff5 \
        libjsoncpp25 \
        libspqr4 \
        libssl3t64 \
        libusb-1.0-0 \
        proj-data \
        procps \
        python3 \
        python3-gdal \
        python3-pkg-resources \
        python3-requests \
        python3-setuptools \
        libavcodec60 \
        libavformat60 \
        libflann1.9 \
        libgtk2.0-0 \
        libjpeg-turbo8 \
        libopenjpip7 \
        liblapack3 \
        libtcmalloc-minimal4t64 \
        libpng16-16 \
        libproj25 \
        libswscale7 \
        libtbb12 \
        libtiff6 \
        libwebpdemux2 \
        libxext6 \
        libamd3 \
        libcamd3 \
        libccolamd3 \
        libcholmod5 \
        libcolamd3 \
        libcxsparse4 \
        libgoogle-glog0v6t64 \
        libsuitesparseconfig7 \
        libboost-program-options1.83.0 \
        libboost-iostreams1.83.0 \
        libboost-serialization1.83.0 \
        libboost-system1.83.0 \
        libgoogle-perftools4t64
}

installbuilddeps(){
    echo "Installing build dependencies"

    installpackages "build dependencies" --no-install-recommends \
        build-essential \
        cmake \
        gdal-bin \
        gfortran \
        git \
        libgdal-dev \
        libgeotiff-dev \
        libjsoncpp-dev \
        libssl-dev \
        libusb-1.0-0-dev \
        ninja-build \
        pkg-config \
        python3-dev \
        python3-gdal \
        python3-pip \
        python3-setuptools \
        python3-wheel \
        rsync \
        swig3.0 \
        libavcodec-dev \
        libavformat-dev \
        libeigen3-dev \
        libflann-dev \
        libgtk2.0-dev \
        libjpeg-dev \
        liblapack-dev \
        libtcmalloc-minimal4t64 \
        libopenjpip7 \
        libpng-dev \
        libproj-dev \
        libswscale-dev \
        libtbb-dev \
        libtiff-dev \
        libxext-dev \
        proj-bin \
        libgoogle-glog-dev \
        libsuitesparse-dev \
        libcgal-dev \
        libboost-program-options-dev \
        libboost-iostreams-dev \
        libboost-serialization-dev \
        libboost-system-dev \
        libgoogle-perftools-dev
}

installreqs() {
    cd /code
    
    ## Set up library paths
    export LD_LIBRARY_PATH=$LD_LIBRARY_PATH:$RUNPATH/SuperBuild/install/lib

	## Before installing
    echo "Updating"
    ensure_prereqs
    check_version
    
    ensure_prereqs
    check_version
    installbuilddeps
    
    set -e

    # edt requires numpy to build
    pip install --ignore-installed numpy==2.3.2 --break-system-packages
    pip install --ignore-installed -r requirements.txt --break-system-packages

    # The GPU image sets GPU_REQUIREMENTS to requirements-gpu.txt, which
    # replaces the CPU wheel of ONNX Runtime with the GPU wheel. Both wheels
    # install the onnxruntime module, so the CPU wheel goes first. --no-deps:
    # the GPU wheel needs the same packages as the CPU wheel, already installed,
    # and the CUDA and cuDNN libraries come from the base image, not from pip.
    if [ ! -z "$GPU_REQUIREMENTS" ]; then
        pip uninstall -y onnxruntime --break-system-packages
        pip install --no-deps -r "$GPU_REQUIREMENTS" --break-system-packages
    fi

    set +e
}

install() {
    installreqs

    if [ ! -z "$CPU_TARGET_INSTALL" ]; then
        echo "Replacing g++ and gcc with our scripts to compile for the AIDM CPU target..."
        if [ ! -e /usr/bin/gcc_real ]; then
            sudo mv -v /usr/bin/gcc /usr/bin/gcc_real
            sudo cp -v ./docker/gcc /usr/bin/gcc
        fi
        if [ ! -e /usr/bin/g++_real ]; then
            sudo mv -v /usr/bin/g++ /usr/bin/g++_real
            sudo cp -v ./docker/g++ /usr/bin/g++
        fi
    fi

    set -eo pipefail
    
    echo "Compiling SuperBuild"
    cd ${RUNPATH}/SuperBuild
    mkdir -p build && cd build
    cmake .. && make -j$(nproc)

    echo "Configuration Finished"
}
 
uninstall() {
    check_version

    echo "Removing SuperBuild and build directories"
    cd ${RUNPATH}/SuperBuild
    rm -rfv build src download install
    cd ../
    rm -rfv build
}

reinstall() {
    check_version

    echo "Reinstalling"
    uninstall
    install
}

clean() {
    rm -rf \
        ${RUNPATH}/SuperBuild/build \
        ${RUNPATH}/SuperBuild/download \
        ${RUNPATH}/SuperBuild/src \
        ${RUNPATH}/SuperBuild/install/include/ \
        ${RUNPATH}/SuperBuild/install/bin/opensfm/.git \
        ${RUNPATH}/SuperBuild/install/bin/opensfm/.github \
        ${RUNPATH}/SuperBuild/install/bin/opensfm/annotation_gui_gcp \
        ${RUNPATH}/SuperBuild/install/bin/opensfm/doc \
        ${RUNPATH}/SuperBuild/install/bin/opensfm/viewer \
        ${RUNPATH}/SuperBuild/install/bin/opensfm/data \
        ${RUNPATH}/SuperBuild/install/bin/opensfm/opensfm/src/lib/third_party/pybind11/.git

    # find in /code and delete static libraries and intermediate object files
    find ${RUNPATH} -type f -name "*.a" -delete -or -type f -name "*.o" -delete
}


usage() {
    echo "Usage:"
    echo "bash configure.sh <install|update|uninstall|installreqs|help> [nproc]"
    echo "Commands:"
    echo "  install"
    echo "  installruntimedeps"
    echo "  installpackages <name of the step> <apt-get install arguments>"
    echo "  reinstall"
    echo "  uninstall"
    echo "  installreqs"
    echo "  clean"
    echo "  help"
}

if [[ $1 =~ ^(install|installruntimedeps|installpackages|reinstall|uninstall|installreqs|clean)$ ]]; then
    RUNPATH="$( cd "$( dirname "${BASH_SOURCE[0]}" )" && pwd )"
    "$@"
else
    echo "Invalid command"
    usage
    exit 1
fi
