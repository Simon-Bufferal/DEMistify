#!/usr/bin/env python3
# -*- coding: utf-8 -*-
# ========================================================================= #
# Executable dem_derivatives - version 3.0 - 26/11/27 - Python 3.12+        #
# CONTACT: Simon Bufféral - simon.bufferal@ens.fr                           #
# -> Computes hillshade, slope and roughness from one DEM band.             #
#                                                                           #
# USAGE: $ python3 dem_derivatives.py DEM.tif [DIR] [options]               #
#                                                                           #
# REQUIREMENTS: GDAL 3.12+ command-line tools on PATH.                      #
#     Python uses the standard library and python_modules/raster.py.        #
#                                                                           #
# INPUT:                                                                    #
#     --band N               Elevation band, default 1.                     #
#     --preflight            Audit band 1 for undeclared nodata candidates. #
#     --strict-nodata        Audit band 1 and mask detected candidates.     #
#                                                                           #
# DERIVATIVES:                                                              #
#     --ops LIST             1 hillshade, 2 slope, 3 roughness.             #
#     --azimuth DEG          Light direction, default 315.                  #
#     --altitude DEG         Light height above the horizon, default 45.    #
#     --z-factor FACTOR      Hillshade vertical exaggeration, default 1.    #
#     --scale RATIO          Horizontal units per vertical unit for         #
#                            hillshade and slope.                           #
#     --compute-edges        Estimate at edges and near nodata (default).   #
#     --no-compute-edges     Disable those estimates.                       #
#     --roughness-quantile Q                                                #
#                            Saturation quantile, default 0.99995.          #
#     --roughness-threshold N                                               #
#                            Set saturation in source elevation units.      #
#                                                                           #
# OUTPUT:                                                                   #
#     DIR defaults to the input directory.                                  #
#     --prefix TEXT          Output prefix, default the DEM stem.           #
#     <prefix>_hillshade.tif, <prefix>_slope.tif, <prefix>_roughness.tif    #
#     Byte rasters for selected operations, with 0 reserved for nodata.     #
#     --keep-float           Also keep selected slope and roughness as      #
#                            <prefix>_slope_float.tif or                    #
#                            <prefix>_roughness_float.tif.                  #
#     --provenance PATH      Defaults to DIR/<prefix>_demistify.json.       #
#                                                                           #
# OPTIONS:                                                                  #
#     --non-interactive      Use supplied options and defaults.             #
#     --ask-all              Skip the initial offer to use defaults.        #
#     --no-compress          Write uncompressed rasters.                    #
#     --overwrite            Allow replacement of existing outputs.         #
#     --no-overwrite         Refuse replacement (default).                  #
#                                                                           #
# EXAMPLES: $ python3 dem_derivatives.py DEM.tif --non-interactive          #
#           $ python3 dem_derivatives.py DEM.tif --non-interactive \        #
#                 --ops 1,3 --azimuth 45 --roughness-threshold 50           #
# ========================================================================= #
#
# Slope and roughness start as Float32 rasters. The Byte lookup tables
# darken steeper slopes and rougher terrain:
#
#   slope       DN = 255 - 2.8 * slope_in_degrees
#   roughness   DN = 255 - sqrt(roughness * 254^2 / THRESHOLD)
#
# The slope ramp spans DN 3-255. The roughness ramp spans DN 1-255 and
# saturates at THRESHOLD. GDAL interpolates between the roughness
# breakpoints. Quantisation and saturation limit what can be recovered
# from the Byte rasters.

########################### IMPORTS

from argparse import ArgumentParser
from contextlib import ExitStack
from datetime import datetime, timezone
from math import isclose, isfinite
from pathlib import Path
from sys import stderr, exit as sysexit
from tempfile import TemporaryDirectory

if __package__:
    from .python_modules.raster import (
        BYTE_CO,
        FLOAT_CO,
        QualityError,
        ask_defaults,
        check_elevation_band,
        check_paths,
        display_command,
        drop_compression,
        epsg_code,
        install,
        lut_to_byte,
        merge_provenance,
        more,
        need_gdal,
        preflight,
        quantile,
        raster_info,
        report_text,
        shell,
        step,
    )
else:
    from python_modules.raster import (
        BYTE_CO,
        FLOAT_CO,
        QualityError,
        ask_defaults,
        check_elevation_band,
        check_paths,
        display_command,
        drop_compression,
        epsg_code,
        install,
        lut_to_byte,
        merge_provenance,
        more,
        need_gdal,
        preflight,
        quantile,
        raster_info,
        report_text,
        shell,
        step,
    )

