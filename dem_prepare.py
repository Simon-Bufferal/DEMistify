#!/usr/bin/env python3
# -*- coding: utf-8 -*-
# ========================================================================= #
# Executable dem_prepare - version 3.0 - 26/11/27 - Python 3.12+            #
# CONTACT: Simon Bufféral - simon.bufferal@ens.fr                           #
# -> Audits nodata candidates and prepares a DEM in the requested CRS.      #
#                                                                           #
# USAGE: $ python3 dem_prepare.py DEM.tif [OUT.tif] [options]               #
#                                                                           #
# REQUIREMENTS: GDAL 3.12+ command-line tools on PATH.                      #
#     Python uses the standard library and python_modules/raster.py.        #
#                                                                           #
# INPUT: A single elevation band with no scale or offset packing.           #
#     Dataset and alpha masks, and declared NaN nodata, are rejected.       #
#                                                                           #
# OPTIONS:                                                                  #
#     --target-crs CRS    Target CRS, for example EPSG:32634.               #
#     --resolution X Y    Pixel dimensions in target CRS units.             #
#     --resampling NAME   nearest, bilinear, cubic or average.              #
#     --clean             Reclassify candidates (default).                  #
#     --no-clean          Audit without reclassifying candidates.           #
#     --no-preflight      Skip the audit and candidate reclassification.    #
#     --no-flat           Disable the frequency test for exact zero.        #
#     --non-interactive   Use supplied options and defaults.                #
#     --ask-all           Skip the initial offer to use defaults.           #
#     --no-compress       Write uncompressed output.                        #
#     --overwrite         Allow replacement of an existing output.          #
#     --no-overwrite      Refuse replacement (default).                     #
#     --provenance PATH   Set the JSON processing record path.              #
#                                                                           #
# OUTPUT:                                                                   #
#     GeoTIFF, named <stem>_prepared<suffix> by default.                    #
#     The default filename retains the input suffix.                        #
#     Settings are recorded in <output_stem>_demistify.json.                #
#                                                                           #
# EXAMPLES: $ python3 dem_prepare.py DEM.tif --target-crs EPSG:32634        #
#           $ python3 dem_prepare.py DEM.tif --non-interactive --no-flat    #
# ========================================================================= #
#
# Undeclared nodata values enter resampling as elevations and can affect
# neighbouring cells. The audit tests extreme values and, by default,
# frequent exact zeros in floating-point data. These rules identify
# candidates; valid zero elevations can also meet the frequency criterion.
#
# Reclassification uses a virtual dataset before translation or reprojection.
# The prepared raster is written separately from the input.

########################### IMPORTS

from argparse import ArgumentParser
from contextlib import ExitStack
from datetime import datetime, timezone
from json import loads, JSONDecodeError
from math import floor, isfinite
from pathlib import Path
from sys import stderr, exit as sysexit
from tempfile import TemporaryDirectory

if __package__:
    from .python_modules.raster import (
        QualityError,
        ask_defaults,
        check_elevation_band,
        check_paths,
        drop_compression,
        elevation_co,
        epsg_code,
        install,
        merge_provenance,
        metadata_vrt,
        min_max,
        more,
        need_gdal,
        preflight,
        report_text,
        shell,
        step,
    )
else:
    from python_modules.raster import (
        QualityError,
        ask_defaults,
        check_elevation_band,
        check_paths,
        drop_compression,
        elevation_co,
        epsg_code,
        install,
        merge_provenance,
        metadata_vrt,
        min_max,
        more,
        need_gdal,
        preflight,
        report_text,
        shell,
        step,
    )

##############################################################################
########################### SETTINGS

RESAMPLING = {
    "nearest"  : "Keeps the sample values, can look blocky.",
    "bilinear" : "Smooth, and the usual choice for elevation.",
    "cubic"    : "Smoother, but can overshoot at sharp edges.",
    "average"  : "Mean of the cells underneath, for going coarser."}

# Candidate nodata values in preference order for each data type.
SENTINELS = {"float" : [-9999.0, -32768.0, -1e30],
             "int16" : [-32768.0],
             "int32" : [-9999.0, -2147483648.0],
             "int64" : [-9999.0, -2147483648.0],
             "byte"  : [0.0, 255.0]}

