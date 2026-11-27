# DEMistify

DEMistify prepares digital elevation models (DEMs) and makes shaded terrain
images. It can check a DEM for undeclared nodata values, reproject it, and
produce hillshade, slope and roughness rasters. Use the `demistify` launcher
for the full workflow, or run one of the 4 Python scripts for a single task.

## Quick start

From the project directory, run the launcher on a georeferenced,
single-band elevation raster:

```bash
bash ./demistify DEM.tif -y
```

This requires Python 3.12 or newer and the GDAL 3.12 or newer command-line
tools. See [Installation](#installation) if either is missing.

`-y` runs the four stages with their defaults. The files below are written
beside `DEM.tif`. The source DEM is preserved.

| Stage | Default output | What it contains |
| --- | --- | --- |
| 1. Prepare | `DEM_prepared.tif` | The DEM after nodata handling and any reprojection |
| 2. Quality | `DEM_prepared_mask.tif` | A mask with `1` for retained cells and `0` for excluded cells |
| | `DEM_prepared_byte_minmax.tif` | Elevations stretched to Byte for display |
| 3. Derivatives | `DEM_prepared_hillshade.tif`, `DEM_prepared_slope.tif`, `DEM_prepared_roughness.tif` | Three Byte images aligned to the prepared DEM |
| 4. Blend | `DEM_prepared_beautiful.tif` | A single shaded image made from the three derivatives |
| | `DEM_prepared_demistify.json` | Settings and results recorded by the four stages |

Open `DEM_prepared_beautiful.tif` to view the blended shading. Use the
prepared DEM for elevation values. The Byte images use display codes and
lose information through quantisation.

By default, the audit can flag frequent exact zeros as possible fill.
If zero is a valid elevation in your DEM, use `--no-flat`:

```bash
bash ./demistify DEM.tif -y --no-flat
```

## Choose what to run

| Stage | Task | Command |
| --- |--- | --- |
| 1 | Audit nodata without writing rasters | `python3 dem_quality.py DEM.tif --non-interactive --no-mask --no-byte` |
| 2 | Prepare a DEM in a specific CRS | `python3 dem_prepare.py DEM.tif --non-interactive --target-crs EPSG:32634` |
| 3 | Compute derivatives from an already prepared DEM | `python3 dem_derivatives.py DEM_prepared.tif --non-interactive` |
| 4 | Blend existing derivatives with more weight on hillshade | `python3 dem_blend.py DEM_prepared.tif -y -w 2 1 0.5` |
| - | Recompress a raster | `python3 dem_compress.py raster.img` |

The launcher offers to change the parameters when run in a terminal 
without `-y`. Just press `enter` when asked to use the default parameter.

Use `-s` to select stages. For example, `-s 1,3` prepares a DEM and computes
its derivatives, skipping quality products and blending. The selected
stages always run in numerical order.

Stage 1 passes its prepared DEM to all later stages in the same run.
Use `--prepared-output PATH` to change that path. If stage 1 is skipped,
the selected stages read the input raster directly. A cleaned copy
created by stage 2 is a separate output. To compute derivatives from
that copy, supply it as the input to a later run.

The launcher forwards arguments after `--` to `dem_prepare.py`. For example:

```bash
bash ./demistify DEM.tif -y -- --target-crs EPSG:32634 --resampling bilinear
```

Use `--no-compress` to write uncompressed outputs. Existing raster outputs
require `--overwrite`. The path checks protect source rasters and local
dependencies, including VRT source files and associated files reported by
GDAL.

## Installation

The toolbox uses Bash, Python 3.12 or newer and GDAL 3.12 or newer. The
Python scripts use the standard library, including `sqlite3`, so there
are no packages to install with `pip`.

Keep `demistify` and the Python scripts in the project root. Keep
`raster.py` and `__init__.py` in `python_modules/`. The full workflow needs
`gdal`, `gdalinfo`, `gdal_translate`, `gdalwarp` and `gdaldem` on `PATH`.
The GDAL build must also provide the vector GeoPackage driver and
[`gdal raster zonal-stats`](https://gdal.org/en/stable/programs/gdal_raster_zonal_stats.html).

### macOS

On macOS, install GDAL with [Homebrew](https://formulae.brew.sh/formula/gdal):

```bash
brew install gdal
```

### Linux

On Debian or Ubuntu, check the version available from your repositories:

```bash
sudo apt update
apt-cache policy gdal-bin
```

If the candidate version is 3.12 or newer, install it with
`sudo apt install gdal-bin`. If the candidate is older, use
[`libgdal-core` from conda-forge](https://gdal.org/en/stable/download.html#conda).
[Miniforge](https://conda-forge.org/download/) provides Conda if needed.

```bash
conda create --name demistify --override-channels --channel conda-forge \
  "python>=3.12" "libgdal-core>=3.12"
conda activate demistify
```

### [optionnal] Check

Check the tools before running the workflow:

```bash
python3 --version
python3 -c 'import sqlite3'
gdalinfo --version
gdal raster zonal-stats --help
```

## Prepare a DEM

`dem_prepare.py` checks for values that should be treated as nodata before
resampling. For example, a DEM may declare `-99` as nodata but still contain
an undeclared `-3.4028235e+38` fill value. GDAL can read that value as an
elevation and spread its effect to neighbouring cells during reprojection.

The audit looks for values outside `[-12000, 9000]` in the stored elevation
units, an interval intended for terrestrial elevations in metres. It also
tests for frequent exact zeros in floating-point rasters. These rules flag
candidates. Check their meaning against the source data.

- `--no-flat` skips the frequency test for zero.
- `--no-clean` reports candidates without reclassifying them.
- `--no-preflight` skips the audit and its reclassification entirely.

Preparation expects a single unpacked elevation band. It rejects declared
NaN nodata, explicit dataset or alpha masks, and nontrivial scale or offset
metadata. The audit can miss undeclared NaNs. Check the elevation units
and vertical reference in the source documentation.

By default, the script keeps a CRS it recognises as projected in metres.
Otherwise it uses the WGS84 UTM zone at the centre of the source footprint,
if available. Set `--target-crs` to choose another CRS. If the target uses
different horizontal units, also set `--resolution XRES YRES` in the target
units. The non-interactive default can reuse the numeric pixel dimensions
of a source projected in metres.

Reclassification uses a virtual dataset. If the CRS and requested pixel
size already match, the script writes the result without resampling.
If a warp requires a destination nodata value and none of the available
candidates lies outside the measured range, the script stops.

The launcher defaults to `<stem>_prepared.tif`. When used directly,
`dem_prepare.py` retains the input extension in the default output name,
even though it writes GeoTIFF. Supply an explicit `.tif` output path when
the input has another extension.

## Audit elevations and make a mask

`dem_quality.py` audits band 1. A non-interactive run writes a validity
mask and a Byte elevation image by default. It writes a cleaned DEM when
you supply `--clean PATH`.

| Option | Effect |
| --- | --- |
| `--clean PATH` | Write one elevation band with a single nodata value. Use `--nodata VALUE` to set that value. |
| `--mask PATH` | Write `1` where the audit retains a cell and `0` where it excludes one. Both codes are valid mask values. |
| `--byte PATH` | Set the Byte image path. |
| `--no-mask`, `--no-byte` | Skip the corresponding default product or prompt. |
| `--mask-file PATH` | Apply an existing mask to the cleaned copy. Requires `--clean`. |

An external mask must be single-band Byte, contain only `0` and `1`, and
match the source grid and CRS. Its nodata value must be zero or absent.
External masking requires Float32 elevations. Any validity mask or Byte
image requested in the same call still describes the source DEM and its
audit.

The audit reads extrema from a temporary GeoPackage to avoid rounding them
through the CLI display. Cell counts are estimates based on the mean of a
binary indicator. `--no-counts` skips estimates for extreme values. The
frequency test still estimates its own counts unless `--no-flat` is set.
For candidates with magnitudes of `1e30` or more, the count can include
several values in the same signed tail.

### Byte elevation modes

| Mode | Use it to |
| --- | --- |
| `minmax` | Stretch the full elevation range across the available codes. This is the default. |
| `clip` | Stretch a window set by `--byte-min` and `--byte-max`, clamping values outside it. |
| `landsea` | Give bathymetry and topography separate ramps so that a narrow elevation range still has visible contrast. |
| `div10` | Encode elevations from `0` to `2540` at ten source units per interval, with rounding and saturation. |

`landsea` splits at `--sea-level`, which defaults to `0`. It writes `_bathy`
and `_topo` rasters for the sides that contain elevations beyond the split.
Each masks the opposite side, and valid cells at the split level appear
in both when both are written. The split requires declared nodata or a
candidate from the audit.

```bash
python3 dem_quality.py DEM.tif --non-interactive --no-flat \
  --byte-mode landsea
```

To apply a different `--byte-mode`, use --non-interactive --byte-mode X, 
or type it when asked by the interactive menu.

By default, code `0` is reserved for nodata. A `div10` code decodes to an
approximate elevation of `(DN - 1) × 10`. With `--byte-nodata none`, the
nodata declaration is omitted and `div10` uses codes `0–254`, with
approximate elevation `DN × 10`.

## Compute and blend terrain derivatives

`dem_derivatives.py` computes hillshade, slope and roughness from a
selected elevation band. Use `--ops 1,3` for hillshade and roughness only.
Without `--ops`, a non-interactive run computes all three.

```bash
python3 dem_derivatives.py DEM.tif --non-interactive --ops 1,3 --azimuth 45
```

Use `--band` to select the elevation band and `--scale` to set horizontal
units per vertical unit for hillshade and slope. Use `--non-interactive`
to apply the supplied band and lighting settings without the menu. The
script rejects rotated grids and enables GDAL estimates at the raster
edges and near nodata. Disable those estimates with `--no-compute-edges`.

`--preflight` reports nodata candidates. `--strict-nodata` also masks them
through a temporary dataset. The audit is off by default and supports
only band 1. To audit another band, extract it to a separate raster first.

### How the derivatives are encoded

GDAL writes hillshade directly as Byte. DEMistify calculates Horn slope
in degrees and maps it from `0–90°` to Byte codes `255–3`. The
[`gdaldem roughness` implementation](https://gdalautotest-coverage-results.github.io/coverage_html/apps/gdaldem_lib.cpp.gcov.html)
takes the maximum minus the minimum elevation within a 3 × 3 window.
Roughness is expressed in the source elevation units and uses a
square-root ramp from code `255` at zero to code `1` at the saturation
threshold. Code `0` is reserved for nodata in both products.

The roughness threshold defaults to an estimate of the `0.99995` quantile.
Use `--roughness-threshold` to set it directly or `--roughness-quantile`
to change the quantile. A flat surface can produce a zero threshold.
In that case, give a positive threshold to create the Byte image. For
comparison across DEMs, use a common threshold and record the grid
resolution. Use `--keep-float` to retain slope and roughness in Float32.

### Blend an existing set of derivatives

`dem_blend.py` looks beside the DEM for `<stem>_hillshade.tif`,
`<stem>_slope.tif` and `<stem>_roughness.tif`. The three rasters must match
the DEM grid and CRS and use Byte values with nodata `0` in band 1.

```bash
python3 dem_blend.py DEM.tif -y -w 2 1 0.5
```

The weights are in hillshade, slope and roughness order. The default is
`1 1 1`. The sum uses cells valid in all three rasters, even if one layer
has zero weight. The script stretches the sum to `1–255` and writes
`<stem>_beautiful.tif`. A constant sum stops the stretch.

## Recompress a raster

`dem_compress.py` writes `<stem>_compressed.tif` beside each input. DEFLATE
is the default. Use `-c` for LZW or `-cZ` for ZSTD. Use `--output PATH` to
name the output when processing a single input.

```bash
python3 dem_compress.py raster.img
python3 dem_compress.py DEM_mask.tif -n
```

`-n` stores a Byte mask on one bit per cell. Check that the input
contains only `0` and `1` before using it. For a mask in another datatype,
use `-t -n` to request Byte conversion. Options that convert the datatype
can change the sample values. See `python3 dem_compress.py --help` for band
selection and predictor options.

## Processing records

`<stem>_demistify.json` records the inputs, command-line arguments, source
fingerprints and stage settings. It also holds values needed to interpret
the output, such as the roughness threshold and Byte stretch bounds.

The four keys are `prepare`, `quality`, `derivatives` and `beautiful`.
The default chain shares the record beside the prepared DEM. If quality
writes a cleaned copy, its record defaults to the location and stem of that
copy. Individual scripts accept `--provenance PATH` to choose a record.

Rerunning a stage replaces its entry. Run stages that share a record
sequentially. Outputs are installed one file at a time, so a later error
can leave earlier rasters in place without a completed stage entry.
`dem_compress.py` has no entry in the shared record.

## Citation

Cite DEMistify using the software entry in [`CITATION.bib`](CITATION.bib)
until the reference publication is available. See [`LICENSE`](LICENSE)
for the attribution and citation conditions.