##############################################################################
########################### SETTINGS

# Reserve DN 0 for nodata.
SHIFT = 1
LEVELS = 254
TOP = LEVELS + SHIFT

# Flat terrain is bright; a vertical slope maps to DN 3.
SLOPE_GAIN = 2.8

DEFAULT_QUANTILE = 0.99995

# Nodata value written by gdaldem for slope and roughness.
GDALDEM_NODATA = -9999.0

# Menu keys double as operation selectors.
OPERATIONS = {"1" : "hillshade", "2" : "slope", "3" : "roughness"}

##############################################################################
########################### STDIN

def read_arguments () :
    '''
    Parses command-line options for the derivatives and their outputs.
    '''
    parser = ArgumentParser(description="Hillshade, slope and roughness.")
    parser.add_argument("input", type=Path)
    parser.add_argument("output_dir", type=Path, nargs="?")
    parser.add_argument("--prefix")
    parser.add_argument("--non-interactive", action="store_true")
    parser.add_argument("--no-compress", action="store_true")

    keep = parser.add_mutually_exclusive_group()
    keep.add_argument("--overwrite", dest="overwrite", action="store_true")
    keep.add_argument("--no-overwrite", dest="overwrite", action="store_false")
    parser.set_defaults(overwrite=False)

    parser.add_argument("--band", type=int, default=1)
    parser.add_argument("--azimuth", type=float, default=315.0)
    parser.add_argument("--altitude", type=float, default=45.0)
    parser.add_argument("--z-factor", type=float, default=1.0)
    parser.add_argument("--scale", type=float)

    edges = parser.add_mutually_exclusive_group()
    edges.add_argument("--compute-edges", dest="edges", action="store_true")
    edges.add_argument("--no-compute-edges", dest="edges", action="store_false")
    parser.set_defaults(edges=True)

    parser.add_argument("--ops")
    parser.add_argument("--roughness-quantile", type=float,
                        default=DEFAULT_QUANTILE)
    parser.add_argument("--roughness-threshold", type=float)
    parser.add_argument("--keep-float", action="store_true")
    parser.add_argument("--preflight", action="store_true")
    parser.add_argument("--strict-nodata", action="store_true")
    parser.add_argument("--ask-all", action="store_true")
    parser.add_argument("--provenance", type=Path)
    return parser.parse_args()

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

def ask_number (prompt, default, low=None, high=None, positive=False) :
    '''
    Prompts for a finite number within the requested bounds.

    An empty response returns the supplied default.
    '''
    while True :
        raw = ask(f" | {prompt} [{default:g}]: ").strip()
        if not raw :
            return default
        try :
            value = float(raw)
        except ValueError :
            print(" | Enter a number.")
            continue
        if not isfinite(value) :
            print(" | Enter a finite number.")
        elif positive and value <= 0 :
            print(" | Enter something above zero.")
        elif low is not None and value < low :
            print(f" | Enter {low:g} or more.")
        elif high is not None and value > high :
            print(f" | Enter {high:g} or less.")
        else :
            return value

###########################

def parse_operations (text) :
    '''
    Returns the selected derivatives in processing order.

    Accepts operation numbers or names and discards duplicate selections.
    '''
    chosen = []
    for token in text.replace(",", " ").split() :
        key = token.strip().lower()
        name = OPERATIONS.get(key, key if key in OPERATIONS.values() else None)
        if name is None :
            raise QualityError(f"No such operation '{token}'. Pick from "
                               + ", ".join(f"{k}={v}"
                                           for k, v in OPERATIONS.items()))
        if name not in chosen :
            chosen.append(name)
    if not chosen :
        raise QualityError("Nothing selected.")
    return [name for name in OPERATIONS.values() if name in chosen]

###########################

def ask_operations () :
    '''
    Prompts for derivatives, with all three selected by default.
    '''
    print("\nDerivatives")
    for key, name in OPERATIONS.items() :
        print(f"  {key}: {name}")
    while True :
        raw = ask(" | Which ones, comma separated [all]: ").strip()
        if not raw or raw.lower() == "all" :
            return list(OPERATIONS.values())
        try :
            return parse_operations(raw)
        except QualityError as err :
            print(f" | {err}")

###########################