##############################################################################
########################### STDIN

def read_arguments () :
    '''
    Parses command-line arguments and checks explicit pixel dimensions.
    '''
    parser = ArgumentParser(description="Clean and reproject a DEM.")
    parser.add_argument("input", type=Path)
    parser.add_argument("output", type=Path, nargs="?")

    keep = parser.add_mutually_exclusive_group()
    keep.add_argument("--overwrite", dest="overwrite", action="store_true")
    keep.add_argument("--no-overwrite", dest="overwrite", action="store_false")
    parser.set_defaults(overwrite=False)

    parser.add_argument("--non-interactive", action="store_true")
    parser.add_argument("--no-compress", action="store_true")
    parser.add_argument("--target-crs")
    parser.add_argument("--resolution", nargs=2, type=float,
                        metavar=("XRES", "YRES"))
    parser.add_argument("--resampling", choices=sorted(RESAMPLING))

    clean = parser.add_mutually_exclusive_group()
    clean.add_argument("--clean", dest="clean", action="store_true")
    clean.add_argument("--no-clean", dest="clean", action="store_false")
    parser.set_defaults(clean=True)

    parser.add_argument("--no-preflight", action="store_true")
    parser.add_argument("--no-flat", action="store_true")
    parser.add_argument("--ask-all", action="store_true")
    parser.add_argument("--provenance", type=Path)
    args = parser.parse_args()
    if args.resolution and any(not isfinite(value) or value <= 0
                               for value in args.resolution) :
        parser.error("--resolution requires two finite positive values.")
    return args

###########################

def ask (prompt) :
    '''
    Reads a response, raising QualityError on EOF or interruption.
    '''
    try :
        return input(prompt)
    except EOFError :
        raise QualityError("Standard input ended with a question pending. "
                           "Use --non-interactive with --target-crs and "
                           "--resampling without a terminal.")
    except KeyboardInterrupt :
        raise QualityError("Interrupted by the user.")

###########################

def choose (prompt, options, default) :
    '''
    Prompts for an option key; an empty response selects the default.
    '''
    print()
    for key, text in options.items() :
        print(f"  {key}: {text}" + (" [default]" if key == default else ""))
    while True :
        answer = ask(f"{prompt} [{default}]: ").strip().lower() or default
        if answer in options :
            return answer
        print(f" | Expected one of: {', '.join(options)}")

###########################

def ask_number (prompt, default=None) :
    '''
    Prompts for a finite positive number.

    An empty response returns the supplied default without checking it.
    '''
    tail = f" [{default:g}]" if default is not None else ""
    while True :
        raw = ask(f"{prompt}{tail}: ").strip()
        if not raw and default is not None :
            return default
        try :
            value = float(raw)
            if not isfinite(value) or value <= 0 :
                raise ValueError
            return value
        except ValueError :
            print(" | Enter something above zero.")

##############################################################################
########################### RASTER METADATA

