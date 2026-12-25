# Start a stopped job again without its partial results

Issue: https://github.com/AIDroneMap/aidm/issues/207

## Problem

The stages decide what to do by the files they find. A stage that is stopped
halfway, by a kill, an error or a lost machine, leaves files too. The next
start takes them as finished results and builds on them. The options of the
stopped run are saved nowhere, so a changed option goes unnoticed as well.

## Approach

A run keeps a run journal, `unfinished_run.json`, in the project folder. It
holds the options, the stage that is running, the stages that finished and,
inside `opensfm` and `split`, the steps that finished. It is written before
the first change and deleted when the run ends well. So it is only there when
the last run did not end well.

At the next start the engine reads the journal and deletes the results of the
stopped stage and of every stage after it. From then on a file that exists is
a finished result again, and the checks inside the stages hold as they are.
A finished stage does not run. It only hands the next stages what they expect
from it.

The mechanism is in the base class of the stages (`ODM_Stage` in
`modules/types.py`). Each stage names what it writes, and the base class
deletes it.

- **Steps.** `opensfm` records its features, its matches and its
  reconstruction. `split` records the features and matches of the whole job,
  the creation of the submodels, each reconstruction, the alignment and each
  processed submodel. A finished step is kept, everything else is deleted.
- **Submodels.** Before a submodel runs for the first time, the journal lists
  what the split job put in its `opensfm` folder. That is never deleted. A
  changed option deletes the results of the submodel and keeps this input.
- **Rolling shutter.** The correction rewrites the features in place. The
  steps are forgotten before it starts, so a stop there computes the features
  again.
  Each submodel of a split job on one machine corrects a copy of its own, so a
  stop there starts only that submodel over.
- **Disk space.** `--optimize-disk-space` deletes the inputs of a stage. This
  now happens after the stage is recorded as finished, because the stage
  cannot run again without them.
  When a later start has to run a stage again and the input of that stage is
  deleted, the start begins at `opensfm`. The stages then run as after a
  changed option: each one replaces what it makes, and the results that only
  the earlier options made stay. A finished project keeps no journal.
  There a missing `opensfm/tracks.csv` tells that the option was used, and the
  stages from `opensfm` to `odm_georeferencing` that left results count as
  finished.
- **Copies.** The folder of `--copy-to` lies outside the project. Its copies
  stay until the new results are there, and are replaced then. A copy that
  differs from the result in the project is replaced as well, whatever start
  made the result.
- **Processing time.** The journal holds the time that each finished stage and
  step took. The report adds it to the time of its own start. The work after
  the last finished step of a stopped run is lost, and so is its time.
- **Values in memory.** A finished stage computes again what a later stage
  takes from memory and not from a file, such as the automatic boundary.
- **Lost machine.** Written files are sent to the disk before a stage or a
  step is recorded as finished.
- **Options.** The next start compares its options with those in the journal.
  Without a journal it uses `options.json`, as before.
- **Older versions.** A project without a journal is treated as before.

The idea of recording which stages finished comes from issue 2100 and pull
request 2101 of ODM. The design and the code are AIDM's own.

## Tests

`tests/test_resume.py` starts the real `run.py` on a small project. OpenSfM
and the slow stages are replaced by programs that write files whose content
depends on their inputs and options. The test kills the whole process group
after each file operation in turn, starts again and compares the project
folder with that of a run that was never stopped. It also checks which work
ran twice. The same is done for a split job, for multispectral images, for
the rolling shutter correction and for `--optimize-disk-space`.

The smoke test runs the changed stages on real images without a stop.
