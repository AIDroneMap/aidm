# Leave out stray points deep below the ground

Issue: [#279](https://github.com/AIDroneMap/aidm/issues/279).

Status: the owner approved the rule and its known limit on 26 December 2026.

## Problem

A survey can keep small groups of points far below the ground. They pass the
statistical filter, because the points of a group lie close together. They also
pass the horizontal limit of #227, because they stand near the field. They
widen the rasters beyond the field and give the elevation model impossible
heights.

The groups come from the dense step. Repeated on one reconstruction, it makes
them in some runs and not in others.

## Rule

After the dense step, points below this height are left out:

    p1 - max(20 m, 0.25 x flight height)

- `p1` is the 1st percentile of the heights of the sparse points. The lowest
  sparse point is no measure of the ground, because stray points exist in the
  sparse cloud too.
- The flight height is `gsd.opensfm_reconstruction_flight_height`, as for the
  horizontal limit.
- Without a flight height there is no limit.
- The log says how many points were left out and below which height.
- There is no option. `--boundary` and `--auto-boundary` replace the
  horizontal limit only, because an area says nothing about heights.

## Evidence

Counted on finished clouds of engine 0.3.0 with the Python files of
`b3c5b321`, before the limit was built. The source is the
[proposal in the issue](https://github.com/AIDroneMap/aidm/issues/279#issuecomment-8062707718).

| Survey | Effect of the limit |
| --- | --- |
| Vineyard, 8 runs with stray groups | removes every group |
| Vineyard, 15 runs without | cuts no point |
| Quarry wall ([Zenodo 7220755](https://zenodo.org/records/7220755)), mine-shaft site | cuts no point |
| Hillside | cuts 11 points |
| Tower ([Zenodo 17121716](https://zenodo.org/records/17121716)) | cuts 237 points, 27 to 44 m below the sparse ground around them |

## Place of the cut

`point_cloud.filter` cuts the file that `FPCFilter` wrote.

- **After the statistical filter.** The raw dense cloud can hold single deep
  points that the statistical filter removes anyway. Cutting them first would
  move the threshold of that filter, and with it the result of jobs whose
  finished cloud has no stray point. The evidence above also comes from
  finished clouds.
- **In Python.** `FPCFilter` stays as it is, so no build input changes. The
  file has a fixed layout and is read in blocks, so the memory does not grow
  with the cloud.
- **Two passes.** The first pass counts the points below the limit. Only when
  there are some does a second pass write the cloud again without them, into a
  new file that then replaces the first. All other clouds stay byte for byte
  as `FPCFilter` wrote them.
- **Statistics file.** It holds one value, `spacing`, the most frequent
  distance between neighboring points. After a cut it is estimated again from
  the remaining points, in the way `FPCFilter` does it.

## Frames

The sparse points, the dense cloud and the flight height must share one
vertical frame and unit.

- **Georeferenced job.** The `opensfm` stage moves `reconstruction.json` to
  map coordinates before anything reads it for the dense step. Only easting
  and northing get an offset. The dense step starts from the undistorted copy
  of that file.
- **`--fast-orthophoto`.** The cloud is an export of the points of the same
  `reconstruction.json`.
- **Split job.** Each submodel runs this stage on its own reconstruction, with
  its own `p1` and flight height. The merge joins clouds that are already cut.
- **Project that starts again.** `reconstruction.json` stays in map
  coordinates. A stage that was stopped starts over from the dense cloud, so
  no cloud is left half cut.
- **Job without georeferencing.** The scale of the model is unknown, so there
  is no limit, as for the horizontal one.
- **Coordinate system.** The `dataset` stage converts a ground control point
  file in any system to WGS84 UTM, so the frame of a job is in meters. Only a
  `coords.txt` written by hand can name another system. Its cameras and sparse
  points can then have heights in different units
  ([#326](https://github.com/AIDroneMap/aidm/issues/326)). There is no limit
  when the system is not projected, when an axis is not in meters, or when the
  unit cannot be told.

## Failures

The limit is a help, so it never stops a job.

- When the limit cannot be worked out or applied, the log says so, and the
  cloud and the statistics stay as `FPCFilter` wrote them.
- When fewer than three points would remain, the limit is not used. The
  spacing needs three points.

## Rejected

Leaving isolated sparse points out before the dense step. It also cleared the
vineyard, but cut the top of the tower: points above 80 m fell from 2451 to
311.

## Known limits

- A pit, shaft or gorge deeper than the margin below `p1`, with under 1% of
  the sparse points, loses its real bottom. No public survey with such a pit
  was found, so this is untested.
- Stray points that make up 1% or more of the sparse cloud switch the limit
  off in effect.
- Stray points above the ground stay.

## Tests

- `tests/test_filterpoints.py` runs the stage with the real `FPCFilter`. A
  deep group goes and the statistics fit the rest, a cloud above the limit is
  byte for byte the output of `FPCFilter`, and a job without a flight height,
  without georeferencing or with a coordinate system that is not in meters has
  no limit. A limit that fails, or that would leave fewer than three points,
  changes nothing.
- The smoke test runs the stage on real images.
- The golden comparison of the release dry run checks that the cloud and the
  statistics of the golden input do not change.
- The surveys above are compared inside the engine before the merge.
