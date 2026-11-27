#!/usr/bin/env python3
# -*- coding: utf-8 -*-
# ========================================================================= #
# Executable dem_quality - version 3.0 - 26/11/27 - Python 3.12+            #
# CONTACT: Simon Bufféral - simon.bufferal@ens.fr                           #
# -> Audits a DEM and writes cleaned rasters, masks or Byte images.         #
#                                                                           #
# USAGE: $ python3 dem_quality.py DEM.tif [options]                         #
#                                                                           #
# REQUIREMENTS: GDAL 3.12+ command-line tools on PATH.                      #
#     Python uses the standard library and python_modules/raster.py.        #
#                                                                           #
# INPUT: Band 1 supplies elevations for the audit and output rasters.       #
#                                                                           #
# AUDIT:                                                                    #
#     --plausible-min N   Lower bound in source units, default -12000.      #
#     --plausible-max N   Upper bound in source units, default 9000.        #
#     --max-sentinels N   Limit the search at the extrema, default 4.       #
#     --no-counts         Skip population estimates for extreme markers.    #
#     --no-flat           Disable the frequency test for exact zero.        #
#                                                                           #
# PRODUCTS:                                                                 #
#     --clean PATH        Write band 1 with one nodata value.               #
#     --nodata VALUE      Choose nodata for the cleaned raster.             #
#     --mask PATH         Write a mask, 1 = retained, 0 = excluded.         #
#     --mask-file PATH    Apply an external 0/1 mask to --clean only.       #
#     --byte PATH         Set the Byte output path.                         #
#     --no-mask           Suppress the default mask and mask prompts.       #
#     --no-byte           Suppress the default Byte output and its prompt.  #
#     --byte-mode MODE    minmax (default), clip, landsea or div10.         #
#     --byte-min VALUE    Lower bound for clip mode.                        #
#     --byte-max VALUE    Upper bound for clip mode.                        #
#     --sea-level VALUE   Split level in source units, default 0.           #
#     --byte-nodata 0     Reserve code 0 for nodata (default).              #
#     --byte-nodata none  Omit the nodata declaration.                      #
#                                                                           #
# OPTIONS:                                                                  #
#     --non-interactive   Use supplied options and defaults.                #
#     --ask-all           Skip the initial offer to use defaults.           #
#     --no-compress       Write uncompressed rasters.                       #
#     --overwrite         Allow replacement of existing outputs.            #
#     --no-overwrite      Refuse replacement (default).                     #
#     --provenance PATH   Set the JSON processing record path.              #
#                                                                           #
# OUTPUT:                                                                   #
#     Non-interactive defaults write <stem>_mask.tif and                    #
#     <stem>_byte_minmax.tif. landsea appends _bathy and/or _topo.          #
#     The default JSON record uses the cleaned raster stem if present,      #
#     or the input stem in the first output directory.                      #
#                                                                           #
# EXAMPLES: $ python3 dem_quality.py DEM.tif --non-interactive --no-flat    #
#           $ python3 dem_quality.py DEM.tif --clean DEM_clean.tif          #
#           $ python3 dem_quality.py DEM.tif --byte-mode landsea \          #
#                 --non-interactive --no-flat                               #
# ========================================================================= #
#
# The audit flags candidates from band 1. Frequent zero elevations can
# also be valid terrain. Use --no-flat to disable that test.

########################### IMPORTS

from argparse import ArgumentParser
from datetime import datetime, timezone
from math import isfinite
from pathlib import Path
from sys import stderr, exit as sysexit
from tempfile import TemporaryDirectory
from xml.etree.ElementTree import SubElement, parse as readxml

if __package__:
    from .python_modules import raster as _raster
else:
    from python_modules import raster as _raster


BYTE_MODES = {
    "minmax"  : "Stretch the whole data range onto the Byte range.",
    "clip"    : "Stretch a chosen window, clamp whatever falls outside.",
    "landsea" : "One raster for the bathymetry, one for the topography.",
    "div10"   : "Elevation over ten, so one Byte step is exactly 10 m."}


def yesno (prompt, default=True) :
    '''
    Returns a yes or no answer, using the default for an empty response.
    '''
    mark = "Y/n" if default else "y/N"
    while True :
        answer = _raster.ask(f"{prompt} [{mark}]: ").strip().lower()
        if not answer :
            return default
        if answer in ("y", "yes") :
            return True
        if answer in ("n", "no") :
            return False
        print(" | Enter y or n.")