def ask_settings (bands) :
    '''
    Prompts for the elevation band and hillshade settings.

    Returns band 1 for a single-band DEM. The scale also applies to slope.
    '''
    band = 1
    if bands > 1 :
        print("\nElevation band")
        band = int(ask_number("Which band", 1, 1, bands))

    print("\nHillshade light")
    azimuth = ask_number("Azimuth, degrees clockwise from north", 315.0, 0, 360)
    altitude = ask_number("Height above the horizon, degrees", 45.0, 0, 90)
    z_factor = ask_number("Vertical exaggeration", 1.0, positive=True)

    print("\nUnits")
    print("  GDAL 3.11 and later work out the horizontal to vertical ratio on")
    print("  their own. Give one only if the elevations are not in the same")
    print("  unit as the coordinates.")
    scale = None
    if ask("- | Set the ratio by hand [y/N]: ").strip().lower() in ("y", "yes") :
        scale = ask_number("Horizontal units per vertical unit", 1.0,
                           positive=True)

    return {"band" : band, "azimuth" : azimuth, "altitude" : altitude,
            "z_factor" : z_factor, "scale" : scale}

##############################################################################
########################### RASTER METADATA

def raster_spec (path, band=1, *, info=None) :
    '''
    Returns grid and CRS metadata and the selected band's properties.

    Pass info to reuse an existing gdalinfo result.
    '''
    if info is None :
        info = raster_info(path)

    bands = info.get("bands") or []
    if not bands :
        raise QualityError(f"No readable band in {path}")
    transform = info.get("geoTransform")
    if not isinstance(transform, list) or len(transform) != 6 :
        raise QualityError(f"{path} has no usable geotransform.")

    crs = info.get("coordinateSystem", {})
    wkt = crs.get("wkt") or crs.get("wkt2") or ""

    if not 1 <= band <= len(bands) :
        raise QualityError(f"Band must be between 1 and {len(bands)}")
    selected = bands[band - 1]
    nodata = selected.get("noDataValue")
    return {"path" : path, "width" : int(info["size"][0]),
            "height" : int(info["size"][1]), "bands" : len(bands),
            "dtype" : str(selected.get("type", "?")), "wkt" : wkt,
            "epsg" : epsg_code(wkt),
            "transform" : [float(v) for v in transform],
            "nodata" : float(nodata) if nodata is not None else None}

###########################

def check_output (path, source, byte=True) :
    '''
    Checks the derivative's dimensions, grid and CRS against the input.

    Requires Byte if byte is true. Returns the output metadata.
    '''
    if not path.exists() :
        raise QualityError(f"Nothing was written for {path.name}")
    if path.stat().st_size == 0 :
        raise QualityError(f"{path.name} came out empty")

    made = raster_spec(path)
    if (made["width"], made["height"]) != (source["width"], source["height"]) :
        raise QualityError(f"{path.name} is {made['width']}x{made['height']} "
                           f"and not {source['width']}x{source['height']}")
    if not all(isclose(a, b, rel_tol=1e-10, abs_tol=1e-10)
               for a, b in zip(made["transform"], source["transform"])) :
        raise QualityError(f"{path.name} does not sit on the same grid.")
    if bool(made["wkt"]) != bool(source["wkt"]) :
        raise QualityError(f"{path.name} lost or gained a projection.")
    if made["wkt"] and source["wkt"] and made["wkt"] != source["wkt"] :
        if not (made["epsg"] and made["epsg"] == source["epsg"]) :
            raise QualityError(f"{path.name} is not in the same projection.")
    if byte and made["dtype"].lower() != "byte" :
        raise QualityError(f"{path.name} should be Byte and is "
                           f"{made['dtype']}")
    return made

##############################################################################
########################### BYTE MAPPINGS

def slope_lut () :
    '''
    Returns the lookup table mapping 0 to 90 degrees onto DN 255 to 3.
    '''
    return f"0:{TOP},90:{TOP - int(round(SLOPE_GAIN * 90))}"

###########################

def roughness_lut (threshold) :
    '''
    Returns the lookup table for the square-root roughness ramp.

    Inverting the ramp gives a roughness breakpoint for each valid code.
    The threshold maps to DN 1, leaving DN 0 for nodata.
    '''
    if threshold <= 0 :
        raise QualityError("The roughness threshold must be above zero.")
    points = []
    for level in range(TOP, SHIFT - 1, -1) :
        points.append(f"{threshold * ((TOP - level) / LEVELS) ** 2!r}:{level}")
    return ",".join(points)

##############################################################################
########################### DERIVATIVE GENERATION

