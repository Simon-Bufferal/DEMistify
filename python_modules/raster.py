# -*- coding: utf-8 -*-
# ========================================================================= #
# Module raster - version 3.0 - 26/11/27 - Python 3.12+                     #
# CONTACT: Simon Bufféral - simon.bufferal@ens.fr                           #
# -> Shares GDAL operations, nodata audits and output handling.             #
#                                                                           #
# MODULE: python_modules.raster                                             #
#                                                                           #
# REQUIREMENTS: Python standard library, including sqlite3.                 #
#     GDAL command-line tools on PATH. Range reduction uses                 #
#     gdal raster zonal-stats and the GeoPackage driver.                    #
# ========================================================================= #
'''Shared GDAL operations, nodata analysis and output handling.'''

from contextlib import closing
from datetime import datetime, timezone
from hashlib import sha256
from json import JSONDecodeError, dumps, loads
from math import isfinite
from os import close as fdclose, environ, link as hardlink
from pathlib import Path
from platform import python_version
from re import DOTALL, search
from shlex import join as shjoin
from shutil import which
from subprocess import CalledProcessError, run as subrun
from sys import argv
from tempfile import TemporaryDirectory, mkstemp
from urllib.parse import unquote, urlsplit
from xml.etree.ElementTree import (
    Element, ElementTree, ParseError, SubElement, parse as readxml,
)


##############################################################################
########################### GDAL AND VIRTUAL RASTERS

# Suppress PAM sidecars when GDAL reads the source rasters.
NOPAM = {"GDAL_PAM_ENABLED" : "NO"}

# Enable sparse storage for rasters with large areas of nodata.
SPARSE = ["-co", "SPARSE_OK=TRUE"]

# Use predictor 3 for the listed floating-point types. elevation_co()
# uses predictor 2 for unlisted types.
PREDICTORS = {"byte" : None, "int8" : None,
              "float16" : 3, "float32" : 3, "float64" : 3}

# Base creation options for Float32 and other elevation rasters.
FLOAT_CO = ["-co", "COMPRESS=DEFLATE", "-co", "PREDICTOR=3",
            "-co", "TILED=YES", "-co", "BIGTIFF=IF_SAFER", *SPARSE]

# In a 36 Mpx mask test, predictor 2 increased the compressed file size.
BYTE_CO = ["-co", "COMPRESS=DEFLATE", "-co", "TILED=YES",
           "-co", "BIGTIFF=IF_SAFER", *SPARSE]

# Binary masks need only one bit per cell.
MASK_CO = ["-co", "COMPRESS=DEFLATE", "-co", "NBITS=1",
           "-co", "TILED=YES", "-co", "BIGTIFF=IF_SAFER", *SPARSE]


class QualityError (Exception) :
    '''
    Reports a processing error suitable for the command line.
    '''

###########################

def elevation_co (dtype) :
    '''
    Returns raster creation options for the requested elevation type.

    Uses the shared Float32 options so changes to compression also apply
    here. Selects the predictor by type if compression is enabled.
    '''
    options = []
    compressed = True
    for flag, value in zip(FLOAT_CO[::2], FLOAT_CO[1::2]) :
        if value.startswith("PREDICTOR=") :
            continue
        if value == "COMPRESS=NONE" :
            compressed = False
        options += [flag, value]

    predictor = PREDICTORS.get(str(dtype).lower(), 2)
    if predictor is None or not compressed :
        return options
    return options + ["-co", f"PREDICTOR={predictor}"]

###########################

def drop_compression () :
    '''
    Disables compression and removes predictors for this process.

    Updates the shared lists in place so callers that imported them by
    name see the change.
    '''
    for options in (FLOAT_CO, BYTE_CO, MASK_CO) :
        rebuilt = []
        for flag, value in zip(options[::2], options[1::2]) :
            if value.startswith("PREDICTOR=") :
                continue
            rebuilt += [flag, "COMPRESS=NONE" if value.startswith("COMPRESS=")
                              else value]
        options[:] = rebuilt

###########################

def shell (args, capture=True) :
    '''
    Runs a command with PAM disabled and returns its result.

    Raises QualityError if the executable is missing or returns an error.
    With capture=False, output goes to the calling terminal or stream.
    '''
    try :
        return subrun(args, check=True, text=True, capture_output=capture,
                      env={**environ, **NOPAM})
    except FileNotFoundError :
        raise QualityError(f"Executable not found: {args[0]}")
    except CalledProcessError as err :
        msg = err.stderr.strip() if err.stderr else ""
        raise QualityError(f"Command failed ({err.returncode}): "
                           f"{shjoin(args)}" + (f"\n{msg}" if msg else ""))

###########################