###########################

def choose (prompt, options, default) :
    '''
    Prompts for an option key, using the default for an empty response.
    '''
    print()
    for key, text in options.items() :
        print(f"  {key}: {text}" + (" [default]" if key == default else ""))
    while True :
        answer = _raster.ask(f"{prompt} [{default}]: ").strip().lower() or default
        if answer in options :
            return answer
        print(f" | Expected one of: {', '.join(options)}")

###########################

def ask_number (prompt, default) :
    '''
    Prompts for a finite number, or returns the default on an empty reply.
    '''
    while True :
        raw = _raster.ask(f"{prompt} [{default:g}]: ").strip()
        if not raw :
            return default
        try :
            value = float(raw)
        except ValueError :
            print(" | Enter a number.")
            continue
        if not isfinite(value) :
            print(" | Enter a finite number.")
            continue
        return value

###########################

def ask_path (prompt, default) :
    '''
    Reads a path, using the default on an empty response if available.
    '''
    tail = f" [{default}]" if default is not None else ""
    while True :
        raw = _raster.ask(f"{prompt}{tail}: ").strip()
        if raw :
            return Path(raw).expanduser()
        if default is not None :
            return default
        print(" | Enter a path.")

###########################

def nodata_view (source, target, src_nodata, dst_nodata, dtype="Float64",
                 constant=None) :
    '''
    Builds a single-band VRT for the mask calculation.

    The view maps src_nodata to dst_nodata in the requested data type.
    If constant is set, valid cells take that value.
    '''
    _raster.band_vrt(source, target, nodata=dst_nodata)
    tree = readxml(target)
    band = _raster.band_element(tree)
    band.set("dataType", dtype)
    inside = band.find("SimpleSource")
    if inside is None :
        inside = band.find("ComplexSource")
    if inside is None :
        raise _raster.QualityError("The arithmetic view has no raster source.")
    inside.tag = "ComplexSource"
    for old in inside.findall("NODATA") :
        inside.remove(old)
    SubElement(inside, "NODATA").text = repr(src_nodata)
    if constant is not None :
        for tag in ("ScaleRatio", "ScaleOffset") :
            for old in inside.findall(tag) :
                inside.remove(old)
        SubElement(inside, "ScaleRatio").text = "0"
        SubElement(inside, "ScaleOffset").text = repr(constant)
    tree.write(target)
    return target

###########################

def build_clean (source, target, report, nodata, mask_file, workdir) :
    '''
    Writes band 1 with one nodata value and an optional external mask.

    The mask calculation uses a Float64 sentinel outside the Float32 range.
    The output returns to Float32 after masking.
    '''
    seed = _raster.band_vrt(source, workdir / "clean_seed.vrt", nodata=nodata)
    doomed = list(_raster.nodata_values(report))
    if nodata not in doomed :
        doomed.append(nodata)
    current = _raster.gdalg_excluding(seed, workdir / "clean_step.gdalg.json", doomed)

    if mask_file is not None :
      # Retained mask cells contribute zero. Excluded cells propagate nodata.
        internal = -1.7976931348623157e308
        values = nodata_view(current, workdir / "values.vrt", nodata,
                             internal)
        holes = nodata_view(mask_file, workdir / "mask_holes.vrt", 0,
                            internal, constant=0)
        joined = workdir / "combined.gdalg.json"
        _raster.shell(["gdal", "raster", "calc", "-q", "--input", f"X={values}",
               "--input", f"Y={holes}", "--calc", "sum(X,Y)",
               "--dialect", "builtin", "--propagate-nodata",
               "--nodata", repr(internal), "--ot", "Float64",
               "-f", "GDALG", "-o", str(joined), "--overwrite"])
        current = workdir / "masked.gdalg.json"
        _raster.shell(["gdal", "raster", "reclassify", "-q", "-i", str(joined),
               "-o", str(current), "--mapping",
               f"NO_DATA={nodata!r};DEFAULT=PASS_THROUGH", "--ot", "Float32",
               "-f", "GDALG", "--overwrite"])

    storage = _raster.elevation_co("float32" if mask_file is not None
                           else report["dtype"])
    _raster.shell(["gdal_translate", "-b", "1", "-a_nodata", repr(nodata),
           *storage, str(current), str(target)], capture=False)

