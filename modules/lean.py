"""
Finds a model that the heights of its photos have tilted.

Heights that drift during a flight tilt the model, because the cameras are
fitted to their positions in space. Then all cameras seem to lean to the same
side, though they look straight down. Two things tell this from a survey that
really is tilted. A camera that leans on purpose keeps its image upright, while
one that looks down turns with the aircraft, so in a tilted model some images
are upside down. And without the heights the cameras look straight down again.
"""

import numpy as np
from modules import log
from opensfm import align
from opensfm import geometry
from opensfm import transformations

# A smaller lean counts as looking straight down, in degrees
MIN_LEAN = 10
# Share of the cameras that have to lean to the common side
SAME_SIDE = 0.9
# 1 when all images have their top on the same side, 0 when they face all ways.
# Upright images reach 0.7 even when half of them are turned by 90 degrees
MAX_UPRIGHT = 0.4
# Seen from above, a survey that really is tilted fits the measured positions
# this many times better than the same survey made level
TILTED_FITS = 1.5
# Fewer cameras can face all ways by chance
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


def agreement_of_tops(cameras):
    """
    :param cameras see lean_from_heights
    :return how well the images agree on which of their sides is the upper one,
        from 0 to 1. A camera counts more the further it leans.
    """
    up = cameras[:, 0, 2] - 1j * cameras[:, 1, 2]
    return np.abs(np.sum(up)) / np.sum(np.abs(up))


def lean_from_heights(positions, measured, cameras):
    """
    :param positions positions of the cameras in the model, in metres east, north and up
    :param measured the positions in the photos, in the same frame
    :param cameras for each camera in the model the directions to the right, to
        the bottom and into its image
    :return how far the cameras lean in degrees, when the heights of the photos
        are the probable cause. None when they are not, or when nothing tells.
    """
    if len(positions) < MIN_CAMERAS:
        return None
    positions, cameras = np.asarray(positions), np.asarray(cameras)
    lean = common_lean(cameras[:, 2])
    if lean < MIN_LEAN or agreement_of_tops(cameras) > MAX_UPRIGHT:
        return None

    # Turn the model as a fit to positions of equal height would
    level = np.array(measured, dtype=float)
    level[:, 2] = 0
    rotation = transformations.superimposition_matrix(positions.T, level.T, scale=False)[:3, :3]
    if common_lean(np.dot(cameras[:, 2], rotation.T)) >= MIN_LEAN:
        return None
    if misfit_from_above(np.dot(positions, rotation.T), measured) > TILTED_FITS * misfit_from_above(positions, measured):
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

    def camera(shot):
        orientation = shot.metadata.orientation
        return align.get_horizontal_and_vertical_directions(
            shot.pose.get_rotation_matrix(), orientation.value if orientation.has_value else 1)

    shots = [s for s in reconstruction.shots.values() if s.metadata.gps_position.has_value]
    lean = lean_from_heights([s.pose.get_origin() for s in shots],
                             [s.metadata.gps_position.value for s in shots],
                             [camera(s) for s in shots])
    if lean is not None:
        log.WARNING("The cameras of the model lean about %.0f degrees to the same side. If the photos look straight down, "
                    "their heights are probably wrong and have tilted the model. To leave the heights out, run the job "
                    "again with a geo.txt file that gives only the positions: EPSG:4326 in the first line, then one line "
                    "for each photo with its file name, longitude and latitude." % lean)
