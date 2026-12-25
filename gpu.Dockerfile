# Layer order. The builder stage first copies only the files the SuperBuild
# step reads, which are configure.sh, requirements.txt, requirements-gpu.txt,
# docker/ and SuperBuild/. It compiles the C++ dependencies, then copies the
# rest of the repository. A change to Python code, tests or docs leaves the
# SuperBuild layer cached. A change to one of those five inputs rebuilds from
# the SuperBuild step on.
# WORKDIR comes after the SuperBuild step on purpose. The release workflow
# sets SOURCE_DATE_EPOCH to the commit time, and BuildKit includes it in
# the cache key of WORKDIR, so a WORKDIR before the build would rebuild
# the dependencies on every commit.
# The final stage copies /code and the Python packages, never the CUDA
# development toolkit of the builder. Keep Dockerfile in the same order.

# Base images are pinned by the digest of their multi-arch index; the tag
# is kept for readers. Moving a base is its own pull request (AGENTS.md).
FROM nvidia/cuda:12.9.1-devel-ubuntu24.04@sha256:020bc241a628776338f4d4053fed4c38f6f7f3d7eb5919fecb8de313bb8ba47c AS builder

# Env variables
ENV DEBIAN_FRONTEND=noninteractive \
    PYTHONPATH="/code/SuperBuild/install/lib/python3.12/dist-packages:/code/SuperBuild/install/bin/opensfm" \
    LD_LIBRARY_PATH="/code/SuperBuild/install/lib"

# Copy only the inputs of the SuperBuild step, so that other changes do not
# invalidate it. These steps create /code. WORKDIR comes later, see the top.
COPY configure.sh requirements.txt requirements-gpu.txt /code/
COPY docker/ /code/docker/
COPY SuperBuild/ /code/SuperBuild/

# Run the build and clean the SuperBuild in one layer, so that the cached
# layer holds only the installed files, not the sources and build trees.
# Compile for the AIDM CPU target (x86-64-v3 or armv8.2-a), not for the
# CPU of the build machine. See docker/README.
# GPU_REQUIREMENTS installs the GPU wheel of ONNX Runtime in place of the
# CPU wheel that requirements.txt pins.
RUN cd /code \
  && CPU_TARGET_INSTALL=YES GPU_REQUIREMENTS=requirements-gpu.txt bash configure.sh install \
  && bash configure.sh clean

# Copy everything else
WORKDIR /code
COPY . ./

### END Builder

### Use a second image for the final asset to reduce the number and
# size of the layers. The cudnn-runtime tag adds cuDNN 9, which the CUDA
# provider of ONNX Runtime loads.
FROM nvidia/cuda:12.9.1-cudnn-runtime-ubuntu24.04@sha256:d02c4310b6d57ca0b16cd80298bdb33a74187baafe2eccd8a6a16180ddc90802

# Image metadata. Keep the version equal to the VERSION file.
LABEL org.opencontainers.image.source="https://github.com/AIDroneMap/aidm" \
      org.opencontainers.image.version="0.3.0" \
      org.opencontainers.image.licenses="AGPL-3.0" \
      org.opencontainers.image.title="AIDM GPU" \
      org.opencontainers.image.description="Photogrammetry engine that turns drone images into orthophotos, elevation models, point clouds and textured 3D models, with NVIDIA CUDA support. Based on ODX."

# Env variables
ENV DEBIAN_FRONTEND=noninteractive \
    PYTHONPATH="${PYTHONPATH:+$PYTHONPATH:}/code/SuperBuild/install/lib/python3.12:/code/SuperBuild/install/bin/opensfm" \
    LD_LIBRARY_PATH="${LD_LIBRARY_PATH:+$LD_LIBRARY_PATH:}/code/SuperBuild/install/lib" \
    PDAL_DRIVER_PATH="/code/SuperBuild/install/bin"

WORKDIR /code

