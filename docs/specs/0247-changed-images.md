# Compute a project again when its images changed

Issue: https://github.com/AIDroneMap/aidm/issues/247

## Problem

The dataset stage saves the images in `images.json` and loads that list at
every later start. When the user adds, removes or replaces images, the next
start ends without an error and with the old results.

## Approach

The dataset stage writes an image record, `image_files.json`, in the project
folder. It holds the name and the size of every image and video that the user
put in the images folder. The next start compares it with the folder before
anything is written, in `run.py`, next to the comparison of the options. When
the set changed, the log names the files and the job runs again from the
dataset stage. From there on the run journal of `0207-resume-after-a-stop.md`
applies as it does for a changed option.

- **What counts.** A file with an extension of an image or a video. A damaged
  image is in the record too, so it is not new at every start. Masks do not
  count, and neither do the frames of a video, which `frames.json` lists.
- **Replaced** means the same name with another size in bytes. The time of a
  file does not count, because a copy of a project changes it.
- **When it is written.** After `images.json`, from a listing made before the
  images were read. A stop before that leaves the old record, and the next
  start finds the change again.
- **Masks.** The record also names the masks that the engine made. When an
  image is removed or replaced, its mask from the engine is deleted. A mask of
  the user is never deleted.
- **Videos.** When a video changed, all frames are extracted again. The frames
  of a video that is gone are deleted.
- **An explicit stage.** With `--rerun`, `--rerun-from` and `--rerun-all` the
  engine does what was asked and warns. When results of the old images stay,
  the record stays too, so the next plain start computes everything again.
- **`--end-with`.** The results of the stages after it are deleted, because
  this run does not replace them.
- **No images.** Without a file to compare nothing runs again, because a
  project may be kept without its images.
- **Older versions.** A project without a record starts as before, and its
  images are recorded.
- **Submodels.** They do not compare. The split job does it for them.

The idea comes from pull request 2102 of ODM. The design and the code are
AIDM's own.

## Limits

- A replaced image with the same size in bytes is not noticed.
- A mask that the engine made in a run that was stopped before the record was
  written counts as a mask of the user.

## Tests

`TestChangedImages` in `tests/test_resume.py` starts the real `run.py` with
stand-ins, changes the images and compares the project with a new one that
has the same images. It also kills the engine after each file operation.
`tests/test_image_files.py` covers the comparison itself.