def need_gdal (*programs) :
    '''
    Checks the named executables and returns the GDAL version string.

    Rejects versions below 3.12 when the version string can be parsed.
    '''
    missing = [name for name in programs if which(name) is None]
    if missing :
        raise QualityError("Missing GDAL executable(s): " + ", ".join(missing)
                           + ". Install GDAL and put it on the PATH.")
    version = shell(["gdalinfo", "--version"]).stdout.strip()
    found = search(r"GDAL\s+(\d+)\.(\d+)", version)
    if found and (int(found.group(1)), int(found.group(2))) < (3, 12) :
        raise QualityError("GDAL 3.12 or newer is needed for "
                           f"the builtin raster calculator. Found: {version}")
    return version

###########################

def number (value) :
    '''
    Converts a value to float, returning None if conversion fails.
    '''
    if value is None :
        return None
    try :
        return float(value)
    except (TypeError, ValueError) :
        return None

###########################

def raster_info (path) :
    '''
    Returns the JSON metadata from gdalinfo.
    '''
    try :
        return loads(shell(["gdalinfo", "-json", str(path)]).stdout)
    except JSONDecodeError :
        raise QualityError(f"Could not read gdalinfo output for {path}")

###########################

def epsg_code (wkt) :
    '''
    Returns a trailing EPSG identifier for the whole CRS, if present.
    '''
    match = search(r',\s*(?:ID|AUTHORITY)\s*\[\s*"EPSG"\s*,\s*"?'
                   r'(\d+)"?\s*\]\s*\]\s*$', wkt)
    return f"EPSG:{match.group(1)}" if match else None

###########################

def band_element (tree) :
    '''
    Returns the first VRT band element, or raises QualityError.
    '''
    band = tree.getroot().find("VRTRasterBand")
    if band is None :
        raise QualityError("Unexpected VRT: no VRTRasterBand in it.")
    return band

###########################

def set_nodata (band, value) :
    '''
    Sets the nodata declaration on a VRT band, or removes it for None.
    '''
    already = band.find("NoDataValue")
    if value is None :
        if already is not None :
            band.remove(already)
        return
    target = already if already is not None else SubElement(band, "NoDataValue")
    target.text = repr(value)

###########################

def clear_derived_metadata (tree, byte=False) :
    '''
    Removes cached statistics and histograms from VRT bands.

    With byte=True, also removes scale, offset, units and interpretation
    metadata tied to the input values.
    '''
    for band in tree.getroot().findall("VRTRasterBand") :
        for histogram in band.findall("Histograms") :
            band.remove(histogram)
        for metadata in band.findall("Metadata") :
            for item in list(metadata) :
                if item.get("key", "").startswith("STATISTICS_") :
                    metadata.remove(item)
            if not len(metadata) :
                band.remove(metadata)
        if byte :
            for tag in (
                "Scale",
                "Offset",
                "UnitType",
                "ColorTable",
                "CategoryNames",
                "GDALRasterAttributeTable",
            ) :
                for child in band.findall(tag) :
                    band.remove(child)

###########################

def metadata_vrt (source, target, byte=False) :
    '''
    Writes a VRT of all input bands without cached statistics.

    Keeps the grid and samples. byte=True also removes metadata that can
    become invalid when digital numbers are remapped.
    '''
    shell(["gdal_translate", "-q", "-of", "VRT", str(source), str(target)])
    tree = readxml(target)
    clear_derived_metadata(tree, byte)
    tree.write(target)
    return target

###########################

def check_elevation_band (info, band=1) :
    '''
    Checks the selected band for unsupported elevation metadata.

    Rejects declared NaN nodata, dataset or alpha masks, and non-identity
    scale or offset values.
    '''
    bands = info.get("bands") or []
    if not 1 <= band <= len(bands) :
        raise QualityError(f"Band must be between 1 and {len(bands)}")
    selected = bands[band - 1]
    declared = number(selected.get("noDataValue"))
    if declared is not None and declared != declared :
        raise QualityError(
            "Declared NaN nodata is unsupported by the reclassification "
            "workflow. Prepare a distinct raster with finite nodata first."
        )
    if set(selected.get("mask", {}).get("flags", [])) & {
        "PER_DATASET",
        "ALPHA",
    }:
        raise QualityError(
            "Explicit dataset/alpha masks are unsupported by the audit. "
            "Apply the mask to nodata in a distinct raster first."
        )
    if selected.get("scale", 1) != 1 or selected.get("offset", 0) != 0 :
        raise QualityError(
            "Packed elevations with a scale/offset are unsupported. "
            "Unpack them to a distinct raster before processing."
        )

###########################

def band_vrt (source, target, band=1, nodata=None, keep=False) :
    '''
    Writes a VRT for one band with a chosen nodata declaration.

    keep=True retains the source declaration. Otherwise None removes it
    so that reductions can include the stored nodata values.
    '''
    shell(["gdal_translate", "-q", "-of", "VRT", "-b", str(band),
           str(source), str(target)])
    tree = readxml(target)
    clear_derived_metadata(tree)
    if not keep :
        set_nodata(band_element(tree), nodata)
    tree.write(target)
    return target

###########################