###########################

def build_mask (source, target, report, workdir) :
    '''
    Writes a Byte mask from the source nodata and audit candidates.

    Retained cells are 1 and excluded cells are 0. Both are valid mask
    values, so the mask itself has no nodata declaration.
    '''
    values = _raster.nodata_values(report)
    if values :
        seed = _raster.band_vrt(source, workdir / "mask_seed.vrt", nodata=values[0])
        masked = _raster.gdalg_excluding(seed, workdir / "mask_step.gdalg.json", values)
    else :
        masked = _raster.band_vrt(source, workdir / "mask_seed.vrt", keep=True)

    flat = workdir / "mask_bin.gdalg.json"
    _raster.shell(["gdal", "raster", "reclassify", "-q", "-i", str(masked),
           "-o", str(flat), "--mapping", "NO_DATA=0;DEFAULT=1",
           "--ot", "UInt8", "-f", "GDALG", "--overwrite"])
    _raster.shell(["gdal_translate", "-q", "-ot", "Byte", "-a_nodata", "none",
           *_raster.MASK_CO, str(flat), str(target)])

###########################

def byte_plans (mode, report, clip_min, clip_max, sea_level, reserve) :
    '''
    Returns lookup tables and descriptions for the selected Byte mode.

    In landsea mode, each side with elevations beyond the split level gets
    its own ramp. div10 uses ten source units per code interval before
    rounding and saturation.
    '''
    low = 1 if reserve else 0
    high = 255

    if mode == "div10" :
        if reserve :
            return {"" : ("0:1,2540:255",
                          "elevation 0-2540 m over ten, shifted by one so 0 "
                          "stays free for nodata (elevation = (DN - 1) x 10)")}
        return {"" : ("0:0,2540:254",
                      "elevation 0-2540 m over ten (elevation = DN x 10)")}

    if mode == "clip" :
        if clip_min is None or clip_max is None :
            raise _raster.QualityError("clip needs --byte-min and --byte-max.")
        if clip_max <= clip_min :
            raise _raster.QualityError("--byte-max must be above --byte-min.")
        return {"" : (f"{clip_min!r}:{low},{clip_max!r}:{high}",
                      f"elevation {clip_min:g}-{clip_max:g} m onto "
                      f"{low}-{high}, outside clamped")}

    data_min, data_max = report["data_min"], report["data_max"]
    if data_min is None or data_max is None :
        raise _raster.QualityError("The data range could not be measured.")
    if data_max <= data_min :
        raise _raster.QualityError("The data range is empty, nothing to stretch.")

    if mode == "landsea" :
        plans = {}
        if data_min < sea_level :
            plans["bathy"] = (f"{data_min!r}:{low},{sea_level!r}:{high}",
                              f"bathymetry {data_min:.6g} to {sea_level:g} m "
                              f"onto {low}-{high}, land masked out")
        if data_max > sea_level :
            plans["topo"] = (f"{sea_level!r}:{low},{data_max!r}:{high}",
                             f"topography {sea_level:g} to {data_max:.6g} m "
                             f"onto {low}-{high}, sea masked out")
        if not plans :
            raise _raster.QualityError(f"Every cell sits at {sea_level:g} m exactly, "
                               "there is nothing to split.")
        return plans

    return {"" : (f"{data_min!r}:{low},{data_max!r}:{high}",
                  f"whole range {data_min:.6g}-{data_max:.6g} m onto "
                  f"{low}-{high}")}

###########################

def byte_targets (base, plans) :
    '''
    Returns the output path for each lookup table.
    '''
    return {suffix : (base if not suffix
                      else base.with_name(f"{base.stem}_{suffix}{base.suffix}"))
            for suffix in plans}

###########################

