#!/usr/bin/env python3
# -*- coding: utf-8 -*-
# ========================================================================= #
# Executable dem_blend - version 3.0 - 26/11/27 - Python 3.12+              #
# CONTACT: Simon Bufféral - simon.bufferal@ens.fr                           #
# -> Blends hillshade, slope and roughness into a Byte image.               #
#                                                                           #
# USAGE: $ python3 dem_blend.py DEM.tif [options]                           #
#                                                                           #
# REQUIREMENTS: GDAL 3.12+ command-line tools on PATH.                      #
#     Python uses the standard library and python_modules/raster.py.        #
#                                                                           #
# INPUT: DEM.tif gives the grid and filename stem.                          #
#     The script looks beside it for <stem>_hillshade.tif,                  #
#     <stem>_slope.tif and <stem>_roughness.tif.                            #
#     Each derivative must match the DEM grid and CRS and have              #
#     a first band of type Byte with nodata 0.                              #
#                                                                           #
# OPTIONS:                                                                  #
#     -w, --weights H S R  Hillshade, slope, roughness. Default: 1 1 1.     #
#     --output PATH       Set the output GeoTIFF path.                      #
#     --provenance PATH   Set the JSON processing record path.              #
#     -y, --non-interactive                                                 #
#                         Use the supplied weights or the defaults.         #
#     --ask-all           Skip the initial offer to use defaults.           #
#     --no-compress       Write the output without compression.             #
#     --overwrite         Allow replacement of an existing output.          #
#     --no-overwrite      Refuse replacement (default).                     #
#                                                                           #
# OUTPUT: <stem>_beautiful.tif, Byte, with 0 reserved for nodata.           #
#     Settings are stored under beautiful in <stem>_demistify.json.         #
#     Both paths default to the DEM directory.                              #
#                                                                           #
# EXAMPLES: $ python3 dem_blend.py DEM.tif -y                               #
#           $ python3 dem_blend.py DEM.tif -y -w 2 1 0.5                    #
# ========================================================================= #
#
# The weighted sum uses cells valid in all three derivatives, even
# when a layer has zero weight. The stretch maps the minimum and
# maximum valid sums to DN 1 and 255.

########################### IMPORTS

from argparse import ArgumentParser
from datetime import datetime, timezone
from pathlib import Path
from math import isfinite
from tempfile import TemporaryDirectory
from sys import stderr, exit as sysexit
from xml.etree.ElementTree import parse as readxml, SubElement

if __package__:
    from .python_modules.raster import (
        QualityError,
        ask_defaults,
        check_paths,
        display_command,
        drop_compression,
        install,
        lut_to_byte,
        merge_provenance,
        min_max,
        more,
        need_gdal,
        shell,
        step,
        validate_raster,
    )
else:
    from python_modules.raster import (
        QualityError,
        ask_defaults,
        check_paths,
        display_command,
        drop_compression,
        install,
        lut_to_byte,
        merge_provenance,
        min_max,
        more,
        need_gdal,
        shell,
        step,
        validate_raster,
    )

##############################################################################
########################### SETTINGS

# Derivatives in the same order as the weight arguments.
LAYERS = ("hillshade", "slope", "roughness")

##############################################################################
########################### STDIN

def read_arguments () :
    '''
    Parses the input path, blend weights and output options.
    '''
    parser = ArgumentParser(description="Blend the terrain derivatives.")
    parser.add_argument("input", type=Path)
    parser.add_argument("-w", "--weights", type=float, nargs=3,
                        metavar=("HILLSHADE", "SLOPE", "ROUGHNESS"))
    parser.add_argument("--output", type=Path)
    parser.add_argument("-y", "--non-interactive", action="store_true")
    parser.add_argument("--no-compress", action="store_true")
    parser.add_argument("--ask-all", action="store_true")

    keep = parser.add_mutually_exclusive_group()
    keep.add_argument("--overwrite", dest="overwrite", action="store_true")
    keep.add_argument("--no-overwrite", dest="overwrite", action="store_false")
    parser.set_defaults(overwrite=False)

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
                           "Use -y without a terminal.")
    except KeyboardInterrupt :
        raise QualityError("Interrupted by the user.")

###########################

def ask_weights (default) :
    '''
    Prompts for one weight per derivative, in LAYERS order.

    Accepts commas or spaces between values. An empty reply keeps the
    default weights.
    '''
    shown = " ".join(f"{w:g}" for w in default)
    while True :
        raw = ask(f" | Weights for {', '.join(LAYERS)} [{shown}]: ").strip()
        if not raw :
            return default
        parts = raw.replace(",", " ").split()
        if len(parts) != len(LAYERS) :
            print(f" | Enter {len(LAYERS)} numbers, or nothing for {shown}.")
            continue
        try :
            weights = [float(p) for p in parts]
        except ValueError :
            print(" | Numbers only.")
            continue
        try :
            check_weights(weights)
        except QualityError as err :
            print(f" | {err}")
            continue
        return weights

###########################

def check_weights (weights) :
    '''
    Requires finite, non-negative weights with at least one positive value.
    '''
    if any(not isfinite(w) for w in weights) :
        raise QualityError("Weights must be finite.")
    if any(w < 0 for w in weights) :
        raise QualityError("A weight cannot be negative.")
    if all(w == 0 for w in weights) :
        raise QualityError("At least one weight has to be above zero.")

##############################################################################
########################### BLENDING