def min_max (path) :
    '''
    Returns band 1 extrema as floats, excluding declared nodata.

    GDAL reduces the data over one virtual zone. Reading the GeoPackage
    REAL fields avoids the decimal rounding of CLI statistics. The views
    use pixel coordinates so the reduction does not need resampling.
    '''
    from sqlite3 import connect, Error as SqliteError

    with TemporaryDirectory(prefix="demquality.range.") as tmp :
        work = Path(tmp)
        path = Path(path).resolve()
        info = raster_info(path)
        bands = info.get("bands") or []
        if not bands :
            raise QualityError("The range reduction needs a raster band.")
        width, height = map(str, info["size"])
        root = Element("VRTDataset", rasterXSize=width, rasterYSize=height)
        SubElement(root, "GeoTransform").text = "0,1,0,0,0,-1"
        band = SubElement(root, "VRTRasterBand",
                          dataType=bands[0]["type"], band="1")
        set_nodata(band, number(bands[0].get("noDataValue")))
        inside = SubElement(band, "SimpleSource")
        SubElement(inside, "SourceFilename", relativeToVRT="0").text = \
            str(path)
        SubElement(inside, "SourceBand").text = "1"
        values = work / "values.vrt"
        ElementTree(root).write(values)

        zone = Element("VRTDataset", rasterXSize=root.get("rasterXSize"),
                       rasterYSize=root.get("rasterYSize"))
        SubElement(zone, "GeoTransform").text = "0,1,0,0,0,-1"
        band = SubElement(zone, "VRTRasterBand", dataType="Byte", band="1")
        inside = SubElement(band, "ComplexSource")
        SubElement(inside, "SourceFilename", relativeToVRT="0").text = \
            str(values)
        SubElement(inside, "SourceBand").text = "1"
        SubElement(inside, "ScaleOffset").text = "1"
        SubElement(inside, "ScaleRatio").text = "0"
        zones = work / "zones.vrt"
        ElementTree(zone).write(zones)

        result = work / "extrema.gpkg"
        shell(["gdal", "raster", "zonal-stats", "-q", "-i", str(values),
               "--zones", str(zones), "--stat", "min", "--stat", "max",
               "--chunk-size", "64MB", "-f", "GPKG", "-o", str(result)])
        try :
            with closing(connect(result)) as connection :
                tables = connection.execute(
                    "SELECT table_name FROM gpkg_contents"
                ).fetchall()
                if len(tables) != 1 :
                    raise QualityError("Unexpected range reduction layers.")
                table = tables[0][0].replace('"', '""')
                low, high = connection.execute(
                    f'SELECT MIN("min"), MAX("max") FROM "{table}"'
                ).fetchone()
        except SqliteError as err :
            raise QualityError(f"Could not read the reduced extrema: {err}")
    if low is not None and high is not None and low > high :
        return None, None
    return number(low), number(high)

###########################

def lut_vrt (source, target, lut, src_nodata, dst_nodata, band=1) :
    '''
    Writes a one-band Byte VRT with the supplied lookup table.

    The table clamps values outside its endpoints. Separate input and
    output nodata declarations let the caller reserve a code.
    '''
    shell(["gdal_translate", "-q", "-of", "VRT", "-b", str(band),
           str(source), str(target)])
    tree = readxml(target)
    clear_derived_metadata(tree, byte=True)
    band_xml = band_element(tree)
    band_xml.set("dataType", "Byte")
    set_nodata(band_xml, dst_nodata)

    source_xml = band_xml.find("SimpleSource")
    if source_xml is None :
        source_xml = band_xml.find("ComplexSource")
    if source_xml is None :
        raise QualityError("Unexpected VRT: no source element in it.")
    source_xml.tag = "ComplexSource"
    for tag in ("LUT", "NODATA") :
        for node in source_xml.findall(tag) :
            source_xml.remove(node)
    if src_nodata is not None :
        SubElement(source_xml, "NODATA").text = repr(src_nodata)
    SubElement(source_xml, "LUT").text = lut
    tree.write(target)
    return target

###########################

def lut_to_byte (source, target, lut, src_nodata, dst_nodata, workdir,
                 name="lut", band=1) :
    '''
    Writes a Byte raster through a lookup table and returns the command.
    '''
    vrt = lut_vrt(source, workdir / f"{name}.vrt", lut,
                  src_nodata, dst_nodata, band)
    command = ["gdal_translate", "-q", "-ot", "Byte", *BYTE_CO,
               str(vrt), str(target)]
    shell(command)
    return command

###########################

def histogram (path) :
    '''
    Reads up to 256 bucket counts from gdalinfo.
    '''
    text = shell(["gdalinfo", "-hist", str(path)]).stdout
    found = search(r"buckets from ([-\d.eE+]+) to ([-\d.eE+]+):\s*\n(.*)",
                   text, DOTALL)
    if not found :
        raise QualityError(f"No histogram could be read from {path.name}.")
    return [int(v) for v in found.group(3).split()[:256]]

###########################

