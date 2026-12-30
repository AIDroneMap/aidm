# AIDM

**The distributed photogrammetry engine of [AIDroneMap](https://github.com/AIDroneMap). Every machine, one command.**

AIDM turns aerial and ground images into georeferenced orthophotos, digital elevation models, classified point clouds and textured 3D models. It is forked from [ODX](https://github.com/WebODM/ODX) and keeps ODX's command line, options and output files, so tools that work with ODX work with AIDM.

> **Status: 0.5.1.** Engine 0.5.1 repairs faults of 0.5.0 and needs no new setting. The dense step no longer loses the points when it has to save memory. Ground control points and photos without a height no longer stop a job with an unclear error or put a wrong height into the reconstruction. An accuracy in `geo.txt` counts when the other one is missing. A band of a DJI Mavic 3M can keep its measured shift when the check of that shift fails, and one dense cloud gives one elevation model in every run. The log warns when heights are read as meters although the coordinate system of their file uses another unit, such as feet. Whoever updates from 0.4.0 or earlier and uses `--sm-cluster` sets `AIDM_ALLOWED_CLUSTER_HOSTS` once (see [split jobs](#split-jobs-with-a-cluster-node)). Some results of 0.5.0 and 0.5.1 of the same survey differ, and the [changelog](CHANGELOG.md) says where. The release carries the Linux images and the two native Windows archives (see [platforms](#platforms)). The GPU image runs feature matching, densification and the sky and background filters on the GPU, and the release test asserts each of them. AIDM makes no performance or accuracy claims yet. The [roadmap](#roadmap) shows what comes next.

**Not a command line person?** [AIDM UI](https://github.com/AIDroneMap/aidm-ui/releases/latest) is the app for pilots. On a Mac with Apple silicon it is a signed app: open it, and its setup screens install this engine and run a sample job.

Documentation is at [aidronemap.dev](https://aidronemap.dev): [install and run](https://aidronemap.dev/start/install-and-run/), [hardware](https://aidronemap.dev/start/hardware/), [options](https://aidronemap.dev/engine/options/) and [outputs](https://aidronemap.dev/engine/outputs/). News and the open datasets are on [aidronemap.org](https://aidronemap.org).

## Where it fits

| Part | Repository | Role |
| --- | --- | --- |
| Engine | this repository | Turns images into maps and models |
| Task API | [aidm-api](https://github.com/AIDroneMap/aidm-api) | Runs the engine on one machine and exposes it over HTTP |
| Web interface | [aidm-ui](https://github.com/AIDroneMap/aidm-ui) | The operator's app: installs the engine, runs jobs, shows and exports the results |
| Cloud layer | coming later | Spreads jobs across many machines and cloud providers |

Each part works on its own, and the parts talk to each other only through the task API.

## Why AIDM

Drones capture more images, at higher resolution, than ever before, and processing them takes serious computing power. AIDM is built around two goals:

- **Distributed processing.** One job spread across the CPUs and GPUs you can reach: your own machines, a cluster, or cloud capacity billed by the second that stops when the job ends.
- **Simplicity.** One engine image, one command to run it, one URL to point a client at.

AIDM is the engine only. Scheduling across machines and the connectors to cloud providers live in a separate repository, and so does the open web interface.

## Where AIDM is going

Planned work, in rough order. Each item will only be claimed as done when a public benchmark shows it.

- **Per-stage profiling and benchmarks** on the open datasets, covering time, memory, cost and accuracy. The benchmark process is running: every engine and API version is measured the same way, by image digest, on a fixed container shape, on the pinned aidm-vineyard-small set, and every run is recorded. The numbers are published once the first public statement lands.
- **Resources known before a job starts:** the engine estimates memory and CPU per stage, so a scheduler can size each machine correctly.
- **Split-merge as the default path for large jobs:** submodels on separate machines, a parallel merge, and a report per submodel.
- **Work that moves between machines:** stage inputs and outputs in S3-compatible storage, so a stage can resume on another machine.
- **More of the pipeline on the GPU,** starting with the slowest stages the profiler finds.
- **Machine-readable progress and results:** structured progress events and a result manifest with a clear status for every output.
- **A camera test suite** with real sample files, to catch metadata bugs before users do.

## How releases are tested

Before an image is published, the [release workflow](.github/workflows/release.yml) processes a real drone survey with each image ([`scripts/smoke-test.sh`](scripts/smoke-test.sh)). The survey is [aidm-vineyard-small](https://huggingface.co/datasets/AIDroneMap/aidm-vineyard-small): 73 RGB images from a DJI Mavic 3M, 5280 x 3956 pixels, with RTK corrected positions, licensed [CC BY 4.0](https://creativecommons.org/licenses/by/4.0/) (AIDroneMap, provided by ITALDRONI). Test runs that publish nothing, such as release dry runs and the smoke test of pull requests, process [aidm-vineyard-ci](https://github.com/AIDroneMap/aidm-data/releases/tag/vineyard-ci-v1) instead: 32 images of the same survey, two full flight lines, so they finish sooner. Each run checks the SHA-256 of the download, then checks that the orthophoto, DSM, point cloud and textured model exist, and that the orthophoto has a projected coordinate system and covers the GPS position of every image.

The GPU image is tested twice: on a machine without a GPU, where it must fall back to the CPU, and on a real NVIDIA T4 on [Modal](https://modal.com), where the engine must use the GPU ([`scripts/gpu-smoke-modal.py`](scripts/gpu-smoke-modal.py)). The images are only tagged when both pass. On the GitHub runners the smoke test takes 16 to 36 minutes per image, and a whole release run 75 to 105 minutes when it builds the C++ dependencies from scratch, less when they come from the build cache. The GPU test takes about 14 minutes on the T4, costs about USD 0.21 per run, and needs the `MODAL_TOKEN_ID` and `MODAL_TOKEN_SECRET` secrets and the `MODAL_ENVIRONMENT` variable in the `modal-gpu` environment of the repository.

## Quick start

AIDM runs on Linux, or anywhere Docker runs a Linux container. Pull the image:

```
docker pull ghcr.io/aidronemap/aidm:0.5.1
```

Put your images in a folder named `images`, for example `/home/you/datasets/project/images`, and run:

```
docker run -ti --rm -v /home/you/datasets:/datasets ghcr.io/aidronemap/aidm:0.5.1 --project-path /datasets project
```

Options are passed after the project name, for example `--dsm --orthophoto-resolution 2`. Run `docker run --rm ghcr.io/aidronemap/aidm:0.5.1 --help` for the full list. Options keep the names they had in ODX, and every one is described in [Engine options](https://aidronemap.dev/engine/options/).

### GPU

With an NVIDIA GPU and the [NVIDIA Container Toolkit](https://docs.nvidia.com/datacenter/cloud-native/container-toolkit/latest/install-guide.html) installed:

```
docker run -ti --rm --gpus all -v /home/you/datasets:/datasets ghcr.io/aidronemap/aidm:0.5.1-gpu --project-path /datasets project
```

Without `--gpus`, or on a machine without an NVIDIA GPU, the GPU image processes on the CPU.

### Split jobs with a cluster node

`--sm-cluster` contacts only addresses listed in the `AIDM_ALLOWED_CLUSTER_HOSTS` environment variable. Without that setting, the engine refuses `--sm-cluster` and prints the `host:port` value to set. Entries are comma-separated and accept `host`, `host:port`, or `scheme://host[:port]` (`http` and `https` only). The client uses `https` only on port `443` and `http` on every other port, so `https` URLs on another port and `http` URLs on port `443` are refused. For example:

```
docker run -ti --rm -e AIDM_ALLOWED_CLUSTER_HOSTS=node.example.com:3000 -v /home/you/datasets:/datasets ghcr.io/aidronemap/aidm:0.5.1 --project-path /datasets project --split 500 --sm-cluster http://node.example.com:3000
```

When running directly with `run.sh` or `run.bat`, export or set `AIDM_ALLOWED_CLUSTER_HOSTS` in the environment before starting the engine.

### Build from source

```
git clone https://github.com/AIDroneMap/aidm.git
cd aidm
docker build -t aidm .
docker build -f gpu.Dockerfile -t aidm:gpu .
```

#### Build cache

The first build compiles the C++ dependencies in the SuperBuild step, which is the slow part. After that, `docker build` reuses the SuperBuild layer as long as `configure.sh`, `requirements.txt`, `docker/` and `SuperBuild/` stay the same. A change to Python code, tests or docs recompiles nothing. A change to one of those four inputs rebuilds from the SuperBuild step on.

On CI, the release workflow keeps the layers in the `ghcr.io/aidronemap/aidm-buildcache` package, one tag per variant: `cpu-amd64`, `cpu-arm64` and `gpu-amd64`. The package holds cache layers only, never a published image. Only two kinds of run write it, each after its smoke test has passed: the nightly build of `master`, at 00:00 UTC with no cache, and a run that publishes a release. Dry runs read it and never write it, so a branch that changes `SuperBuild/` compiles the dependencies for its own runs without changing the cache for anyone else. The nightly also merges the pull requests that change build inputs once they are approved and their checks and dry run have passed, so the cache it writes matches `master` the next day. To clear the cache, delete the package versions in the organization's package settings on GitHub, or delete the whole package. The next nightly rebuilds everything and fills the cache again.

### Results

When processing finishes, the project folder contains:

```
odm_orthophoto/odm_orthophoto.tif          georeferenced orthophoto (GeoTIFF)
odm_dem/                                   elevation models, when --dsm or --dtm is set
odm_georeferencing/odm_georeferenced_model.laz   point cloud
odm_texturing/odm_textured_model_geo.obj   textured 3D model
```

Open GeoTIFFs in [QGIS](https://qgis.org), point clouds in [CloudCompare](https://www.cloudcompare.org) and meshes in [MeshLab](https://www.meshlab.net). [Outputs](https://aidronemap.dev/engine/outputs/) lists every file the engine writes.

## Platforms

AIDM targets Linux. The CPU image runs on x86-64 and arm64, and the NVIDIA CUDA image on x86-64. From 0.3.0, each release carries two native Windows archives, `aidm-<version>-windows-x64.tar.gz` for the CPU and `aidm-<version>-windows-x64-cuda.tar.gz` for NVIDIA GPUs, each with a `.sha256` file. Both need Windows 11 on an x86-64 CPU with AVX2 and FMA. The CUDA archive also needs an NVIDIA driver at version 576.57 or later. There is no native macOS build, and on macOS AIDM runs in a Linux container. On a Mac with Apple silicon and macOS 26 or newer, [AIDM UI](https://github.com/AIDroneMap/aidm-ui/releases/latest) checks the Mac, installs the engine and offers a sample job, with no commands to type.

## Hardware we build for

AIDM is built for large datasets on modern machines. A normal job is 500 images and 3 GB of data, and the engine does not keep compatibility with CPUs that cannot run such a job. Both images compile every C++ tool, dependencies included, for this minimum CPU:

| Architecture | Minimum | For example |
| --- | --- | --- |
| x86-64 | x86-64-v3, with AVX2, FMA and BMI2 | Intel Haswell (2013) and later, AMD Zen (2017) and later |
| arm64 | ARMv8.2-A | AWS Graviton 2, Ampere Altra, Apple M1, Raspberry Pi 5 |

Older CPUs are not supported. That includes Intel CPUs before Haswell, the Raspberry Pi 4 and AWS Graviton 1, and also some newer Intel Pentium, Celeron and Atom models that ship without AVX2. On such a CPU the engine stops at start with one line:

```
AIDM needs a CPU with AVX2 and FMA (2013 or later). This CPU does not have them.
```

This is a decision, not a bug, and [ADR 0001](docs/adr/0001-build-for-modern-cpus.md) records why. On an x86-64 Linux machine that qualifies, `grep -o -w -e avx2 -e fma /proc/cpuinfo | sort -u` prints both words.

## Roadmap

Target dates, subject to change.

| Phase | Target | Focus |
| --- | --- | --- |
| Foundation | Oct to Nov 2026 | Linux images for x86-64 and arm64, open test datasets, GPU paths proven by the release test, the first AIDM UI with a signed Mac app (done) |
| Measure | Dec 2026 to Jan 2027 | Per-stage profiling, first public benchmark numbers |
| Speed | Feb to Mar 2027 | First speedups on the slowest stages, mixed CPU and GPU jobs |
| 1.0 | Apr to Jun 2027 | AI masking and dataset checks, documentation, first stable release |

## Contributing

Contributions are welcome. Read the [contributing guide](https://github.com/AIDroneMap/.github/blob/main/CONTRIBUTING.md) first. Every commit needs a DCO sign-off (`git commit -s`). Questions and ideas go to [Discussions](https://github.com/AIDroneMap/aidm/discussions).

## Licence

AIDM is licensed under the [GNU Affero General Public License v3.0](LICENSE), the same licence as ODX. If you run a modified version of AIDM as a network service, you must offer its source code to the users of that service.

Copyright notices from ODX, OpenDroneMap and their contributors are kept as they are.

## Credits

AIDM exists thanks to the work of the [ODX](https://github.com/WebODM/ODX) and [WebODM](https://github.com/WebODM) maintainers and contributors, and of [OpenDroneMap](https://github.com/OpenDroneMap), where the engine began. It also builds on [OpenSfM](https://github.com/mapillary/OpenSfM), [OpenMVS](https://github.com/cdcseacave/openMVS), [PDAL](https://github.com/PDAL/PDAL), [Entwine](https://entwine.io), [MVS Texturing](https://github.com/nmoehrle/mvs-texturing), [GDAL](https://gdal.org) and [PoissonRecon](https://github.com/mkazhdan/PoissonRecon).

AIDM is an independent project. It is not affiliated with or endorsed by WebODM or OpenDroneMap.

AIDroneMap is maintained by [Dimitri Albino](https://github.com/DimitriAlbino) and sponsored by [ITALDRONI](https://italdroni.it).