# Copy everything we built from the builder
COPY --from=builder /code /code

# Copy the Python packages and their commands, installed via pip, from the
# builder. Do not copy all of /usr/local: in the builder it also holds the
# CUDA development toolkit, which only a compiler uses. The CUDA runtime
# libraries come with the base of this stage.
COPY --from=builder /usr/local/lib/python3.12 /usr/local/lib/python3.12
COPY --from=builder /usr/local/bin /usr/local/bin

# A refresh that fails here is tried again by installpackages.
RUN apt-get update -y; \
    bash configure.sh installpackages "GPU image packages" libtbbmalloc2

# OpenMVS is linked against libcuda.so.1, the NVIDIA driver library. The
# NVIDIA Container Toolkit mounts it into the container when docker runs with
# --gpus. Without it the OpenMVS binaries cannot start, even in CPU mode.
# Install the CUDA stub library as a fallback, in a directory that ldconfig
# lists after the system directories: the real driver wins when it is
# mounted, and the image still processes on the CPU when it is not.
# The stub is the one file of the development toolkit that this image keeps.
COPY --from=builder /usr/local/cuda/lib64/stubs/libcuda.so /usr/local/lib/aidm-cuda-stub/libcuda.so.1
RUN echo /usr/local/lib/aidm-cuda-stub > /etc/ld.so.conf.d/zz-aidm-cuda-stub.conf \
  && ldconfig

# Install shared libraries that we depend on via APT, but *not*
# the -dev packages to save space!
# Also check the float textures of the texrecon just built, run a smoke test
# on AIDM and OpenSfM, and check the dual cameras of the OpenSfM just built.
# Then check, without a GPU:
# - only the GPU wheel of ONNX Runtime is installed, and it offers the CUDA
#   provider;
# - every program of the SuperBuild and every Python library finds its shared
#   libraries, cuDNN included. ldd reads neither the libraries of a wheel
#   (*.libs), which resolve through the module that loads them, nor the
#   TensorRT provider, which the engine never loads;
# - the CUDA development toolkit is not in the image: no compiler, no header
#   and no static library. The wheel of numpy ships two static libraries of
#   its own.
RUN bash configure.sh installruntimedeps \
  && apt-get clean \
  && rm -rf /var/lib/apt/lists/* /tmp/* /var/tmp/* \
  && AIDM_TEST_TEXRECON=1 python3 -m unittest tests/test_texrecon_float_range.py \
  && bash run.sh --help \
  && bash -c "eval $(python3 /code/modules/context.py) && python3 -c 'from opensfm import io, pymap' && AIDM_REQUIRE_OPENSFM_DUAL=1 python3 -m unittest tests/test_opensfm_dual.py" \
  && python3 -c "import importlib.metadata as m, onnxruntime as o; names = {(d.metadata['Name'] or '').lower().replace('_', '-') for d in m.distributions()}; assert 'onnxruntime' not in names, 'CPU wheel installed'; assert 'onnxruntime-gpu' in names, 'GPU wheel missing'; assert 'CUDAExecutionProvider' in o.get_available_providers()" \
  && test -f /usr/local/lib/python3.12/dist-packages/onnxruntime/capi/libonnxruntime_providers_cuda.so \
  && test -f /code/SuperBuild/install/bin/OpenMVS/DensifyPointCloud \
  && ! find /code/SuperBuild/install /usr/local/lib/python3.12 -type f \( -name "*.so*" -o -perm -u+x \) \
       ! -path "*.libs/*" ! -name libonnxruntime_providers_tensorrt.so -exec ldd {} + 2>/dev/null \
     | awk '/:$/ {file = $1} /not found/ {print file, $0}' | grep . \
  && ! find / -xdev \( -name "*.a" -o -name nvcc -o -name cuda.h \) ! -path "*/dist-packages/*" | grep .

# Entry point
ENTRYPOINT ["python3", "/code/run.py"]