def raster_spec (path) :
    '''
    Returns raster geometry, CRS and first-band properties.

    Extrema are obtained through min_max(); other statistics come from
    gdalinfo. The centre of the WGS84 footprint bounds, when available,
    is used to suggest a UTM zone.
    '''
    try :
        info = loads(shell(["gdalinfo", "-json", "-stats",
                            str(path)]).stdout)
    except JSONDecodeError :
        raise QualityError(f"Could not read gdalinfo output for {path}")

    check_elevation_band(info)
    bands = info.get("bands") or []
    if not bands :
        raise QualityError("That raster has no readable band.")
    transform = info.get("geoTransform")
    if not isinstance(transform, list) or len(transform) != 6 :
        raise QualityError("That raster has no usable geotransform.")

    band = bands[0]
    stats = band.get("metadata", {}).get("", {})
    structure = info.get("metadata", {}).get("IMAGE_STRUCTURE", {})
    wkt = (info.get("coordinateSystem", {}).get("wkt")
           or info.get("coordinateSystem", {}).get("wkt2") or "")

    code = epsg_code(wkt)

    corners = info.get("cornerCoordinates", {})
    points = [corners.get(k) for k in ("upperLeft", "lowerLeft",
                                       "upperRight", "lowerRight")]
    points = [p for p in points if isinstance(p, list) and len(p) >= 2]
    if not points :
        raise QualityError("Could not read the bounds of that raster.")
    xs = [float(p[0]) for p in points]
    ys = [float(p[1]) for p in points]

    centre = None
    extent = info.get("wgs84Extent")
    if isinstance(extent, dict) :
        try :
            ring = extent["coordinates"][0]
            lons = [float(p[0]) for p in ring]
            lats = [float(p[1]) for p in ring]
            centre = ((min(lons) + max(lons)) / 2, (min(lats) + max(lats)) / 2)
        except (TypeError, IndexError, ValueError, KeyError) :
            centre = None

    upper = wkt.upper()
    geographic = None
    if "GEOGCRS[" in upper or "GEOGCS[" in upper :
        geographic = True
    if "PROJCRS[" in upper or "PROJCS[" in upper :
        geographic = False

    def as_number (value) :
        try :
            return float(value)
        except (TypeError, ValueError) :
            return None

    low, high = min_max(path)
    return {"path" : path, "driver" : str(info.get("driverShortName", "?")),
            "width" : int(info["size"][0]), "height" : int(info["size"][1]),
            "bands" : len(bands), "dtype" : str(band.get("type", "?")),
            "wkt" : wkt, "epsg" : code,
            "pixel" : (float(transform[1]), float(transform[5])),
            "bounds" : (min(xs), min(ys), max(xs), max(ys)),
            "nodata" : as_number(band.get("noDataValue")),
            "min" : low, "max" : high,
            "mean" : as_number(stats.get("STATISTICS_MEAN")),
            "stddev" : as_number(stats.get("STATISTICS_STDDEV")),
            "compression" : structure.get("COMPRESSION"),
            "geographic" : geographic, "centre" : centre}

###########################

def show (value, digits=6) :
    '''
    Formats a number to the given precision, or marks None as unavailable.
    '''
    return "not available" if value is None else f"{value:.{digits}g}"

###########################

def print_spec (spec, title="Raster specifications") :
    '''
    Prints the properties returned by raster_spec().
    '''
    xmin, ymin, xmax, ymax = spec["bounds"]
    print(f"\n{title}")
    print("-" * len(title))
    print(f"Path:             {spec['path']}")
    print(f"Driver:           {spec['driver']}")
    print(f"Dimensions:       {spec['width']} × {spec['height']} pixels")
    print(f"Bands:            {spec['bands']}")
    print(f"Band 1 datatype:  {spec['dtype']}")
    print(f"CRS:              {spec['epsg'] or ('set, no EPSG code' if spec['wkt'] else 'none')}")
    print(f"Pixel size:       {show(abs(spec['pixel'][0]))} × "
          f"{show(abs(spec['pixel'][1]))}")
    print(f"Bounds:           xmin={show(xmin)}, ymin={show(ymin)}, "
          f"xmax={show(xmax)}, ymax={show(ymax)}")
    print(f"Nodata:           {show(spec['nodata'])}")
    print(f"Minimum:          {show(spec['min'])}")
    print(f"Maximum:          {show(spec['max'])}")
    print(f"Mean:             {show(spec['mean'])}")
    print(f"Standard dev.:    {show(spec['stddev'])}")
    print(f"Compression:      {spec['compression'] or 'none reported'}")
    if spec["centre"] is not None :
        print(f"WGS84 centre:     {spec['centre'][0]:.6f}, "
              f"{spec['centre'][1]:.6f}")

##############################################################################
########################### PROJECTION AND RESOLUTION

def utm_for (lon, lat) :
    '''
    Returns a WGS84 UTM EPSG code and zone from coordinates in degrees.

    Uses regular six-degree longitude zones and the latitude sign.
    Special zone boundaries are not handled.
    '''
    if not (-180.0 <= lon <= 180.0 and -80.0 <= lat <= 84.0) :
        raise QualityError("UTM only works between 80°S and 84°N.")
    zone = min(max(int(floor((lon + 180.0) / 6.0) + 1), 1), 60)
    return f"EPSG:{(32600 if lat >= 0 else 32700) + zone}", zone

###########################

