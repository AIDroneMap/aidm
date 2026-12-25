"""
Finds a model that the heights of its photos have tilted.

Heights that drift during a flight tilt the model, because the cameras are
fitted to their positions in space. Seen from above, a survey that really is
tilted fits the measured positions as it stands. A survey tilted by false
heights fits them better when it is level again. This tells the two apart.
"""

import numpy as np
from modules import log
from opensfm import geometry
from opensfm import transformations

# A smaller lean counts as looking straight down, in degrees
MIN_LEAN = 10
# Share of the cameras that have to lean to the common side
SAME_SIDE = 0.9
# The level survey has to fit the positions this many times better
BETTER_FIT = 2
# In metres. A smaller misfit from above says nothing about the heights
MIN_MISFIT = 0.1
# With fewer cameras a better fit can be chance
MIN_CAMERAS = 10


def common_lean(directions):
    """
    :param directions viewing directions, unit vectors of east, north and up
    :return the angle in degrees between straight down and the mean direction.
        0 when the cameras do not lean to the same side.
    """
    east, north, up = np.mean(directions, axis=0)
    to_side = np.dot(np.asarray(directions)[:, :2], [east, north]) > 0
    if np.mean(to_side) < SAME_SIDE:
        return 0.0
    return np.degrees(np.arctan2(np.hypot(east, north), -up))


def misfit_from_above(positions, measured):
    """
    :return root mean square distance in metres between the measured positions
        and the cameras, moved, turned and scaled on the map to fit them
    """
    cameras, target = (np.dot(np.asarray(p)[:, :2], [1, 1j]) for p in (positions, measured))
    design = np.column_stack([cameras, np.ones(len(cameras))])
    fit = np.linalg.lstsq(design, target, rcond=None)[0]
    return np.sqrt(np.mean(np.abs(np.dot(design, fit) - target) ** 2))


def lean_from_heights(positions, measured, directions):
    """
    :param positions positions of the cameras in the model, in metres east, north and up
    :param measured the positions in the photos, in the same frame
    :param directions viewing directions of the cameras in the model
    :return how far the cameras lean in degrees, when the heights of the photos
        are the probable cause. None when they are not, or when nothing tells.
    """
    if len(positions) < MIN_CAMERAS:
        return None
    lean = common_lean(directions)
    if lean < MIN_LEAN:
        return None

    # Turn the model as a fit to positions of equal height would
    level = np.array(measured, dtype=float)
    level[:, 2] = 0
    rotation = transformations.superimposition_matrix(np.transpose(positions), level.T, scale=False)[:3, :3]
    if common_lean(np.dot(directions, rotation.T)) >= MIN_LEAN:
        return None
    misfit = misfit_from_above(positions, measured)
    if misfit < MIN_MISFIT or misfit < BETTER_FIT * misfit_from_above(np.dot(positions, rotation.T), measured):
        return None
    return lean


def warn_about_false_heights(reconstruction, photos):
    """
    Warn in the log when the heights of the photos have probably tilted the
    model. Changes nothing.
    :param reconstruction OpenSfM reconstruction in the local frame, fitted to the photos
    :param photos all photos of the job
    """
    # Photos that carry camera angles tell themselves whether they look straight down
    from_angles = [geometry.rotation_from_opk(*np.radians([p.omega, p.phi, p.kappa]))[2]
                   for p in photos if p.filename in reconstruction.shots and p.has_opk()]
    if from_angles and common_lean(from_angles) >= MIN_LEAN:
        return

    shots = [s for s in reconstruction.shots.values() if s.metadata.gps_position.has_value]
    lean = lean_from_heights([s.pose.get_origin() for s in shots],
                             [s.metadata.gps_position.value for s in shots],
                             [s.pose.get_rotation_matrix()[2] for s in shots])
    if lean is not None:
        log.WARNING("The cameras of the model lean about %.0f degrees to the same side. If the photos look straight down, "
                    "their heights are probably wrong and have tilted the model. To leave the heights out, run the job "
                    "again with a geo.txt file that gives only the positions: EPSG:4326 in the first line, then one line "
                    "for each photo with its file name, longitude and latitude." % lean)
