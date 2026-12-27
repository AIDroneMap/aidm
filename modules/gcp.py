import glob
import os
import math
import json
from modules import log
from modules import location
from modules import system
from pyproj import CRS

# Control points with a height that hold the model without the GPS positions
MIN_POINTS_WITH_HEIGHT = 3
# Points that a message names before it only counts
MAX_NAMES = 5

def fromFile(imgName):
    return imgName.replace("%20", " ")

def toFile(imgName):
    return imgName.replace(" ", "%20")

class GCPFile:
    def __init__(self, gcp_path):
        self.gcp_path = gcp_path
        self.entries = []
        self.raw_srs = ""
        self.srs = None
        self.read()
    
    def read(self):
        if self.exists():
            with open(self.gcp_path, 'r') as f:
                contents = f.read().strip()

            # Strip eventual BOM characters
            contents = contents.replace('\ufeff', '')
            
            lines = list(map(str.strip, contents.split('\n')))
            if lines:
                self.raw_srs = lines[0] # SRS
                self.srs = location.parse_srs_header(self.raw_srs)

                for line in lines[1:]:
                    if line != "" and line[0] != "#":
                        parts = line.split()
                        if len(parts) >= 6:
                            self.entries.append(line)
                        else:
                            log.WARNING("Malformed GCP line: %s" % line)

    def iter_entries(self):
        for entry in self.entries:
            yield self.parse_entry(entry)
    
    def check_entries(self):
        coords = {}
        gcps = {}
        errors = 0

        for entry in self.iter_entries():
            k = entry.coords_key()
            coords[k] = coords.get(k, 0) + 1
            if k not in gcps:
                gcps[k] = []
            gcps[k].append(entry)

        for k in coords:
            if coords[k] < 3:
                description = "insufficient" if coords[k] < 2 else "not ideal"
                for entry in gcps[k]:
                    log.WARNING(str(entry))
                log.WARNING("The number of images where the GCP %s has been tagged are %s" % (k, description))
                log.WARNING("You should tag at least %s more images" % (3 - coords[k]))
                log.WARNING("=====================================")
                errors += 1
        if len(coords) < 3:
            log.WARNING("Low number of GCPs detected (%s). For best results use at least 5." % (3 - len(coords)))
            log.WARNING("=====================================")
            errors += 1

        if errors > 0:
            log.WARNING("Some issues detected with GCPs (but we're going to process this anyway)")

    def parse_entry(self, entry):
        if entry:
            parts = entry.split()
            x, y, z, px, py, filename = parts[:6]
            filename = fromFile(filename)
            extras = " ".join(parts[6:])
            return GCPEntry(float(x), float(y), float(z), float(px), float(py), filename, extras)

    def get_entry(self, n):
        if n < self.entries_count():
            return self.parse_entry(self.entries[n])

    def entries_count(self):
        return len(self.entries)
    
    def checkpoints_count(self):
        c = 0
        for entry in self.iter_entries():
            if entry.is_checkpoint():
                c += 1
        return c
    
    def only_checkpoints(self):
        return self.checkpoints_count() == self.entries_count()

    def exists(self):
        return bool(self.gcp_path and os.path.exists(self.gcp_path))

    def make_resized_copy(self, gcp_file_output, ratio):
        """
        Creates a new resized GCP file from an existing GCP file. If one already exists, it will be removed.
        :param gcp_file_output output path of new GCP file
        :param ratio scale GCP coordinates by this value
        :return path to new GCP file
        """
        output = [self.raw_srs]

        for entry in self.iter_entries():
            entry.px *= ratio
            entry.py *= ratio
            entry.filename = toFile(entry.filename)
            output.append(str(entry))

        with open(gcp_file_output, 'w') as f:
            f.write('\n'.join(output) + '\n')

        return gcp_file_output

    def wgs84_utm_zone(self):
        """
        Finds the UTM zone where the first point of the GCP falls into
        :return utm zone string valid for a coordinates header
        """
        if self.entries_count() > 0:
            entry = self.get_entry(0)
            longlat = CRS.from_epsg("4326")
            lon, lat = location.transform2(self.srs, longlat, entry.x, entry.y)
            utm_zone, hemisphere = location.get_utm_zone_and_hemisphere_from(lon, lat)
            return "WGS84 UTM %s%s" % (utm_zone, hemisphere)

    def create_utm_copy(self, gcp_file_output, filenames=None, rejected_entries=None, include_extras=True):
        """
        Creates a new GCP file from an existing GCP file
        by optionally including only filenames and reprojecting each point to 
        a UTM CRS. Rejected entries can recorded by passing a list object to 
        rejected_entries.
        """
        if os.path.exists(gcp_file_output):
            os.remove(gcp_file_output)

        output = [self.wgs84_utm_zone()]
        target_srs = location.parse_srs_header(output[0])
        transformer = location.transformer(self.srs, target_srs)

        for entry in self.iter_entries():
            if filenames is None or entry.filename in filenames:
                # PROJ can give an infinite position for a point without a height
                has_height = not math.isnan(entry.z)
                entry.x, entry.y, z = transformer.TransformPoint(entry.x, entry.y, entry.z if has_height else 0.0)
                if has_height:
                    entry.z = z
                entry.filename = toFile(entry.filename)
                if not include_extras:
                    entry.extras = ''
                output.append(str(entry))
            elif isinstance(rejected_entries, list):
                rejected_entries.append(entry)

        with open(gcp_file_output, 'w') as f:
            f.write('\n'.join(output) + '\n')

        return gcp_file_output

    def leave_out_points_without_height(self, filenames):
        """
        Forget the control points that have no height. The file does not change.
        OpenSfM fits such a point as if it were at height 0, which tilts the
        model, unless the GPS positions of the photos hold it too. Checkpoints
        stay, because the model is not fitted to them.
        :param filenames photos of the job, points on other images do not count
        """
        with_height, without_height = {}, {}
        for entry in self.iter_entries():
            if entry.filename in filenames and not entry.is_checkpoint():
                points = without_height if math.isnan(entry.z) else with_height
                points[entry.coords_key()] = entry
        if not without_height:
            return

        names = ", ".join(entry.name() for entry in list(without_height.values())[:MAX_NAMES])
        if len(without_height) > MAX_NAMES:
            names += " and %s more" % (len(without_height) - MAX_NAMES)

        if len(with_height) < MIN_POINTS_WITH_HEIGHT:
            raise system.ExitException(
                "Control points without a height in the GCP file: %s (%s). Control points with a height: %s, and the "
                "job needs at least %s. Give the missing heights, take the points without a height out of the file, "
                "or use --force-gps." % (len(without_height), names, len(with_height), MIN_POINTS_WITH_HEIGHT))

        log.WARNING("Control points without a height are left out: %s (%s). To use them, give their heights or use "
                    "--force-gps." % (len(without_height), names))
        self.entries = [line for line, entry in zip(self.entries, self.iter_entries())
                        if entry.is_checkpoint() or not math.isnan(entry.z)]

    def warn_about_height_unit(self, filenames):
        """
        Warn when the coordinate system has a unit other than the meter, but
        create_utm_copy keeps the heights as they are, so they count as meters.
        :param filenames photos of the job, points on other images do not count
        """
        axes = self.srs.axis_info
        vertical = [a for a in axes if a.direction in ("up", "down")]
        if vertical:
            unit = vertical[0]
        elif self.srs.is_projected and axes:
            unit = axes[0]
        else:
            return # Longitude and latitude, with no unit of length

        if math.isclose(unit.unit_conversion_factor, 1.0, rel_tol=1e-4):
            return

        points = {}
        for entry in self.iter_entries():
            if entry.filename in filenames and not math.isnan(entry.z):
                points[entry.coords_key()] = entry
        if not points:
            return

        # PROJ converts the heights of some systems with a height unit, and not
        # those of others. Only the conversion itself tells which.
        entry = next(iter(points.values()))
        transformer = location.transformer(self.srs, location.parse_srs_header(self.wgs84_utm_zone()))
        low, high = [transformer.TransformPoint(entry.x, entry.y, z)[2] for z in (0.0, 1.0)]
        if not math.isclose(high - low, 1.0, abs_tol=1e-3):
            return

        log.WARNING("The coordinate system of the GCP file uses the unit %s (%.7g m), but the heights in the file "
                    "are read as meters. Control points with a height: %s. Give the heights in meters, and leave "
                    "the other coordinates as they are." % (unit.unit_name, unit.unit_conversion_factor, len(points)))

    def make_filtered_copy(self, gcp_file_output, images_dir, min_images=3):
        """
        Creates a new GCP file from an existing GCP file includes
        only the points that reference images existing in the images_dir directory.
        If less than min_images images are referenced, no GCP copy is created.
        :return gcp_file_output if successful, None if no output file was created.
        """
        if not self.exists() or not os.path.exists(images_dir):
            return None
        
        if os.path.exists(gcp_file_output):
            os.remove(gcp_file_output)

        files = list(map(os.path.basename, glob.glob(os.path.join(glob.escape(images_dir), "*"))))

        output = [self.raw_srs]
        files_found = 0
        
        for entry in self.iter_entries():
            if entry.filename in files:
                entry.filename = toFile(entry.filename)
                output.append(str(entry))
                files_found += 1

        if files_found >= min_images:
            with open(gcp_file_output, 'w') as f:
                f.write('\n'.join(output) + '\n')

            return gcp_file_output
    
    def export_opensfm_json(self, output_json, photos):
        """
        Creates a new GCP file in OpenSfM JSON format
        """
        if os.path.exists(output_json):
            os.remove(output_json)

        transformer = location.transformer(self.srs, CRS.from_epsg(4979))
        scale_z = 1.0
        if len(self.srs.axis_info) == 2:
            scale_z = self.srs.axis_info[0].unit_conversion_factor

        out = {
          "crs": "WGS84"
        }

        points = {}

        for entry in self.iter_entries():
            k = (entry.x, entry.y, entry.z if not math.isnan(entry.z) else 0.0)

            if not k in points:
                gcp_id = entry.extras
                if not gcp_id:
                    gcp_id = f"GCP-{len(points) + 1}"

                x, y, z = entry.x, entry.y, entry.z
                has_alt = not math.isnan(z)
                if not has_alt:
                    z = 0.0
                
                lon, lat, alt = transformer.TransformPoint(x, y, z)
                alt *= scale_z

                position = {
                    "latitude": lat,
                    "longitude": lon,
                }
                if has_alt:
                    position['altitude'] = alt
                
                points[k] = {
                    "id": gcp_id.strip(),
                    "role": "checkpoint" if entry.is_checkpoint() else "gcp",
                    "position": position,
                    "observations": []
                }
            
            filename = toFile(entry.filename)
            w, h = None, None

            for p in photos:
                if p.filename == filename:
                    w = p.width
                    h = p.height
                    break
            
            if w is None or h is None:
                log.WARNING(f"Cannot find {filename} in image list, it will not be used as ground control point.")
                continue
            
            size = max(w, h)
            points[k]["observations"].append({
                "shot_id": filename,
                "projection": [
                    (entry.px + 0.5 - w / 2.0) / size,
                    (entry.py + 0.5 - h / 2.0) / size,
                ]
            })
        
        out["points"] = list(points.values())

        with open(output_json, 'w') as f:
            f.write(json.dumps(out, indent=4))

        return output_json

class GCPEntry:
    def __init__(self, x, y, z, px, py, filename, extras=""):
        self.x = x
        self.y = y
        self.z = z
        self.px = px
        self.py = py
        self.filename = filename
        self.extras = extras

    def coords_key(self):
        return "{} {} {}".format(self.x, self.y, self.z)
    
    def name(self):
        """The name in the file, or the position of a point without one"""
        return self.extras.split()[0] if self.extras else "%s %s" % (self.x, self.y)

    def is_checkpoint(self):
        return self.extras.upper().startswith("CHK-")

    def __str__(self):
        return "{} {} {} {} {} {} {}".format(self.x, self.y, self.z, 
                                             self.px, self.py, 
                                             self.filename, 
                                             self.extras).rstrip()