def in_metres (spec) :
    '''
    Looks for metre units in the final portion of a projected CRS WKT.

    Restricting the search avoids matching the ellipsoid's length unit.
    This is a text check, not a complete WKT parser.
    '''
    if spec["geographic"] is not False :
        return False
    upper = spec["wkt"].upper()
    cut = max(upper.rfind("CS[CARTESIAN"), upper.rfind("PARAMETER["))
    tail = upper[cut:] if cut >= 0 else upper
    return '"METRE"' in tail or '"METER"' in tail

###########################

def default_crs (spec) :
    '''
    Keeps a CRS recognised as metric, or suggests WGS84 UTM.

    The UTM choice uses the centre stored by raster_spec(). It requires
    a usable WGS84 footprint. Selecting a metric CRS does not convert
    elevation units.
    '''
    if in_metres(spec) :
        return spec["epsg"] or spec["wkt"]
    if spec["centre"] is None :
        raise QualityError("This raster is not projected in metres and GDAL "
                           "gave no WGS84 footprint, so no UTM zone can be "
                           "worked out. Give --target-crs.")
    return utm_for(*spec["centre"])[0]

###########################

def defaults_text (spec, crs=None, resolution=None) :
    '''
    Returns the target CRS and pixel-size summary for the defaults prompt.
    '''
    target = crs or default_crs(spec)
    if resolution :
        grid = f"{show(resolution[0])} × {show(resolution[1])} in target units"
    elif in_metres(spec) :
        xres, yres = (show(abs(value)) for value in spec["pixel"])
        grid = f"{xres} × {yres} in target units"
    else :
        grid = "pixel size worked out by gdalwarp"
    return f"{target}, {grid}, hidden nodata folded in"

###########################

def choose_crs (spec) :
    '''
    Prompts to retain the source CRS, use UTM or enter a CRS.
    '''
    default = "keep" if spec["wkt"] and spec["geographic"] is False else "utm"
    answer = choose("Target CRS",
                    {"keep"   : "Leave it in the projection it is in.",
                     "utm"    : "Use the UTM zone it falls in.",
                     "custom" : "Type one, e.g. EPSG:2100."}, default)

    if answer == "keep" :
        if not spec["wkt"] :
            raise QualityError("That raster has no projection to keep.")
        return spec["epsg"] or spec["wkt"]

    if answer == "utm" :
        if spec["centre"] is None :
            raise QualityError("GDAL gave no WGS84 footprint, so no UTM zone "
                               "can be worked out.")
        lon, lat = spec["centre"]
        crs, zone = utm_for(lon, lat)
        side = "northern" if lat >= 0 else "southern"
        print(f"\nThat is UTM zone {zone}, {side} hemisphere: {crs}")
        if ask("Use it? [Y/n]: ").strip().lower() in ("", "y", "yes") :
            return crs

    typed = ask("Target CRS, e.g. EPSG:2154: ").strip()
    if not typed :
        raise QualityError("No target CRS given.")
    return typed

###########################

def choose_resolution (spec) :
    '''
    Returns requested pixel dimensions, or None for automatic resolution.

    The source option reuses the numeric dimensions without converting
    their units. Custom dimensions are interpreted in target CRS units.
    '''
    answer = choose("Output resolution",
                    {"auto"   : "Let gdalwarp work one out.",
                     "source" : "Reuse the numbers the source has.",
                     "custom" : "Type a pixel size."}, "auto")
    if answer == "auto" :
        return None
    if answer == "source" :
        return abs(spec["pixel"][0]), abs(spec["pixel"][1])
    xres = ask_number("Pixel width")
    return xres, ask_number("Pixel height", xres)

###########################

def same_crs (spec, crs) :
    '''
    Matches the requested CRS against the source EPSG code or WKT.

    Other representations are treated as different, even if equivalent.
    '''
    wanted = crs.strip()
    if spec["epsg"] and wanted.upper() == spec["epsg"].upper() :
        return True
    return bool(spec["wkt"]) and wanted == spec["wkt"]

###########################

def same_grid (spec, resolution) :
    '''
    Compares pixel dimensions with a relative tolerance of 1e-9.

    None accepts the source dimensions. Origin, extent and rotation are
    not compared.
    '''
    if resolution is None :
        return True
    xres, yres = abs(spec["pixel"][0]), abs(spec["pixel"][1])
    return (abs(abs(resolution[0]) - xres) <= 1e-9 * xres
            and abs(abs(resolution[1]) - yres) <= 1e-9 * yres)