def quantile (path, level, src_nodata, workdir, passes=2) :
    '''
    Estimates a band 1 quantile from successive Byte histograms.

    Each pass narrows the interval around the target bucket. The default
    allows up to three passes. Code 255 is excluded from the counts.
    '''
    if not 0.0 < level < 1.0 :
        raise QualityError("The quantile must sit between 0 and 1.")

    low, high = min_max(path)
    if low is None or high is None :
        raise QualityError(f"Could not measure the range of {path.name}.")
    if high <= low :
        return low

    answer = high
    for step in range(passes + 1) :
        if high <= low :
            break
        view = lut_vrt(path, workdir / f"quantile{step}.vrt",
                       f"{low!r}:0,{high!r}:254", src_nodata, 255.0)
        counts = histogram(view)[:255]
        total = sum(counts)
        if total == 0 :
            break

        width = (high - low) / 254.0
        running = 0
        bucket = 254
        for index, count in enumerate(counts) :
            running += count
            if running / total >= level :
                bucket = index
                break

        answer = low + bucket * width
        # Refine the interval around the selected bucket.
        low, high = answer - width, answer + width

    return answer


##############################################################################
########################### NODATA AUDIT

# Common sentinel values. These labels are applied only after the range test
# has already identified the value as implausible.
KNOWN = {-3.4028234663852886e38 : "Float32 -FLT_MAX, the ESRI empty marker",
          3.4028234663852886e38 : "Float32 +FLT_MAX",
                        -9999.0 : "conventional -9999 nodata",
                       -99999.0 : "conventional -99999 nodata",
                       -32768.0 : "Int16 minimum, SRTM and DTED voids",
                       -32767.0 : "Int16 minimum + 1, void marker",
                        32767.0 : "Int16 maximum",
         -1.7976931348623157e308: "Float64 -DBL_MAX"}

# Default audit interval in stored elevation units, intended for metres.
PLAUSIBLE_MIN = -12000.0
PLAUSIBLE_MAX = 9000.0

# A zero fill can pass the range test. The frequency test compares exact
# zeros with nearby elevations on floating-point bands. A valid plateau
# can meet the same criteria.
FLAT_VALUES = [0.0]
FLAT_WINDOW = 1.0          # Half-width of the comparison in raster units.
FLAT_RATIO = 10.0          # Minimum ratio to the nearby population.
FLAT_SHARE = 0.001         # Minimum fraction of all cells.

###########################

def interval (value) :
    '''
    Returns a GDAL reclassification interval for a candidate value.

    At magnitudes of 1e30 or more, the interval covers the whole signed
    tail to include sentinel variants. Other values use exact equality.
    '''
    if value <= -1e30 :
        return "[-inf,-1e30]"
    if value >= 1e30 :
        return "[1e30,inf]"
    return f"[{value!r},{value!r}]"

###########################

def gdalg_excluding (source, target, values) :
    '''
    Writes a GDALG reclassification that marks the given intervals nodata.
    '''
    if not values :
        raise QualityError("Nothing to exclude.")
    mapping = ";".join(f"{interval(v)}=NO_DATA" for v in values)
    shell(["gdal", "raster", "reclassify", "-q", "-i", str(source),
           "-o", str(target), "--mapping", mapping + ";DEFAULT=PASS_THROUGH",
           "-f", "GDALG", "--overwrite"])
    return target

###########################

def population (source, selection, total) :
    '''
    Estimates how many cells match a reclassification rule.

    Scales the GDAL mean of a virtual 0/1 raster by the cell count. The
    reported mean is rounded. Use a source with no active nodata mask.
    '''
    with TemporaryDirectory(prefix="demquality.") as tmp :
        flag = Path(tmp) / "flag.gdalg.json"
        shell(["gdal", "raster", "reclassify", "-q", "-i", str(source),
               "-o", str(flag), "--mapping", f"{selection};DEFAULT=0",
               "--ot", "UInt8", "-f", "GDALG", "--overwrite"])
        text = shell(["gdalinfo", "-stats", "-json", str(flag)]).stdout
        try :
            info = loads(text)
        except JSONDecodeError :
            raise QualityError("Could not read the indicator statistics.")
    stats = info["bands"][0].get("metadata", {}).get("", {})
    mean = number(stats.get("STATISTICS_MEAN"))
    if mean is None :
        raise QualityError("The indicator raster reported no mean.")
    return int(round(mean * total))

###########################

def count_value (source, value, total) :
    '''
    Estimates the population of the interval selected by value.
    '''
    return population(source, f"{interval(value)}=1", total)

###########################

def implausible (value, low, high) :
    '''
    Flags non-finite values or values outside the plausible interval.
    '''
    if value is None :
        return False
    if not isfinite(value) :
        return True
    return value < low or value > high

###########################

def explain (value) :
    '''
    Labels a candidate using known sentinel values or the range rule.
    '''
    for known, text in KNOWN.items() :
        if known == value or (known != 0
                              and abs(value - known) <= abs(known) * 1e-6) :
            return text
    return "outside the plausible elevation range"