def gdaldem_command (kind, source, target, settings, extra=()) :
    '''
    Builds a gdaldem command for one derivative.
    '''
    command = ["gdaldem", kind, str(source), str(target),
               "-b", str(settings["band"])]
    if settings["edges"] :
        command.append("-compute_edges")
    command += list(extra)
    if settings["scale"] is not None and kind in ("slope", "hillshade") :
        command += ["-s", str(settings["scale"])]
  # Use the shared options so --no-compress also reaches temporary rasters.
    return command + list(BYTE_CO if kind == "hillshade" else FLOAT_CO)

###########################

def run_loud (command) :
    '''
    Runs a command with progress output visible.
    '''
    shell(command, capture=False)

##############################################################################
########################### MAIN

def main () :
    '''
    Computes the selected derivatives and records their settings.

    If requested, the nodata audit runs before derivative calculation.
    The output grid is checked before each raster is installed.
    '''
    args = read_arguments()
    if args.no_compress :
        drop_compression()
    version = need_gdal("gdalinfo", "gdaldem", "gdal_translate", "gdal")

    dem = args.input.expanduser().resolve()
    if not dem.is_file() :
        raise QualityError(f"Input raster does not exist: {dem}")
    outdir = (args.output_dir.expanduser().resolve() if args.output_dir
              else dem.parent)

    info = raster_info(dem)
    check_elevation_band(info, args.band)
    source = raster_spec(dem, args.band, info=info)
    if source["transform"][2] != 0 or source["transform"][4] != 0 :
        raise QualityError("Rotated grids must first be explicitly warped "
                           "to a north-up grid. GDAL terrain derivatives "
                           "may otherwise change their geometry.")
    print("Input raster")
    print("------------")
    print(f"Path:        {source['path']}")
    print(f"Dimensions:  {source['width']} × {source['height']}")
    print(f"Bands:       {source['bands']}")
    print(f"Datatype:    {source['dtype']}")
    print(f"CRS:         {source['epsg'] or ('set' if source['wkt'] else 'none')}")
    print(f"Pixel size:  {abs(source['transform'][1]):g} × "
          f"{abs(source['transform'][5]):g}")
    print(f"Nodata:      {source['nodata'] if source['nodata'] is not None else 'none'}")

    if not args.non_interactive and not args.ask_all :
        args.non_interactive = ask_defaults("hillshade, slope and roughness "
                                            f"from band {args.band}")

    if args.ops :
        operations = parse_operations(args.ops)
    elif args.non_interactive :
        operations = list(OPERATIONS.values())
    else :
        operations = ask_operations()

    if args.non_interactive :
        if not 1 <= args.band <= source["bands"] :
            raise QualityError(f"--band must sit between 1 and {source['bands']}")
        settings = {"band" : args.band, "azimuth" : args.azimuth,
                    "altitude" : args.altitude, "z_factor" : args.z_factor,
                    "scale" : args.scale}
    else :
        settings = ask_settings(source["bands"])
    if settings["band"] != args.band :
        check_elevation_band(info, settings["band"])
        source = raster_spec(dem, settings["band"], info=info)
    settings["edges"] = args.edges

    with ExitStack() as resources :
        reading = dem
        report = None
        if args.preflight or args.strict_nodata :
            audit_dir = Path(resources.enter_context(
                TemporaryDirectory(prefix="demderiv.audit.")
            ))
            print("\nLooking for hidden nodata markers")
            reading, report = preflight(dem, args.strict_nodata, audit_dir,
                                        settings["band"])
            print(report_text(report))
            if report["markers"] :
                if args.strict_nodata :
                    print("\nThese are masked through a virtual dataset for this "
                          "run. The DEM itself is left alone.")
                    settings = {**settings, "band" : 1}
                else :
                    print("\nThey will be read as elevations. Run again with "
                          "--strict-nodata to mask them.", file=stderr)

        outdir.mkdir(parents=True, exist_ok=True)
        prefix = args.prefix or dem.stem
        if not prefix or prefix in (".", "..") or Path(prefix).name != prefix :
            raise QualityError("That output prefix will not do.")

        targets = {name : outdir / f"{prefix}_{name}.tif" for name in operations}
        for path in targets.values() :
            if path == dem :
                raise QualityError(f"An output would overwrite the DEM: {path}")
            if path.exists() and not args.overwrite :
                raise QualityError(f"Output already exists: {path}\nChoose another "
                                   "prefix or directory, or use --overwrite.")

        provenance = (args.provenance.expanduser().resolve() if args.provenance
                      else outdir / f"{prefix}_demistify.json")

        float_targets = {name : outdir / f"{prefix}_{name}_float.tif"
                         for name in ("slope", "roughness")
                         if args.keep_float and name in operations}
        check_paths([dem], [*targets.values(), *float_targets.values()],
                    args.overwrite, provenance)
        workdir = Path(resources.enter_context(
            TemporaryDirectory(prefix=".demistify.derivatives.", dir=outdir)
        ))
        staged = {name : workdir / f"{name}_byte.tif" for name in operations}
        floats = {name : workdir / f"{name}.tif"
                  for name in ("slope", "roughness") if name in operations}

        made = {}
        threshold = None
        if "hillshade" in operations :
            print()
            step("Calculating hillshade")
            command = gdaldem_command(
                "hillshade", reading, staged["hillshade"], settings,
                ["-az", str(settings["azimuth"]),
                 "-alt", str(settings["altitude"]),
                 "-z", str(settings["z_factor"])])
            print(display_command(command, outdir))
            run_loud(command)
            made["hillshade"] = check_output(staged["hillshade"], source)

        if "slope" in operations :
            print()
            step("Calculating slope")
            command = gdaldem_command("slope", reading, floats["slope"],
                                      settings, ["-alg", "Horn"])
            print(display_command(command, outdir))
            run_loud(command)
            more(f"Mapping slope to Byte: DN = {TOP} - {SLOPE_GAIN} × "
                 "slope°")
            lut_to_byte(floats["slope"], staged["slope"], slope_lut(),
                        GDALDEM_NODATA, 0.0, workdir, "slope_byte")
            made["slope"] = check_output(staged["slope"], source)

        if "roughness" in operations :
            print()
            step("Calculating roughness")
            command = gdaldem_command("roughness", reading,
                                      floats["roughness"], settings)
            print(display_command(command, outdir))
            run_loud(command)

            if args.roughness_threshold is not None :
                threshold = args.roughness_threshold
                more(f"Roughness threshold: {threshold:g} (given)")
            else :
                more("Measuring the roughness threshold at quantile "
                     f"{args.roughness_quantile}")
                threshold = quantile(floats["roughness"],
                                     args.roughness_quantile,
                                     GDALDEM_NODATA, workdir)
                more(f"Roughness threshold: {threshold:.4g}")

            more(f"Mapping roughness to Byte: DN = {TOP} - "
                 f"sqrt(roughness × {LEVELS}² / {threshold:.4g})")
            lut_to_byte(floats["roughness"], staged["roughness"],
                        roughness_lut(threshold), GDALDEM_NODATA, 0.0,
                        workdir, "roughness_byte")
            made["roughness"] = check_output(staged["roughness"], source)

        for name in float_targets :
            check_output(floats[name], source, byte=False)
        for name, temp in staged.items() :
            install(temp, targets[name], args.overwrite)
        for name, target in float_targets.items() :
            install(floats[name], target, args.overwrite)
            print(f"Kept the Float32 {name}: {target.name}")

        merge_provenance(provenance, "derivatives", {
            "created_utc" : datetime.now(timezone.utc).isoformat(),
            "software" : {"program" : "dem_derivatives.py", "gdal" : version},
            "input" : {"path" : str(dem),
                       "dimensions" : [source["width"], source["height"]],
                       "band" : settings["band"], "crs" : source["epsg"],
                       "nodata" : source["nodata"]},
            "operations" : operations,
            "hillshade" : {"azimuth" : settings["azimuth"],
                           "altitude" : settings["altitude"],
                           "z_factor" : settings["z_factor"],
                           "scale" : settings["scale"]},
            "slope" : {"units" : "degrees", "algorithm" : "Horn",
                       "byte_transform" : f"DN = {TOP} - {SLOPE_GAIN} "
                                          "* slope_degrees",
                       "byte_nodata" : 0},
            "roughness" : {"threshold" : threshold,
                           "threshold_from" : "given"
                           if args.roughness_threshold is not None
                           else f"quantile {args.roughness_quantile}",
                           "byte_transform" : f"DN = {TOP} - sqrt(roughness * "
                                              f"{LEVELS}^2 / THRESHOLD)",
                           "byte_nodata" : 0},
            "compute_edges" : settings["edges"],
            "outputs" : {name : {"path" : str(targets[name]),
                                 "datatype" : made[name]["dtype"],
                                 "nodata" : made[name]["nodata"]}
                         for name in made}})

        print("\nCreated outputs")
        print("---------------")
        for name in operations :
            print(f"{name:12s} {targets[name]}")
        print(f"{'provenance':12s} {provenance}")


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
        