# AIDM

AIDM is the photogrammetry engine of AIDroneMap. This glossary fixes the words the documentation, the specs and the pull requests use for how the engine is built, tested and released.

## Language

### Tests and runs

**Unit test**:
The tests under `tests/` on small synthetic inputs, run by `./test.sh` and by CI on every push.

**Smoke test**:
One pipeline run on real images that checks the outputs exist and are georeferenced.
_Avoid_: integration test, end-to-end test

**Dry run**:
A run of the release workflow started by hand on a branch with `publish=false`. It builds the three images, runs the smoke test and the GPU test on the CI dataset, and publishes nothing. It is how the `full` test depth runs.
_Avoid_: release test, test run

**Nightly**:
The scheduled run of the release workflow on master at 00:00 UTC, with no build cache, on the full dataset.
_Avoid_: nightly build

**Tag run**:
The run of the release workflow started by a version tag. It builds, tests and publishes the images of a release on the full dataset.
_Avoid_: release run, publish run

**CI dataset**:
The 32-image set used by smoke tests of pull requests, dry runs and local runs. It only proves the code runs.
_Avoid_: small dataset, subset

**Full dataset**:
The 73-image set used by the nightly, the tag run, the golden input and every benchmark.
_Avoid_: default dataset

**Baseline**:
A named engine version and API version pair measured by the benchmark process, which every later measurement compares against.
_Avoid_: reference run

**Build input**:
A file whose change needs the images rebuilt from source: the Dockerfiles, `SuperBuild/`, `requirements.txt`, `configure.sh`, `docker/` and the release workflow.

**CI code**:
Everything under `.github/` and `scripts/`. A dry run executes the branch's copy of it with the repository's credentials.

**Test depth**:
The declaration in a pull request of which test runs the changed code: `unit`, `smoke`, `full` or `workflow`.

**Coverage gap**:
The line in a pull request that names a changed code path no test runs on real images.

### Running a job

**Run journal**:
The file `unfinished_run.json` in the project folder, which records the options, the finished stages and the finished steps of a run that has not ended well. The next start reads it, and a run that ends well deletes it.
_Avoid_: checkpoint, lock file, state file

**Image record**:
The file `image_files.json` in the project folder, which holds the names and sizes of the images and videos that the results were made from. The next start compares it with the images folder.
_Avoid_: image list, manifest

### GPU and outputs

**GPU path**:
A stage, or a step of a stage, that runs on the GPU when the GPU image finds one, and on the CPU otherwise.
_Avoid_: GPU feature, GPU acceleration

**Proof of GPU use**:
The log line a GPU path writes only when it ran on the GPU, which the GPU test asserts.
_Avoid_: GPU check

**Golden input**:
A stored project folder of a run of the full dataset through densification, published with the engine commit that produced it, from which the golden comparison starts.
_Avoid_: stored reconstruction, fixture

**Golden output**:
An output file of the stages after densification whose hash is kept in the repository.
_Avoid_: reference output, expected output

**Golden comparison**:
The step that runs the engine from the golden input and compares every golden output with its stored hash.
_Avoid_: golden test, regression test

### Native packages

**Native package**:
One archive that the interface downloads, checks against the signed manifest, unpacks and starts as a process, with the task API at its root and the engine under `engine/`.
_Avoid_: installer, bundle, portable build

**Variant**:
One published form of an engine release for one platform and one kind of processor, named by its id in the manifest, such as `windows-x64` or `windows-x64-cuda`.
_Avoid_: flavour, edition, build type

**Deps export**:
The zip of prebuilt libraries that a release of the Windows dependencies repository publishes and the engine's Windows build pins by hash.
_Avoid_: vcpkg cache, prebuilt libs

**Engine archive**:
The engine's own part of a native package, published by the engine's tag run, which the task API's tag run wraps into the native package.
_Avoid_: engine package, engine zip

**Driver floor**:
The oldest NVIDIA driver version a CUDA variant runs on, named in the manifest, below which the interface installs the CPU variant.
_Avoid_: minimum driver, driver requirement