###########################

def flat_marker (source, value, total, window=FLAT_WINDOW, ratio=FLAT_RATIO,
                 share=FLAT_SHARE) :
    '''
    Tests whether a value occurs much more often than nearby elevations.

    The candidate must occupy at least share of all cells. Its count must
    also reach ratio times the count of other cells within window, with
    a minimum comparison count of one. Returns a candidate record or None.
    '''
    exact = count_value(source, value, total)
    if not total or exact < share * total :
        return None

    low, high = value - window, value + window
    around = population(source,
                        f"[{low!r},{value!r})=1;({value!r},{high!r}]=1", total)
    if exact < ratio * max(around, 1) :
        return None

    return {"value" : value, "reason" : "frequency spike; candidate flat fill",
            "count" : exact, "percent" : 100.0 * exact / total,
            "neighbours" : around, "window" : window}

###########################

def flat_markers (path, total, dtype, found, declared, values=FLAT_VALUES) :
    '''
    Tests plausible fill candidates on a floating-point band.

    Skips values already declared as nodata or detected by the audit.
    '''
    if not str(dtype).lower().startswith("float") :
        return []

    candidates = [v for v in values if v not in found and v != declared]
    if not candidates :
        return []

    markers = []
    with TemporaryDirectory(prefix="demquality.") as tmp :
        whole = band_vrt(path, Path(tmp) / "flat.vrt", nodata=None)
        for value in candidates :
            marker = flat_marker(whole, value, total)
            if marker is not None :
                markers.append(marker)
    return markers

###########################

def nodata_values (report) :
    '''
    Returns declared nodata followed by the detected candidates.
    '''
    values = []
    if report["nodata"] is not None :
        values.append(report["nodata"])
    values += [marker["value"] for marker in report["markers"]]
    return values

###########################

def audit (path, low=PLAUSIBLE_MIN, high=PLAUSIBLE_MAX, limit=4, counts=True,
           flat=True) :
    '''
    Audits band 1 for candidate nodata values.

    Removes implausible extrema one at a time up to limit, then optionally
    tests the frequency of exact zero in floating-point data. Returns
    raw and filtered extrema, candidate records and any population
    estimates. The flat test estimates counts even when counts=False.
    '''
    info = raster_info(path)
    check_elevation_band(info)
    bands = info.get("bands") or []
    if not bands :
        raise QualityError(f"No readable band in {path}")

    width, height = int(info["size"][0]), int(info["size"][1])
    declared = number(bands[0].get("noDataValue"))
    total = width * height
    markers = []
    truncated = False

    with TemporaryDirectory(prefix="demquality.") as tmp :
        work = Path(tmp)

      # Include stored nodata when measuring the raw range.
        bare = band_vrt(path, work / "bare.vrt", nodata=None)
        raw_low, raw_high = min_max(bare)

        found = []
        if declared is None :
            data_low, data_high = raw_low, raw_high
        else :
            base = band_vrt(path, work / "work.vrt", keep=True)
            data_low, data_high = min_max(base)

        for turn in range(limit) :
            guilty = None
            for extreme in (data_low, data_high) :
                if extreme is None or extreme in found :
                    continue
                if declared is not None and extreme == declared :
                    continue
                if implausible(extreme, low, high) :
                    guilty = extreme
                    break

            if guilty is None :
                break

            found.append(guilty)
            markers.append({"value" : guilty, "reason" : explain(guilty),
                            "count" : None, "percent" : None})

          # The first candidate supplies nodata when the source has none.
            if declared is None and len(found) == 1 :
                base = band_vrt(path, work / "seeded.vrt", nodata=guilty)
            else :
                seed = band_vrt(path, work / f"seed{turn}.vrt",
                                nodata=declared if declared is not None
                                else found[0])
                base = gdalg_excluding(seed, work / f"step{turn}.gdalg.json",
                                       found)

            data_low, data_high = min_max(base)
        else :
            truncated = any(implausible(e, low, high)
                            for e in (data_low, data_high) if e is not None)

      # Recompute the elevation range after excluding any frequency spikes.
        spikes = (flat_markers(path, total, bands[0].get("type", ""), found,
                               declared) if flat else [])
        if spikes :
            markers += spikes
            found += [marker["value"] for marker in spikes]
            seed = band_vrt(path, work / "flat_seed.vrt",
                            nodata=declared if declared is not None
                            else found[0])
            base = gdalg_excluding(seed, work / "flat.gdalg.json", found)
            data_low, data_high = min_max(base)

        if counts and markers :
            whole = band_vrt(path, work / "count.vrt", nodata=None)
            for marker in markers :
                if marker["count"] is not None :
                    continue
                cells = count_value(whole, marker["value"], total)
                marker["count"] = cells
                marker["percent"] = 100.0 * cells / total if total else 0.0

    return {"path" : path, "width" : width, "height" : height,
            "bands" : len(bands), "dtype" : str(bands[0].get("type", "?")),
            "nodata" : declared, "raw_min" : raw_low, "raw_max" : raw_high,
            "data_min" : data_low, "data_max" : data_high,
            "markers" : markers,
            "counted" : bool(markers) and all(marker["count"] is not None
                                              for marker in markers),
            "truncated" : truncated, "cells" : total}

