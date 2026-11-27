#!/usr/bin/env python3
# -*- coding: utf-8 -*-
# ========================================================================= #
# Executable dem_compress - version 3.0 - 26/11/27 - Python 3.12+           #
# CONTACT: Simon Bufféral - simon.bufferal@ens.fr                           #
# -> Writes compressed GeoTIFFs from rasters readable by GDAL.              #
#                                                                           #
# USAGE: $ python3 dem_compress.py RASTER ... [options]                     #
#                                                                           #
# REQUIREMENTS: gdalinfo and gdal_translate on PATH.                        #
#     Python uses the standard library and python_modules/raster.py.        #
#                                                                           #
# OPTIONS:                                                                  #
#     -b / -b3           Keep band 1 / bands 1, 2 and 3.                    #
#     -t / -tI           Convert to Byte / Int16.                           #
#     -n                 Store 0/1 samples on one bit. Requires Byte.       #
#     -c / -cD / -cZ     LZW / DEFLATE (default) / ZSTD.                    #
#     -p1 / -p2 / -p3    Set the predictor. With -n, predictor 1 is used.   #
#     -aVALUE            Set the output nodata declaration.                 #
#     -o, --output PATH  Set the output path for a single input.            #
#     --overwrite        Allow replacement of an existing output.           #
#     --no-overwrite     Refuse replacement (default).                      #
#     -h, --help         Show command-line help.                            #
#                                                                           #
# OUTPUT: <stem>_compressed.tif beside each input by default.               #
#                                                                           #
# EXAMPLES: $ python3 dem_compress.py raster.img -cZ                        #
#           $ python3 dem_compress.py mask.tif -n                           #
# ========================================================================= #
'''Write compressed GeoTIFFs from GDAL-supported raster inputs.'''

from pathlib import Path
from sys import argv, stderr, exit as sysexit
from tempfile import TemporaryDirectory

if __package__:
    from .python_modules.raster import (
        QualityError,
        check_paths,
        install,
        metadata_vrt,
        raster_info,
        shell,
        validate_raster,
    )
else:
    from python_modules.raster import (
        QualityError,
        check_paths,
        install,
        metadata_vrt,
        raster_info,
        shell,
        validate_raster,
    )


###########################

def arguments (tokens) :
    '''
    Returns the resolved input paths and compression options.

    The output option requires exactly one input. With -n, the output
    must be Byte, which can be requested with -t.
    '''
    files, options = [], {"compression": "DEFLATE", "overwrite": False}
    iterator = iter(tokens)
    for token in iterator :
        if token in ("-h", "--help") :
            print(
                "Usage: python3 dem_compress.py RASTER ... [options]\n"
                "Reads GDAL-supported rasters and writes <name>_compressed.tif.\n"
                "-b / -b3: retain band 1 / bands 1,2,3\n"
                "-t / -tI: Byte / Int16 conversion\n"
                "-n: one-bit storage; non-Byte inputs require -t\n"
                "-c / -cD / -cZ: LZW / DEFLATE / ZSTD\n"
                "-p1 / -p2 / -p3: predictor; -aVALUE: assign nodata\n"
                "--output PATH: one explicit output for one input\n"
                "--overwrite: replace an existing output"
            )
            sysexit(0)
        elif token == "--overwrite" :
            options["overwrite"] = True
        elif token == "--no-overwrite" :
            options["overwrite"] = False
        elif token in ("--output", "-o") :
            try :
                options["output"] = Path(next(iterator))
            except StopIteration :
                raise QualityError("--output needs a path")
        elif token in ("-b", "-b3") :
            options["bands"] = [1] if token == "-b" else [1, 2, 3]
        elif token in ("-c", "-cD", "-cZ") :
            options["compression"] = {
                "-c": "LZW",
                "-cD": "DEFLATE",
                "-cZ": "ZSTD",
            }[token]
        elif token in ("-t", "-tI") :
            options["dtype"] = "Byte" if token == "-t" else "Int16"
        elif token == "-n" :
            options["nbits"] = 1
        elif token.startswith("-p") and token[2:] in ("1", "2", "3") :
            options["predictor"] = int(token[2:])
        elif token.startswith("-a") and token[2:] :
            options["nodata"] = token[2:]
        elif token.startswith("-") :
            raise QualityError(f"Unknown option: {token}")
        else :
            files.append(Path(token).expanduser().resolve())
    if not files :
        raise QualityError("No input raster given")
    if "output" in options and len(files) != 1 :
        raise QualityError("--output requires exactly one input")
    if options.get("nbits") and options.get("dtype") == "Int16" :
        raise QualityError("-n requires Byte output and cannot be combined with -tI")
    return files, options