def build_byte (source, targets, plans, report, reserve, workdir,
                sea_level=None) :
    '''
    Writes Byte rasters from the source after applying the audit exclusions.

    The landsea split uses the declared nodata value or the first candidate
    from the audit. Valid cells at the split level are retained in both
    rasters when both are written.
    '''
    values = _raster.nodata_values(report)
    src_nodata = values[0] if values else None
    if values :
        seed = _raster.band_vrt(source, workdir / "byte_seed.vrt", nodata=values[0])
        ready = _raster.gdalg_excluding(seed, workdir / "byte_step.gdalg.json", values)
    else :
        ready = _raster.band_vrt(source, workdir / "byte_seed.vrt", keep=True)

    # Mask the opposite side before stretching so it does not appear flat.
    other_side = {"bathy" : "({0!r},inf]=NO_DATA",
                  "topo"  : "[-inf,{0!r})=NO_DATA"}

    told = {}
    for suffix, (lut, text) in plans.items() :
        stage = ready
        if suffix in other_side and sea_level is not None :
            if src_nodata is None :
                raise _raster.QualityError("Splitting land from sea needs a nodata "
                                   "value to mask the other side with, and "
                                   "this raster declares none.")
            stage = workdir / f"byte_{suffix}_side.gdalg.json"
            _raster.shell(["gdal", "raster", "reclassify", "-q", "-i", str(ready),
                   "-o", str(stage), "--mapping",
                   other_side[suffix].format(sea_level) + ";DEFAULT=PASS_THROUGH",
                   "-f", "GDALG", "--overwrite"])

        _raster.lut_to_byte(stage, targets[suffix], lut, src_nodata,
                    0.0 if reserve else None, workdir,
                    name=f"byte_{suffix or 'main'}")
        told[suffix] = text
    return told

###########################

def read_arguments () :
    '''
    Parses command-line arguments.
    '''
    parser = ArgumentParser(description="Audit a DEM, mask it, byte it.")
    parser.add_argument("input", type=Path)
    parser.add_argument("--non-interactive", action="store_true")
    parser.add_argument("--no-compress", action="store_true")

    keep = parser.add_mutually_exclusive_group()
    keep.add_argument("--overwrite", dest="overwrite", action="store_true")
    keep.add_argument("--no-overwrite", dest="overwrite", action="store_false")
    parser.set_defaults(overwrite=False)

    parser.add_argument("--plausible-min", type=float, default=_raster.PLAUSIBLE_MIN)
    parser.add_argument("--plausible-max", type=float, default=_raster.PLAUSIBLE_MAX)
    parser.add_argument("--max-sentinels", type=int, default=4)
    parser.add_argument("--no-counts", action="store_true")
    parser.add_argument("--no-flat", action="store_true")
    parser.add_argument("--ask-all", action="store_true")

    parser.add_argument("--clean", type=Path)
    parser.add_argument("--nodata", type=float)
    parser.add_argument("--mask", type=Path)
    parser.add_argument("--mask-file", type=Path)
    parser.add_argument("--no-mask", action="store_true")
    parser.add_argument("--byte", type=Path)
    parser.add_argument("--no-byte", action="store_true")
    parser.add_argument("--byte-mode", choices=sorted(BYTE_MODES),
                        default="minmax")
    parser.add_argument("--byte-min", type=float)
    parser.add_argument("--byte-max", type=float)
    parser.add_argument("--sea-level", type=float, default=0.0)
    parser.add_argument("--byte-nodata", choices=("0", "none"), default="0")
    parser.add_argument("--provenance", type=Path)
    return parser.parse_args()

###########################

def decide (args, report) :
    '''
    Selects output paths and the Byte mode, prompting as needed.

    Non-interactive runs derive default paths for the mask and Byte raster.
    A cleaned copy requires an explicit path in this mode.
    '''
    clean, mask = args.clean, args.mask
    mask_file, byte, mode = args.mask_file, args.byte, args.byte_mode
    stem = args.input.stem

    if args.non_interactive :
        if mask is None and not args.no_mask and mask_file is None :
            mask = (clean.with_name(clean.stem + "_mask.tif") if clean
                    else args.input.with_name(f"{stem}_mask.tif"))
        if byte is None and not args.no_byte :
            byte = args.input.with_name(f"{stem}_byte_{mode}.tif")
        return clean, mask, mask_file, byte, mode

    if clean is None and report["markers"] :
        print()
        if yesno("Write a cleaned copy with every marker folded into one") :
            clean = ask_path("  Cleaned raster",
                             args.input.with_name(f"{stem}_clean.tif"))

    if mask_file is None and not args.no_mask :
        print()
        if yesno("Use your own 0/1 mask instead of deriving one", False) :
            mask_file = ask_path("  Mask to read", None)

    if mask is None and not args.no_mask and mask_file is None :
        fallback = (clean.with_name(clean.stem + "_mask.tif") if clean
                    else args.input.with_name(f"{stem}_mask.tif"))
        print()
        if yesno("Write a 0/1 mask saying where the nodata cells are") :
            mask = ask_path("  Mask", fallback)

    if byte is None and not args.no_byte :
        print()
        if yesno("Write a Byte visualisation") :
            mode = choose("  Byte mode", BYTE_MODES, "minmax")
            byte = ask_path("  Byte raster",
                            args.input.with_name(f"{stem}_byte_{mode}.tif"))
            if mode == "clip" :
                args.byte_min = ask_number("  Lowest elevation kept",
                                           report["data_min"] or 0.0)
                args.byte_max = ask_number("  Highest elevation kept",
                                           report["data_max"] or 2540.0)
            elif mode == "landsea" :
                args.sea_level = ask_number("  Sea level", 0.0)

    return clean, mask, mask_file, byte, mode