###########################

def preflight (path, strict, workdir, band=1, low=PLAUSIBLE_MIN,
               high=PLAUSIBLE_MAX, limit=4, counts=False, flat=True) :
    '''
    Returns the dataset to read next and the audit report.

    Audits band 1 only. strict=True returns a temporary GDALG dataset
    if candidates were found. Other calls return the original path.
    '''
    if band != 1 :
        raise QualityError(
            "The nodata audit currently examines band 1 only. Extract the "
            "selected elevation band to a distinct raster before auditing."
        )
    report = audit(path, low, high, limit, counts, flat)
    if not report["markers"] or not strict :
        return path, report

    values = nodata_values(report)
    seed = band_vrt(path, workdir / "preflight_seed.vrt", band=band,
                    nodata=values[0])
    return (gdalg_excluding(seed, workdir / "preflight.gdalg.json", values),
            report)

###########################

def show (value, digits=8) :
    '''
    Formats a number to the given precision or marks None as unavailable.
    '''
    return "not available" if value is None else f"{value:.{digits}g}"

###########################

def report_text (report) :
    '''
    Formats the audit report for terminal display.
    '''
    lines = ["", "Data quality audit", "------------------",
             f"Path:             {report['path']}",
             f"Dimensions:       {report['width']} × {report['height']} "
             f"({report['cells']:,} cells)",
             f"Band 1 datatype:  {report['dtype']}",
             f"Declared nodata:  {show(report['nodata'])}",
             f"Raw minimum:      {show(report['raw_min'])}",
             f"Raw maximum:      {show(report['raw_max'])}",
             f"Elevation range:  {show(report['data_min'])} to "
             f"{show(report['data_max'])}"]

    if not report["markers"] :
        lines += ["", ">> No candidate found by the enabled audit rules."]
        return "\n".join(lines)

    lines += ["", f">> Candidate nodata markers: {len(report['markers'])}"]
    for marker in report["markers"] :
        lines.append(f" | value {show(marker['value'])}")
        lines.append(f"    {marker['reason']}")
        if marker["count"] is not None :
            lines.append(f"    {marker['count']:,} cells "
                         f"({marker['percent']:.4f}% of the raster)")
        if "neighbours" in marker :
            lines.append(f"    against {marker['neighbours']:,} cells within "
                         f"{marker['window']:g} of it")
    lines += ["", "Undeclared values enter terrain calculations as data. "
                  "Their meaning requires source documentation."]
    if any("neighbours" in marker for marker in report["markers"]) :
        lines.append(
            "WARNING: Frequent zero can be valid terrain. Cleaning removes "
            "this candidate; use --no-flat to preserve it."
        )
    if report["truncated"] :
        lines.append("Detection hit its limit; raise --max-sentinels to keep "
                     "looking.")
    return "\n".join(lines)

###########################

def check_nodata (value, report) :
    '''
    Checks a proposed nodata value against the datatype and data range.

    An existing declaration or detected candidate is exempt from the
    range check. The function rejects NaN explicitly.
    '''
    if value != value :
        raise QualityError(
            "NaN canonical nodata is unsupported. Choose finite nodata."
        )
    dtype = report["dtype"].lower()
    ranges = {
        "byte": (0, 255),
        "int8": (-128, 127),
        "uint16": (0, 65535),
        "int16": (-32768, 32767),
        "uint32": (0, 4294967295),
        "int32": (-2147483648, 2147483647),
        "uint64": (0, 18446744073709551615),
        "int64": (-9223372036854775808, 9223372036854775807),
    }
    if dtype in ranges :
        low, high = ranges[dtype]
        if (
            not isfinite(value)
            or value != int(value)
            or not low <= value <= high
        ) :
            raise QualityError(
                f"Nodata {value} cannot be represented as {dtype}."
            )
    elif (
        dtype == "float32"
        and isfinite(value)
        and abs(value) > 3.4028234663852886e38
    ) :
        raise QualityError("The nodata value exceeds Float32 range.")
    known = nodata_values(report)
    if value not in known :
        low, high = report["data_min"], report["data_max"]
        if low is not None and high is not None and low <= value <= high :
            raise QualityError(
                "The requested nodata lies inside the valid elevation "
                "range. Choose an explicit value outside that range."
            )


##############################################################################
########################### OUTPUT PATHS AND PROVENANCE

def temp_beside (target) :
    '''
    Returns an unused temporary TIFF pathname in the target directory.
    '''
    handle, name = mkstemp(prefix=f".{target.stem}.", suffix=".tmp.tif",
                           dir=target.parent)
    fdclose(handle)
    temp = Path(name)
    temp.unlink(missing_ok=True)
    return temp

###########################