###########################

def setting (options, name) :
    '''
    Returns a creation-option value, or None if absent.

    Digit-only values become integers; other values remain strings.
    '''
    for value in options :
        if value.startswith(f"{name}=") :
            found = value.split("=", 1)[1]
            return int(found) if found.isdigit() else found
    return None

###########################

def fill_value (spec) :
    '''
    Selects destination nodata from the candidates for the source type.

    Returns the first candidate outside the measured range, or None if
    none qualifies. If either bound is unavailable, the first candidate
    is accepted.
    '''
    dtype = spec["dtype"].lower()
    if dtype.startswith("float") :
        candidates = SENTINELS["float"]
    else :
        candidates = SENTINELS.get(dtype, [0.0, 65535.0])

    for candidate in candidates :
        inside = (spec["min"] is not None and spec["max"] is not None
                  and spec["min"] <= candidate <= spec["max"])
        if not inside :
            return candidate
    return None

##############################################################################
########################### MAIN

def main () :
    '''
    Prepares one DEM and records the processing parameters.

    Runs the requested audit and reclassification, then translates or
    warps the result. Checks output properties before moving the raster
    to its destination and updating the provenance record.
    '''
    args = read_arguments()
    if args.no_compress :
        drop_compression()
    version = need_gdal("gdalinfo", "gdalwarp", "gdal_translate", "gdal")

    dem = args.input.expanduser().resolve()
    if not dem.is_file() :
        raise QualityError(f"Input raster does not exist: {dem}")

    spec = raster_spec(dem)
    if spec["bands"] != 1 :
        raise QualityError(
            "Preparation requires a single elevation band. Extract it to "
            "a distinct raster first to preserve each band's nodata meaning."
        )
    print_spec(spec, "Input specifications")

    defaults = args.non_interactive
    if not args.non_interactive and not args.ask_all :
        defaults = ask_defaults(defaults_text(
            spec, args.target_crs, args.resolution
        ))

    target = (args.output.expanduser().resolve() if args.output
              else dem.with_name(f"{dem.stem}_prepared{dem.suffix}"))
    provenance = (args.provenance.expanduser().resolve() if args.provenance
                  else target.with_name(f"{target.stem}_demistify.json"))
    check_paths([dem], [target], args.overwrite, provenance)

    with ExitStack() as resources :
      # Audit before resampling can spread candidate nodata values.
        reading = dem
        report = None
        if not args.no_preflight :
            audit_dir = Path(resources.enter_context(
                TemporaryDirectory(prefix="demprepare.audit.")
            ))
            print()
            step("Looking for hidden nodata markers")
            reading, report = preflight(dem, args.clean, audit_dir,
                                        flat=not args.no_flat)
            print(report_text(report))
            if report["markers"] :
                if args.clean :
                    print("\nThey are folded into the declared nodata as the "
                          "output is written. The output is clean, the DEM is "
                          "untouched.")
                else :
                    print("\n--no-clean was given, so they will be carried "
                          "through as elevations.", file=stderr)
        elif args.clean :
            print("\nWarning: --no-preflight skips the audit, so nothing can be "
                  "cleaned.", file=stderr)

        if defaults :
            crs = args.target_crs or default_crs(spec)
            if args.resolution :
                resolution = tuple(args.resolution)
            elif in_metres(spec) :
                resolution = (abs(spec["pixel"][0]), abs(spec["pixel"][1]))
            else :
              # Without metric source dimensions, let GDAL choose the size.
                resolution = None
            resampling = args.resampling or "bilinear"
        else :
            crs = args.target_crs or choose_crs(spec)
            resolution = (tuple(args.resolution) if args.resolution
                          else choose_resolution(spec))
            resampling = args.resampling or choose("Resampling", RESAMPLING,
                                                   "bilinear")

      # Translation avoids resampling when the CRS and pixel-size checks pass.
        warping = not (same_crs(spec, crs) and same_grid(spec, resolution))
        if not warping :
            resampling = None

        target.parent.mkdir(parents=True, exist_ok=True)
        workdir = Path(resources.enter_context(
            TemporaryDirectory(prefix=".demistify.prepare.", dir=target.parent)
        ))
        temp = workdir / "prepared.tif"
        reading = metadata_vrt(reading, workdir / "source.vrt")

      # Reclassification may use a detected marker when none was declared.
        nodata = spec["nodata"]
        if args.clean and report is not None and report["markers"] :
            nodata = report["nodata"] if report["nodata"] is not None \
                     else report["markers"][0]["value"]

        storage = elevation_co(spec["dtype"])

        if warping :
            command = ["gdalwarp", "-overwrite", "-of", "GTiff", "-t_srs", crs,
                       "-r", resampling, "-multi", "-wo", "NUM_THREADS=ALL_CPUS",
                       *storage]
            if resolution is not None :
                command += ["-tr", str(resolution[0]), str(resolution[1])]

            if nodata is not None :
                command += ["-srcnodata", str(nodata), "-dstnodata", str(nodata)]
            else :
              # Destination fill must not exclude valid source elevations.
                nodata = fill_value(spec)
                if nodata is None :
                    raise QualityError(
                        "Reprojection needs a distinct nodata value, but all "
                        "candidates lie in the valid range. Prepare a separate "
                        "raster with a suitable datatype and declared nodata."
                    )
                else :
                    command += ["-dstnodata", str(nodata)]
                    print(f"\nNote: no nodata declared, so the corners will be "
                          f"set to {nodata:g} and marked as nodata.", file=stderr)
        else :
          # Translation preserves the grid; reclassification still applies.
            command = ["gdal_translate", "-of", "GTiff", *storage]
            if nodata is not None :
                command += ["-a_nodata", str(nodata)]

        command += [str(reading), str(temp)]
        print()
        step("Reprojecting" if warping
             else f"Already in {crs}, copying without resampling")
        print(" ".join(command[:6]) + " ...")

        shell(command, capture=False)

        made = raster_spec(temp)
        if made["width"] <= 0 or made["height"] <= 0 :
            raise QualityError("The output came out with no size.")
        if not made["wkt"] :
            raise QualityError("The output came out with no projection.")
        if nodata is not None and made["nodata"] is None :
            raise QualityError("The output lost its nodata declaration.")
        if crs.upper().startswith("EPSG:") and made["epsg"] :
            if made["epsg"].upper() != crs.upper() :
                raise QualityError(f"The output is in {made['epsg']} and not "
                                   f"the {crs} that was asked for.")

        install(temp, target, args.overwrite)

        final = {**made, "path": target}
        merge_provenance(provenance, "prepare", {
            "created_utc" : datetime.now(timezone.utc).isoformat(),
            "software" : {"program" : "dem_prepare.py", "gdal" : version},
            "input" : {"path" : str(dem),
                       "driver" : spec["driver"],
                       "dimensions" : [spec["width"], spec["height"]],
                       "datatype" : spec["dtype"], "crs" : spec["epsg"],
                       "pixel_size" : list(spec["pixel"]),
                       "bounds" : list(spec["bounds"]),
                       "nodata" : spec["nodata"], "minimum" : spec["min"],
                       "maximum" : spec["max"], "mean" : spec["mean"]},
            "reprojection" : {"target_crs" : crs, "reprojected" : warping,
                              "resampling" : resampling,
                              "resolution" : list(resolution) if resolution
                                             else None,
                              "compression" : setting(storage, "COMPRESS"),
                              "predictor" : setting(storage, "PREDICTOR")},
            "cleaning" : {"cleaned" : bool(args.clean and report
                                           and report["markers"]),
                          "hidden_nodata" : report["markers"] if report else [],
                          "canonical_nodata" : nodata},
            "output" : {"path" : str(target),
                        "dimensions" : [final["width"], final["height"]],
                        "datatype" : final["dtype"], "crs" : final["epsg"],
                        "pixel_size" : list(final["pixel"]),
                        "bounds" : list(final["bounds"]),
                        "nodata" : final["nodata"]},
            "command" : command})

        print_spec(final, "Output specifications")
        print()
        step(f"Output written to:     {target}")
        more(f"Provenance written to: {provenance}")


##############################################################################

if __name__ == "__main__" :
    try :
        main()
    except QualityError as err :
        print(f"Error: {err}", file=stderr)
        sysexit(1)
    except KeyboardInterrupt :
        print("\nInterrupted by the user.", file=stderr)
        sysexit(130)
        