###########################

def main () :
    '''
    Writes a separate compressed GeoTIFF for each input.

    Checks the band count, first-band datatype and spatial metadata
    before installing each file. With -n, also checks the storage depth
    of every output band.
    '''
    files, options = arguments(argv[1:])
    targets = [
        (
            options["output"].expanduser().resolve()
            if "output" in options
            else source.with_name(f"{source.stem}_compressed.tif")
        )
        for source in files
    ]
    check_paths(files, targets, options["overwrite"])
    for source, target in zip(files, targets) :
        if not source.is_file() :
            raise QualityError(f"Input does not exist: {source}")
        info = raster_info(source)
        input_bands = info.get("bands") or []
        if not input_bands :
            raise QualityError(f"Input has no readable raster bands: {source}")
        selected = options.get("bands", range(1, len(input_bands) + 1))
        if max(selected) > len(input_bands) :
            raise QualityError(f"Cannot select bands {list(selected)} from {source}")
        types = [
            options.get("dtype", input_bands[index - 1]["type"])
            for index in selected
        ]
        dtype = types[0]
        one_bit = bool(options.get("nbits"))
        if one_bit and any(band_type != "Byte" for band_type in types) :
            raise QualityError(
                f"-n requires Byte bands: {source}. Use -t to convert."
            )
        predictor = options.get(
            "predictor",
            (
                3
                if dtype.startswith("Float")
                else 1 if dtype in ("Byte", "Int8") else 2
            ),
        )
        if one_bit :
            predictor = 1
        target.parent.mkdir(parents=True, exist_ok=True)
        with TemporaryDirectory(prefix=".demistify.compress.",
                                dir=target.parent) as folder :
            workdir = Path(folder)
            temp = workdir / "compressed.tif"
          # Type conversion and bit packing can invalidate band metadata.
            reading = metadata_vrt(
                source,
                workdir / "source.vrt",
                byte="dtype" in options or one_bit,
            )
            command = [
                "gdal_translate",
                "-q",
                "-co",
                "TILED=YES",
                "-co",
                "BIGTIFF=IF_SAFER",
                "-co",
                "SPARSE_OK=TRUE",
                "-co",
                f"COMPRESS={options['compression']}",
            ]
            if predictor != 1 :
                command += ["-co", f"PREDICTOR={predictor}"]
            if options["compression"] == "ZSTD" :
                command += ["-co", "ZSTD_LEVEL=9"]
            if "dtype" in options :
                command += ["-ot", dtype]
            if one_bit :
                command += ["-co", "NBITS=1"]
            if "nodata" in options :
                command += ["-a_nodata", options["nodata"]]
            for band in options.get("bands", []) :
                command += ["-b", str(band)]
            command += [str(reading), str(temp)]
            shell(command, capture=False)
            made = validate_raster(temp, dtype=dtype)
            if len(made["bands"]) != len(selected) :
                raise QualityError(f"Output has an unexpected band count: {target}")
            if one_bit :
                structures = (
                    band.get("metadata", {}).get("IMAGE_STRUCTURE", {})
                    for band in made["bands"]
                )
                if any(str(structure.get("NBITS")) != "1" for structure in structures) :
                    raise QualityError(
                        f"Output is not stored at one bit per band: {target}"
                    )
            for key in ("size", "geoTransform", "coordinateSystem") :
                if made.get(key) != info.get(key) :
                    raise QualityError(f"Output lost {key}")
            install(temp, target, options["overwrite"])
            print(
                f" -- Written: {target} ({target.stat().st_size} bytes; "
                f"source {source.stat().st_size} bytes)"
            )


if __name__ == "__main__" :
    try :
        main()
    except QualityError as err :
        print(f"ERROR: {err}", file=stderr)
        sysexit(1)
        