def aliases (first, second) :
    '''
    Checks for equal resolved paths or an existing shared inode.
    '''
    first, second = Path(first), Path(second)
    return first.resolve() == second.resolve() or (
        first.exists() and second.exists() and first.samefile(second)
    )

###########################

def input_files (inputs) :
    '''
    Collects local raster dependencies for output path checks.

    Follows local VRT source paths and adds files reported by GDAL for
    other datasets. Relative VRT paths follow relativeToVRT. Known
    remote references are skipped when walking the VRT XML.
    '''
    pending = [Path(source).expanduser().resolve() for source in inputs]
    found = {}
    while pending :
        path = pending.pop()
        if path in found :
            continue
        found[path] = None
        if not path.is_file() :
            continue
        try :
            with path.open("rb") as stream :
                header = stream.read(512)
        except OSError :
            continue
        if path.suffix.lower() == ".vrt" or b"<VRTDataset" in header :
            try :
                tree = readxml(path)
            except (OSError, ParseError) :
                continue
            for node in tree.getroot().iter() :
                if node.tag not in ("SourceFilename", "SourceDataset") :
                    continue
                name = (node.text or "").strip()
                if not name :
                    continue
                if name.startswith("file://") :
                    address = urlsplit(name)
                    if address.netloc not in ("", "localhost") :
                        continue
                    name = unquote(address.path)
                elif name.startswith("/vsi") :
                    if name.startswith(("/vsicurl/http://",
                                        "/vsicurl/https://")) :
                        continue
                    raise QualityError(
                        "This virtual input has unsupported filesystem "
                        "dependencies. Use a distinct materialized input."
                    )
                elif "://" in name :
                    continue
                elif name.startswith("<") :
                    raise QualityError(
                        "Inline virtual dataset references are unsupported. "
                        "Use a distinct materialized input."
                    )
                source = Path(name).expanduser()
                if not source.is_absolute() :
                    folder = (path.parent
                              if node.get("relativeToVRT") == "1"
                              else Path.cwd())
                    source = folder / source
                if ":" in name and not source.exists() :
                    raise QualityError(
                        "This virtual input uses an unsupported subdataset "
                        "reference. Extract it to a distinct raster first."
                    )
                pending.append(source.resolve())
            continue
        try :
            files = raster_info(path).get("files", [])
        except QualityError :
            continue
        for name in files :
            if name.startswith("/vsi") or "://" in name :
                continue
            source = Path(name).expanduser()
            if source.is_absolute() :
                pending.append(source.resolve())
            else :
              # A relative driver file list may use either path convention.
              # Protect both local spellings rather than guess one away.
                pending.append((Path.cwd() / source).resolve())
                pending.append((path.parent / source).resolve())
    return list(found)

###########################

def check_paths (inputs, outputs, overwrite=False, provenance=None) :
    '''
    Rejects output paths that collide with inputs or each other.

    Protects associated masks, overviews and PAM files. Existing output
    sidecars block replacement. An existing provenance file must contain
    a JSON object.
    '''
    outputs = list(map(Path, outputs))
    products = outputs + (
        [Path(provenance)] if provenance is not None else []
    )
    protected = input_files(inputs)
    protected += [
        Path(str(source) + suffix)
        for source in list(protected)
        for suffix in (".aux.xml", ".ovr", ".msk")
    ]
    for index, target in enumerate(products) :
        if any(aliases(target, source) for source in protected) :
            raise QualityError(f"Output aliases an input: {target}")
        if any(
            aliases(target, other)
            or any(
                aliases(target, Path(str(other) + suffix))
                or aliases(other, Path(str(target) + suffix))
                for suffix in (".aux.xml", ".ovr", ".msk")
            )
            for other in products[:index]
        ) :
            raise QualityError(f"Output paths conflict: {target}")
    for target in outputs :
        if (target.exists() or target.is_symlink()) and not overwrite :
            raise QualityError(
                f"Output already exists: {target}; use --overwrite."
            )
      # Associated files may still describe a previous version of this TIFF.
      # Refuse replacement until the user chooses a distinct dataset name.
        for suffix in (".aux.xml", ".ovr", ".msk") :
            sidecar = Path(str(target) + suffix)
            if sidecar.exists() :
                raise QualityError(
                    f"Output has an associated file: {sidecar}. "
                    "Choose a distinct output path."
                )
    if provenance is not None and Path(provenance).exists() :
        try :
            if not isinstance(loads(Path(provenance).read_text(encoding="utf-8")),
                              dict) :
                raise ValueError("expected a JSON object")
        except (JSONDecodeError, OSError, ValueError) as err :
            raise QualityError(
                f"Invalid existing provenance: {provenance}: {err}"
            )

###########################

