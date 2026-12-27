import os
import math
from modules import log
from modules import location
from modules.photo import default_gps_dop
from pyproj import CRS

def parse_accuracies(columns):
    """
    Read the horizontal and the vertical accuracy from the columns after the angles.

    The line can end with a text, so a column that is no number ends the accuracies.
    :return the two accuracies, None for one that is missing or not finite, how
        many columns they take, and what is not used as the file gives it: one
        of GeoFile.HORIZONTAL, VERTICAL and ACCURACIES, or None
    """
    given = []
    for column in columns[:2]:
        try:
            given.append(float(column))
        except ValueError:
            break

    horizontal, vertical = given + [math.nan] * (2 - len(given))
    counts = [0 < a < math.inf for a in (horizontal, vertical)]
    if all(counts) or (math.isnan(horizontal) and math.isnan(vertical)):
        not_used = None
    elif counts[0] and not math.isfinite(vertical):
        not_used = GeoFile.VERTICAL
    elif counts[1] and not math.isfinite(horizontal):
        not_used = GeoFile.HORIZONTAL
    else:
        not_used = GeoFile.ACCURACIES
    accuracies = [a if math.isfinite(a) else None for a in (horizontal, vertical)]
    return accuracies, len(given), not_used


class GeoFile:
    # Values of a line that are not used as the file gives them
    ANGLES, HORIZONTAL, VERTICAL, ACCURACIES = "angles", "horizontal", "vertical", "accuracies"

    def __init__(self, geo_path):
        self.geo_path = geo_path
        self.entries = {}
        self.positions = {} # As the file gives them, by file name
        self.not_used = {} # Kinds of values that are not used, by file name
        self.srs = None

        with open(self.geo_path, 'r') as f:
            contents = f.read().strip()
        
        # Strip eventual BOM characters
        contents = contents.replace('\ufeff', '')

        lines = list(map(str.strip, contents.split('\n')))
        if lines:
            self.raw_srs = lines[0]  # SRS
            self.srs = location.parse_srs_header(self.raw_srs)
            longlat = CRS.from_epsg("4326")
            t = location.transformer(self.srs, longlat)

            for line in lines[1:]:
                if line != "" and line[0] != "#":
                    parts = line.split()
                    if len(parts) >= 3:
                        i = 3
                        filename = parts[0]
                        x, y = [float(p) for p in parts[1:3]]
                        z = float(parts[3]) if len(parts) >= 4 else None
                        if z is not None and math.isnan(z):
                            z = None # Not given, and PROJ can lose x and y with it
                        self.positions[filename] = (x, y)

                        # Always convert coordinates to WGS84
                        if z is not None:
                            x, y, z = t.TransformPoint(x, y, z)
                        else:
                            x, y = t.TransformPoint(x, y, 0)[:2]

                        not_used = []
                        yaw = pitch = roll = None

                        if len(parts) >= 7:
                            yaw, pitch, roll = [float(p) for p in parts[4:7]]
                            if math.isnan(yaw) or math.isnan(pitch) or math.isnan(roll):
                                if not (math.isnan(yaw) and math.isnan(pitch) and math.isnan(roll)):
                                    not_used.append(self.ANGLES)
                                yaw = pitch = roll = None
                            i = 7

                        (horizontal_accuracy, vertical_accuracy), columns, not_used_accuracy = parse_accuracies(parts[7:])
                        i += columns
                        if not_used_accuracy is not None:
                            not_used.append(not_used_accuracy)
                        self.not_used[filename] = not_used

                        extras = " ".join(parts[i:])
                        self.entries[filename] = GeoEntry(filename, x, y, z,
                                                        yaw, pitch, roll,
                                                        horizontal_accuracy, vertical_accuracy, 
                                                        extras)
                    else:
                        log.WARNING("Malformed geo line: %s" % line)
    
    def get_entry(self, filename):
        return self.entries.get(filename)

    def warn_about_height_unit(self, filenames):
        """
        Warn when the coordinate system has a unit other than the meter, but
        the conversion keeps the heights as they are, so they count as meters.
        :param filenames photos of the job, lines of other images do not count
        """
        with_height = [f for f, e in self.entries.items()
                       if f in filenames and e.z is not None and math.isfinite(e.z)]
        if not with_height:
            return

        x, y = self.positions[with_height[0]]
        unit = location.unit_of_heights_read_as_meters(self.srs, CRS.from_epsg("4326"), x, y)
        if unit:
            log.WARNING("The coordinate system of the image geolocation file uses the unit %s, but the heights in the "
                        "file are read as meters. Photos with a height: %s. Give the heights in meters, and leave the "
                        "other coordinates as they are." % (unit, len(with_height)))

    def warn_about_values_not_used(self, filenames, gps_accuracy=None):
        """
        Warn once for each kind of value that is not used as the file gives it.
        :param filenames photos of the job, lines of other images do not count
        :param gps_accuracy default accuracy, None when an option sets the accuracy of every photo
        """
        messages = {
            self.ANGLES: "Yaw, pitch and roll of %s photos in the image geolocation file are not used, because one or two "
                         "of the three are nan. These photos keep the angles of their own metadata, if they have any."}
        if gps_accuracy is not None:
            horizontal, vertical = default_gps_dop(gps_accuracy)
            messages[self.HORIZONTAL] = (
                "%s photos have a vertical accuracy in the image geolocation file, but no horizontal one. For the "
                "horizontal one the photo's own metadata counts, or {:g} m without it.").format(horizontal)
            messages[self.VERTICAL] = (
                "%s photos have a horizontal accuracy in the image geolocation file, but no vertical one. For the "
                "vertical one the photo's own metadata counts, or {:g} m without it.").format(vertical)
            messages[self.ACCURACIES] = (
                "The accuracies of %s photos in the image geolocation file are not used as given, because one of the two "
                "is not a number above 0. After a horizontal one above 0, a negative vertical one counts as the same "
                "number. The other photos get {:g} m horizontal and {:g} m vertical.").format(horizontal, vertical)

        for kind, message in messages.items():
            count = sum(kind in kinds for f, kinds in self.not_used.items() if f in filenames)
            if count:
                log.WARNING(message % count)


class GeoEntry:
    """
    One line of a geolocation file.

    Yaw, pitch and roll are in degrees, in the conventions of ODM_Photo.
    Yaw: 0 is the top of the image to the north, 90 to the east. Pitch: 0 is a
    camera that looks straight down, 90 one that looks at the horizon. Roll:
    0 is level, positive has the right side of the camera down.
    """
    def __init__(self, filename, x, y, z, yaw=None, pitch=None, roll=None, horizontal_accuracy=None, vertical_accuracy=None, extras=None):
        self.filename = filename
        self.x = x
        self.y = y
        self.z = z
        self.yaw = yaw
        self.pitch = pitch
        self.roll = roll
        self.horizontal_accuracy = horizontal_accuracy
        self.vertical_accuracy = vertical_accuracy
        self.extras = extras

    def __str__(self):
        return "{} ({} {} {}) ({} {} {}) ({} {}) {}".format(self.filename, 
                                             self.x, self.y, self.z,
                                             self.yaw, self.pitch, self.roll,
                                             self.horizontal_accuracy, self.vertical_accuracy,
                                             self.extras).rstrip()
    
    def position_string(self):
        return "{} {} {}".format(self.x, self.y, self.z)