##############################################################################
########################### MAIN

def main () :
    '''
    Audits band 1 and writes the selected products and their settings.

    The external mask applies only to the cleaned raster. The validity mask
    and Byte products use the source raster and its audit.
    '''
    args = read_arguments()
    if args.no_compress :
        _raster.drop_compression()
    version = _raster.need_gdal("gdalinfo", "gdal_translate", "gdal")

    dem = args.input.expanduser().resolve()
    if not dem.is_file() :
        raise _raster.QualityError(f"Input raster does not exist: {dem}")

    if not args.non_interactive and not args.ask_all :
        args.non_interactive = _raster.ask_defaults("a 0/1 validity mask and a Byte "
                                            "minmax elevation")

    _raster.step(f"Auditing {dem.name}")
    _raster.more("This reads the whole raster, a big DEM takes a moment.")
    report = _raster.audit(dem, args.plausible_min, args.plausible_max,
                   args.max_sentinels, not args.no_counts, not args.no_flat)
    print(_raster.report_text(report))

    clean, mask, mask_file, byte, mode = decide(args, report)
    if mask_file is not None and clean is None :
        raise _raster.QualityError(
            "--mask-file requires --clean: the external mask is applied "
            "only to the cleaned raster."
        )
    if clean is None and mask is None and byte is None :
        print("\nNothing else asked for.")
        return

    if args.nodata is not None :
        nodata = args.nodata
    elif report["nodata"] is not None :
        nodata = report["nodata"]
    else :
        nodata = -9999.0

    if clean is not None :
        _raster.check_nodata(nodata, report)

    if mask_file is not None :
        mask_file = mask_file.expanduser().resolve()
        if not mask_file.is_file() :
            raise _raster.QualityError(f"Mask file does not exist: {mask_file}")
        if report["dtype"].lower() != "float32" :
            raise _raster.QualityError(
                "External masking currently requires Float32 elevations. "
                "Other datatypes are refused to prevent silent narrowing."
            )
        mask_info = _raster.raster_info(mask_file)
        _raster.check_elevation_band(mask_info)
        mask_bands = mask_info.get("bands", [])
        if len(mask_bands) != 1 or mask_bands[0].get("type") != "Byte" :
            raise _raster.QualityError("The external mask must be single-band Byte.")
        if mask_bands[0].get("noDataValue") not in (None, 0) :
            raise _raster.QualityError("External mask nodata must be zero or absent.")
        low, high = _raster.min_max(mask_file)
        if any(v is not None and not 0 <= v <= 1 for v in (low, high)) :
            raise _raster.QualityError("The external mask must contain only 0 and 1.")

    # Check each landsea destination before writing any product.
    plans, byte_paths = {}, {}
    if byte is not None :
        plans = byte_plans(mode, report, args.byte_min, args.byte_max,
                           args.sea_level, args.byte_nodata == "0")
        byte_paths = byte_targets(byte, plans)

    wanted = {}
    for key, path in ([("clean", clean), ("mask", mask)]
                      + [(f"byte_{s}" if s else "byte", p)
                         for s, p in byte_paths.items()]) :
        if path is None :
            continue
        path = path.expanduser().resolve()
        if path == dem :
            raise _raster.QualityError(f"The {key} output would overwrite the input.")
        if path.exists() and not args.overwrite :
            raise _raster.QualityError(f"Output already exists: {path}\nChoose another "
                               "path, or use --overwrite to replace it.")
        path.parent.mkdir(parents=True, exist_ok=True)
        wanted[key] = path

    anchor = wanted.get("clean")
    stem = anchor.stem if anchor else dem.stem
    folder = anchor.parent if anchor else next(iter(wanted.values())).parent
    provenance = (args.provenance.expanduser().resolve() if args.provenance
                  else folder / f"{stem}_demistify.json")
    _raster.check_paths([dem] + ([mask_file] if mask_file else []), wanted.values(),
                args.overwrite, provenance)
    if mask_file is not None :
        _raster.validate_raster(mask_file, dem)

    written, temps = {}, {}
    try :
        with TemporaryDirectory(prefix="demquality.") as tmp :
            work = Path(tmp)

            if "clean" in wanted :
                print("\nWriting the cleaned raster")
                temps["clean"] = _raster.temp_beside(wanted["clean"])
                build_clean(dem, temps["clean"], report, nodata, mask_file,
                            work)
                written["clean"] = {"path" : str(wanted["clean"]),
                                    "nodata" : nodata, "bands" : 1,
                                    "mask_applied" : str(mask_file)
                                                     if mask_file else None}

            if "mask" in wanted :
                _raster.more("Writing the validity mask")
                temps["mask"] = _raster.temp_beside(wanted["mask"])
                build_mask(dem, temps["mask"], report, work)
                written["mask"] = {"path" : str(wanted["mask"]),
                                   "meaning" : "1 = retained, 0 = excluded",
                                   "datatype" : "Byte"}

            if plans :
                _raster.more("Writing the Byte product(s): "
                     + ", ".join(s or "single" for s in plans))
                byte_temps = {}
                for suffix in plans :
                    key = f"byte_{suffix}" if suffix else "byte"
                    temps[key] = _raster.temp_beside(wanted[key])
                    byte_temps[suffix] = temps[key]

                told = build_byte(dem, byte_temps, plans, report,
                                  args.byte_nodata == "0", work,
                                  args.sea_level if mode == "landsea" else None)
                for suffix, text in told.items() :
                    key = f"byte_{suffix}" if suffix else "byte"
                    written[key] = {"path" : str(wanted[key]), "mode" : mode,
                                    "mapping" : text, "datatype" : "Byte",
                                    "nodata" : 0 if args.byte_nodata == "0"
                                               else None}

            for key, path in wanted.items() :
                made = _raster.validate_raster(temps[key], dem,
                                       "Byte" if key != "clean" else None)
                storage = made.get("metadata", {}).get("IMAGE_STRUCTURE", {})
                written[key]["compression"] = storage.get(
                    "COMPRESSION", "NONE"
                )
            for key, path in wanted.items() :
                _raster.install(temps[key], path, args.overwrite)
                temps.pop(key, None)

        _raster.merge_provenance(provenance, "quality", {
            "created_utc" : datetime.now(timezone.utc).isoformat(),
            "software" : {"program" : "dem_quality.py", "gdal" : version},
            "input" : {"path" : str(dem),
                       "dimensions" : [report["width"], report["height"]],
                       "datatype" : report["dtype"],
                       "declared_nodata" : report["nodata"],
                       "raw_minimum" : report["raw_min"],
                       "raw_maximum" : report["raw_max"],
                       "elevation_minimum" : report["data_min"],
                       "elevation_maximum" : report["data_max"]},
            "audit" : {"hidden_nodata" : report["markers"],
                       "counted" : report["counted"],
                       "detection_truncated" : report["truncated"]},
            "canonical_nodata" : nodata if "clean" in wanted else None,
            "outputs" : written})

        print("\nCreated outputs")
        print("---------------")
        for key, path in wanted.items() :
            print(f"{key:12s} {path}")
        print(f"{'provenance':12s} {provenance}")

    finally :
        for leftover in temps.values() :
            leftover.unlink(missing_ok=True)

##############################################################################

if __name__ == "__main__" :
    try :
        main()
    except _raster.QualityError as err :
        print(f"Error: {err}", file=stderr)
        sysexit(1)
    except KeyboardInterrupt :
        print("\nInterrupted by the user.", file=stderr)
        sysexit(130)
        