def find_layers (dem) :
    '''
    Finds the three derivative paths beside the DEM.

    Uses the DEM stem as the filename prefix. All three files are
    required, including those assigned zero weight.
    '''
    found, missing = {}, []
    for name in LAYERS :
        candidate = dem.with_name(f"{dem.stem}_{name}.tif")
        if candidate.exists() :
            found[name] = candidate
        else :
            missing.append(candidate.name)
    if missing :
        raise QualityError("These derivatives are not there: "
                           + ", ".join(missing)
                           + "\nRun dem_derivatives.py on this DEM first.")
    return found

###########################

def weighted_vrt (source, target, weight) :
    '''
    Creates a Float32 VRT that applies a weight to band 1.

    Source code 0 is nodata. The view uses -9999 for nodata so that
    a valid cell multiplied by zero remains valid.
    '''
    shell(["gdal_translate", "-q", "-of", "VRT", "-b", "1",
           str(source), str(target)])
    tree = readxml(target)
    band = tree.getroot().find("VRTRasterBand")
    band.set("dataType", "Float32")
    absent = band.find("NoDataValue")
    if absent is None :
        absent = SubElement(band, "NoDataValue")
    absent.text = "-9999"

    inside = band.find("SimpleSource")
    if inside is None :
        inside = band.find("ComplexSource")
    if inside is None :
        raise QualityError(f"Unexpected VRT for {source.name}.")
    inside.tag = "ComplexSource"
    SubElement(inside, "NODATA").text = "0"
    SubElement(inside, "ScaleOffset").text = "0"
    SubElement(inside, "ScaleRatio").text = repr(float(weight))
    tree.write(target)
    return target

###########################

def blend (layers, weights, target, workdir, outdir) :
    '''
    Writes the weighted blend and returns its range before the stretch.

    GDAL propagates nodata when summing the layers. The Byte stretch
    requires a finite range with distinct minimum and maximum values.
    '''
    scaled = [weighted_vrt(layers[name], workdir / f"{name}.vrt", weight)
              for name, weight in zip(LAYERS, weights)]

    total = workdir / "total.tif"
    command = ["gdal", "raster", "calc", "-q"]
    for letter, path in zip("ABC", scaled) :
        command += ["--input", f"{letter}={path}"]
    command += ["--calc", f"sum({','.join('ABC'[:len(scaled)])})",
                "--dialect", "builtin", "--propagate-nodata",
                "--nodata", "-9999", "--ot", "Float32",
                "-f", "GTiff", "-o", str(total), "--overwrite"]
    print(display_command(command, outdir))
    shell(command)

    low, high = min_max(total)
    if low is None or high is None :
        raise QualityError("The blend has no measurable range.")
    if not isfinite(low) or not isfinite(high) :
        raise QualityError(
            "The weights overflow the supported blend arithmetic. "
            "Rescale them before processing."
        )
    if high <= low :
        raise QualityError("The blend came out flat, nothing to stretch.")

    more(f"Stretching {low:.6g} to {high:.6g} onto 1-255")
    lut_to_byte(total, target, f"{low!r}:1,{high!r}:255", -9999.0, 0.0,
                workdir, "beautiful")
    return low, high

##############################################################################
########################### MAIN

def main () :
    '''
    Checks the derivatives against the DEM and writes the blend.

    Records the input paths, weights and stretch range under the
    beautiful key in the provenance file.
    '''
    args = read_arguments()
    if args.no_compress :
        drop_compression()
    version = need_gdal("gdalinfo", "gdal_translate", "gdal")

    dem = args.input.expanduser().resolve()
    if not dem.is_file() :
        raise QualityError(f"Input DEM does not exist: {dem}")

    layers = find_layers(dem)
    outdir = dem.parent
    target = (args.output.expanduser().resolve() if args.output
              else dem.with_name(f"{dem.stem}_beautiful.tif"))
    provenance = (args.provenance.expanduser().resolve() if args.provenance
                  else outdir / f"{dem.stem}_demistify.json")
    check_paths([dem, *layers.values()], [target], args.overwrite, provenance)
    for layer in layers.values() :
        validate_raster(layer, dem, "Byte", 0)
    target.parent.mkdir(parents=True, exist_ok=True)

    print("Blending")
    print("--------")
    for name in LAYERS :
        print(f"{name:12s} {layers[name].name}")

    if not args.non_interactive and not args.ask_all :
        args.non_interactive = ask_defaults("weights 1 1 1")

    weights = args.weights
    if weights is None :
        weights = [1.0, 1.0, 1.0]
        if not args.non_interactive :
            print()
            weights = ask_weights(weights)
    check_weights(weights)
    print("\n" + " + ".join(f"{w:g} × {name}"
                            for name, w in zip(LAYERS, weights)))

    with TemporaryDirectory(prefix=".demistify.blend.",
                            dir=target.parent) as folder :
        workdir = Path(folder)
        temp = workdir / "beautiful.tif"
        low, high = blend(layers, weights, temp, workdir, outdir)
        validate_raster(temp, dem, "Byte", 0)
        install(temp, target, args.overwrite)

        merge_provenance(provenance, "beautiful", {
            "created_utc" : datetime.now(timezone.utc).isoformat(),
            "software" : {"program" : "dem_blend.py", "gdal" : version},
            "inputs" : {name : str(path) for name, path in layers.items()},
            "weights" : dict(zip(LAYERS, weights)),
            "blend_range" : [low, high],
            "byte_transform" : "DN = (sum - min) / (max - min) * 254 + 1",
            "byte_nodata" : 0,
            "output" : str(target)})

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
        