def validate_raster (path, source=None, dtype=None, nodata=None) :
    '''
    Checks output metadata and returns the GDAL raster description.

    When supplied, source defines the expected dimensions, geotransform
    and CRS. dtype and nodata apply to band 1.
    '''
    made = raster_info(path)
    if not made.get("bands") or any(v <= 0 for v in made.get("size", [])) :
        raise QualityError(f"Invalid raster output: {path}")
    if dtype and made["bands"][0].get("type", "").lower() != dtype.lower() :
        raise QualityError(f"Unexpected output datatype: {path}")
    if source is not None :
        expected = raster_info(source)
        for key in ("size", "geoTransform", "coordinateSystem") :
            if made.get(key) != expected.get(key) :
                raise QualityError(
                    f"Output does not match source {key}: {path}"
                )
    if nodata is not None and made["bands"][0].get("noDataValue") != nodata :
        raise QualityError(f"Unexpected output nodata: {path}")
    return made

###########################

def install (temp, target, overwrite) :
    '''
    Installs one raster file at its final path.

    Without overwrite, a hard link prevents replacement even if the
    destination appears after the path check.
    '''
    temp, target = Path(temp), Path(target)
    if not temp.exists() or temp.stat().st_size == 0 :
        raise QualityError(
            f"No nonempty output was written for {target.name}"
        )
    if aliases(temp, target) :
        raise QualityError("Temporary and final outputs alias each other.")
    if overwrite :
        temp.replace(target)
    else :
      # The hard link fails if the destination appeared after the path check.
        try :
            hardlink(temp, target)
        except FileExistsError :
            raise QualityError(f"Output already exists: {target}")
        temp.unlink()

###########################

def merge_provenance (path, stage, payload) :
    '''
    Updates one stage in the shared JSON record.

    Adds runtime details, source fingerprints and the invocation. The
    replacement affects one file, so writers sharing a record should
    run sequentially to preserve each stage update.
    '''
    document = {}
    path = Path(path)
    if path.exists() :
        try :
            document = loads(path.read_text(encoding="utf-8"))
            if not isinstance(document, dict) :
                raise ValueError("expected a JSON object")
        except (JSONDecodeError, OSError, ValueError) as err :
            raise QualityError(f"Cannot merge provenance {path}: {err}")

    software = payload.setdefault("software", {})
    software["python"] = python_version()
    modules_folder = Path(__file__).resolve().parent
    folder = modules_folder.parent
    software["source_sha256"] = {
        source.name: sha256(source.read_bytes()).hexdigest()
        for source in [
            *sorted(folder.glob("*.py")),
            *sorted(modules_folder.glob("*.py")),
            folder / "demistify",
        ]
        if source.is_file()
    }
    payload["invocation"] = list(argv)
    document[stage] = payload
    document["updated_utc"] = datetime.now(timezone.utc).isoformat()

    def json_safe (value) :
        if isinstance(value, float) and not isfinite(value) :
            return str(value)
        if isinstance(value, dict) :
            return {key: json_safe(item) for key, item in value.items()}
        if isinstance(value, (list, tuple)) :
            return [json_safe(item) for item in value]
        return value

    document = json_safe(document)
    path.parent.mkdir(parents=True, exist_ok=True)
    handle, name = mkstemp(
        prefix=f".{path.name}.", suffix=".tmp", dir=path.parent
    )
    fdclose(handle)
    temp = Path(name)
    try :
        temp.write_text(
            dumps(document, indent=2, allow_nan=False), encoding="utf-8"
        )
        temp.replace(path)
    finally :
        temp.unlink(missing_ok=True)


##############################################################################
########################### COMMAND DISPLAY AND PROMPTS

def short_path (token, base) :
    '''
    Shortens absolute paths for display, including NAME=/path arguments.
    '''
    head = ""
    value = token
    if not value.startswith("/") and "=/" in value :
        head, _, value = value.partition("=")
        head += "="
    if not value.startswith("/") :
        return token
    full = Path(value)
    for anchor in (base, Path.cwd()) :
        try :
            return head + str(full.relative_to(anchor))
        except ValueError :
            continue
    return head + full.name

###########################

def display_command (command, base) :
    '''
    Returns a shell-quoted command with shortened paths for display.
    '''
    return shjoin([short_path(token, base) for token in command])

###########################

def ask (prompt) :
    '''
    Reads a response, raising QualityError on EOF or interruption.
    '''
    try :
        return input(prompt)
    except EOFError :
        raise QualityError("Standard input ended with a question pending. "
                           "Use --non-interactive without a terminal.")
    except KeyboardInterrupt :
        raise QualityError("Interrupted by the user.")

###########################

def step (text) :
    '''
    Prints a stage announcement.
    '''
    print(f">> {text}")

###########################

def more (text) :
    '''
    Prints a line beneath a stage announcement.
    '''
    print(f" | {text}")

###########################

def ask_defaults (summary=None) :
    '''
    Offers to use defaults before prompting for individual settings.

    A blank reply accepts the defaults. The launcher can pass the
    response to each stage so this question is only asked once.
    '''
    print()
    if summary :
        step(f"Defaults: {summary}.")
    return ask(" | Run all parameters as default [Y/n]: ").strip().lower() \
           in ("", "y", "yes")
           