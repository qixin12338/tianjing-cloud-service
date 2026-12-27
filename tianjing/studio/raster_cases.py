"""Synthetic, isolated test fixtures and parameter builders for all 145 ENVI tasks."""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import geopandas as gpd
import numpy as np
import rasterio as rio
from shapely.geometry import Polygon


def _append_hdr(dat_path: Path, lines: list[str]) -> None:
    hdr = dat_path.with_suffix(".hdr")
    with hdr.open("a", encoding="utf-8") as f:
        f.write("\n" + "\n".join(lines) + "\n")


class Fixtures:
    def __init__(self, root: Path) -> None:
        self.root = root
        self.tr10 = rio.transform.from_origin(403000.0, 4323000.0, 10.0, 10.0)
        self.tr5 = rio.transform.from_origin(403000.0, 4323000.0, 5.0, 5.0)
        rng = np.random.default_rng(2026)

        # 1) Primary 4-band uint16 ENVI scene with calibration & wavelength metadata
        self.ms = root / "ms_scene.dat"
        ms_arr = rng.integers(80, 260, (4, 128, 128), dtype=np.uint16)
        ms_arr[:, :64, :64] += 120
        ms_arr[3, :64, :64] += 300
        ms_arr[2, :64, :64] += 50
        ms_arr[3, 64:, 64:] = np.clip(ms_arr[3, 64:, 64:], 20, 90)
        ms_arr[0, 64:, 64:] += 180
        with rio.open(
            self.ms, "w", driver="ENVI", width=128, height=128, count=4,
            dtype="uint16", crs=32650, transform=self.tr10, nodata=0,
        ) as ds:
            ds.write(ms_arr)
        _append_hdr(self.ms, [
            "data gain values = {1.0, 1.5, 2.0, 1.2}",
            "data offset values = {3.0, 2.0, 1.0, 0.5}",
            "wavelength units = Micrometers",
            "wavelength = {0.48, 0.56, 0.66, 0.82}",
            "band names = {Blue, Green, Red, NIR}",
            "sun elevation = 55.0",
        ])

        # 2) Secondary 4-band uint16 ENVI scene (same grid, modified values)
        self.ms_sec = root / "ms_sec.dat"
        sec_arr = np.clip(ms_arr.astype(np.int32) + rng.integers(-25, 35, ms_arr.shape), 10, 1500).astype(np.uint16)
        with rio.open(
            self.ms_sec, "w", driver="ENVI", width=128, height=128, count=4,
            dtype="uint16", crs=32650, transform=self.tr10, nodata=0,
        ) as ds:
            ds.write(sec_arr)
        _append_hdr(self.ms_sec, [
            "data gain values = {1.0, 1.5, 2.0, 1.2}",
            "data offset values = {3.0, 2.0, 1.0, 0.5}",
            "wavelength units = Micrometers",
            "wavelength = {0.48, 0.56, 0.66, 0.82}",
        ])

        # 3) Larger 512x512 scene for QUAC / atmospheric corrections
        self.quac_ms = root / "quac_scene.dat"
        q_arr = rng.integers(50, 240, (4, 512, 512), dtype=np.uint16)
        with rio.open(
            self.quac_ms, "w", driver="ENVI", width=512, height=512, count=4,
            dtype="uint16", crs=32650, transform=self.tr10,
        ) as ds:
            ds.write(q_arr)
        _append_hdr(self.quac_ms, [
            "wavelength units = Micrometers",
            "wavelength = {0.48, 0.56, 0.66, 0.82}",
        ])

        # 4) High-res panchromatic 256x256 (5 m, exact same footprint as ms)
        self.pan = root / "pan_hr.dat"
        pan_arr = np.repeat(np.repeat(ms_arr[2], 2, axis=0), 2, axis=1)
        pan_arr = np.clip(pan_arr.astype(np.int32) + rng.integers(-15, 16, pan_arr.shape), 1, 2000).astype(np.uint16)
        with rio.open(
            self.pan, "w", driver="ENVI", width=256, height=256, count=1,
            dtype="uint16", crs=32650, transform=self.tr5,
        ) as ds:
            ds.write(pan_arr, 1)
        _append_hdr(self.pan, [
            "wavelength units = Micrometers",
            "wavelength = {0.65}",
        ])

        # 5) 3-band uint8 RGB GeoTIFF
        self.rgb_u8 = root / "rgb_u8.tif"
        rgb = np.stack([
            np.clip(ms_arr[2] / 3.0, 0, 255).astype(np.uint8),
            np.clip(ms_arr[1] / 3.0, 0, 255).astype(np.uint8),
            np.clip(ms_arr[0] / 3.0, 0, 255).astype(np.uint8),
        ])
        with rio.open(
            self.rgb_u8, "w", driver="GTiff", width=128, height=128, count=3,
            dtype="uint8", crs=32650, transform=self.tr10,
        ) as ds:
            ds.write(rgb)

        # 6) Single-band float32 DEM GeoTIFF (smooth ridge)
        self.dem = root / "dem.tif"
        yy, xx = np.mgrid[0:128, 0:128]
        dem_arr = (
            120.0
            + 60.0 * np.exp(-((xx - 64.0) ** 2 + (yy - 64.0) ** 2) / (2.0 * 28.0**2))
            + 10.0 * np.sin(xx / 10.0)
            + 8.0 * np.cos(yy / 12.0)
        ).astype(np.float32)
        with rio.open(
            self.dem, "w", driver="GTiff", width=128, height=128, count=1,
            dtype="float32", crs=32650, transform=self.tr10,
        ) as ds:
            ds.write(dem_arr, 1)

        # 7) Single-band uint16 raster (for texture/filters/thresholds)
        self.gray = root / "gray.tif"
        g_arr = ms_arr[2].copy()
        g_arr[20, 20] = 900
        g_arr[40:60, 40:60] += 150
        with rio.open(
            self.gray, "w", driver="GTiff", width=128, height=128, count=1,
            dtype="uint16", crs=32650, transform=self.tr10,
        ) as ds:
            ds.write(g_arr, 1)

        # 8) Binary 0/1 mask GeoTIFF
        self.binary = root / "binary.tif"
        b_arr = np.zeros((128, 128), dtype=np.uint8)
        b_arr[24:96, 24:96] = 1
        b_arr[50:60, 50:60] = 0
        b_arr[10:15, 10:15] = 1
        with rio.open(
            self.binary, "w", driver="GTiff", width=128, height=128, count=1,
            dtype="uint8", crs=32650, transform=self.tr10,
        ) as ds:
            ds.write(b_arr, 1)

        # 9) Classification ENVI rasters (cls1 & cls2) with proper ENVI Classification header
        self.cls1 = root / "cls1.dat"
        self.cls2 = root / "cls2.dat"
        c1 = np.full((128, 128), 1, dtype=np.uint8)
        c1[40:95, 20:80] = 2
        c1[10:35, 80:120] = 3
        c1[0:8, 0:8] = 0
        c1[60:62, 60:62] = 3  # tiny patch for sieving/smoothing
        c2 = c1.copy()
        c2[50:80, 60:95] = 3
        c2[15:40, 20:55] = 2
        for path, arr in ((self.cls1, c1), (self.cls2, c2)):
            with rio.open(
                path, "w", driver="ENVI", width=128, height=128, count=1,
                dtype="uint8", crs=32650, transform=self.tr10, nodata=0,
            ) as ds:
                ds.write(arr, 1)
            _append_hdr(path, [
                "file type = ENVI Classification",
                "classes = 4",
                "class names = {Unclassified, Crop, Urban, Water}",
                "class lookup = {0, 0, 0, 238, 192, 76, 206, 104, 85, 49, 138, 202}",
            ])

        # 10) Vector polygon (GeoJSON + Shapefile) inside ms footprint
        poly = Polygon([
            (403150.0, 4322850.0),
            (403850.0, 4322850.0),
            (403850.0, 4322150.0),
            (403150.0, 4322150.0),
            (403150.0, 4322850.0),
        ])
        self.vector_gj = root / "aoi.geojson"
        self.vector_shp = root / "aoi.shp"
        gdf = gpd.GeoDataFrame({"id": [1], "name": ["AOI"]}, geometry=[poly], crs="EPSG:32650")
        gdf.to_file(self.vector_gj, driver="GeoJSON")
        gdf.to_file(self.vector_shp)

        # 11) 6-band reflectance ENVI raster (for Fmask / cloud mask tasks)
        self.refl6 = root / "refl6.dat"
        r6 = np.clip(rng.uniform(0.05, 0.35, (6, 128, 128)), 0.01, 0.99).astype(np.float32)
        r6[:, :24, :24] = 0.82  # bright cloud corner
        with rio.open(
            self.refl6, "w", driver="ENVI", width=128, height=128, count=6,
            dtype="float32", crs=32650, transform=self.tr10, nodata=0.0,
        ) as ds:
            ds.write(r6)
        _append_hdr(self.refl6, [
            "wavelength units = Micrometers",
            "wavelength = {0.48, 0.56, 0.66, 0.84, 1.65, 2.22}",
            "data reflectance gain values = {1, 1, 1, 1, 1, 1}",
            "data reflectance offset values = {0, 0, 0, 0, 0, 0}",
            "solar irradiance = {1957, 1826, 1554, 1036, 215, 80}",
            "sun elevation = 55.0",
            "acquisition time = 2024-05-30T03:00:00Z",
        ])

        # 12) Real small GF-1 RPC window copy (read-only source, isolated copy in temp dir)
        self.rpc_src: Path | None = None
        gf1_candidates = list(Path(r"D:\AI项目\挑战杯2016").glob("GF1*/*.tiff"))
        if gf1_candidates:
            gf1_tif = gf1_candidates[0]
            gf1_rpb = gf1_tif.with_suffix(".rpb")
            if gf1_tif.is_file() and gf1_rpb.is_file():
                import re as _re
                rpc_dst = root / "gf1_rpc_win.tif"
                rpb_dst = root / "gf1_rpc_win.rpb"
                row_off, col_off = 3000, 3000
                with rio.open(gf1_tif) as src:
                    win = rio.windows.Window(col_off, row_off, 512, 512)
                    data_win = src.read(window=win)
                    with rio.open(
                        rpc_dst, "w", driver="GTiff", width=512, height=512,
                        count=src.count, dtype=src.dtypes[0],
                    ) as dst:
                        dst.write(data_win)
                rpb_text = gf1_rpb.read_text(encoding="utf-8", errors="replace")
                def _shift(m):
                    key, val = m.group(1), float(m.group(2))
                    delta = row_off if "line" in key.lower() else col_off
                    return f"{key} = {val - delta:.6f}"
                rpb_text = _re.sub(r"(lineOffset|sampOffset)\s*=\s*([+-]?[0-9.]+)", _shift, rpb_text)
                rpb_dst.write_text(rpb_text, encoding="utf-8")
                self.rpc_src = rpc_dst

        # 12b) Tiny global/regional EPSG:4326 DEM covering the GF-1 RPC window
        self.rpc_dem = root / "rpc_dem.tif"
        with rio.open(
            self.rpc_dem, "w", driver="GTiff", width=32, height=32, count=1,
            dtype="float32", crs=4326,
            transform=rio.transform.from_bounds(114.0, 38.0, 117.0, 41.0, 32, 32),
        ) as dst:
            dst.write(np.full((32, 32), 20.0, dtype=np.float32), 1)

        # 13) ENVI ROI XML with two classes inside ms footprint
        self.roi_xml = root / "rois.xml"
        wkt = rio.CRS.from_epsg(32650).to_wkt("WKT1_ESRI")
        self.roi_xml.write_text(
            f"""<?xml version="1.0" encoding="UTF-8"?>
<RegionsOfInterest version="1.1">
  <Region name="Crop" color="238,192,76">
    <GeometryDef>
      <CoordSysStr>{wkt}</CoordSysStr>
      <Polygon>
        <Exterior>
          <LinearRing>
            <Coordinates>403100 4322900 403500 4322900 403500 4322500 403100 4322500 403100 4322900</Coordinates>
          </LinearRing>
        </Exterior>
      </Polygon>
    </GeometryDef>
  </Region>
  <Region name="Water" color="49,138,202">
    <GeometryDef>
      <CoordSysStr>{wkt}</CoordSysStr>
      <Polygon>
        <Exterior>
          <LinearRing>
            <Coordinates>403700 4322300 404100 4322300 404100 4321900 403700 4321900 403700 4322300</Coordinates>
          </LinearRing>
        </Exterior>
      </Polygon>
    </GeometryDef>
  </Region>
</RegionsOfInterest>
""",
            encoding="utf-8",
        )


def build_case(name: str, fx: Fixtures) -> tuple[Path, dict[str, Any], Path | None, Path | None]:
    """Return (source, params, secondary, vector) for a given ENVI task name."""
    # Exact 4-band mean/cov/std stats for classifiers & spectral unmixing (IDL nested array shapes)
    # IDL JSON order matches template dimensions:
    # MEAN / ENDMEMBERS [n_bands, n_classes] or [n_classes, n_bands]: here 2 classes x 4 bands
    mean_2x4 = [
        [220.0, 170.0, 210.0, 420.0],
        [260.0, 170.0, 160.0, 60.0],
    ]
    cov_2x4x4 = [
        [
            [400.0, 0.0, 0.0, 0.0],
            [0.0, 400.0, 0.0, 0.0],
            [0.0, 0.0, 400.0, 0.0],
            [0.0, 0.0, 0.0, 400.0],
        ],
        [
            [400.0, 0.0, 0.0, 0.0],
            [0.0, 400.0, 0.0, 0.0],
            [0.0, 0.0, 400.0, 0.0],
            [0.0, 0.0, 0.0, 400.0],
        ],
    ]
    std_2x4 = [
        [20.0, 20.0, 20.0, 20.0],
        [20.0, 20.0, 20.0, 20.0],
    ]
    endmembers_2x4 = mean_2x4
    spectrum_4 = [220.0, 170.0, 210.0, 420.0]

    # Atmospheric / calibration
    if name in ("QUAC", "QUACDuBatch"):
        return fx.quac_ms, {}, None, None
    if name in ("RadiometricCalibration", "RadiometricCalibrationDuBatch"):
        return fx.ms, {}, None, None
    if name == "IARReflectanceCorrection":
        return fx.ms, {}, None, None
    if name == "DarkSubtractionCorrection":
        return fx.ms, {"VALUES": [10.0, 10.0, 10.0, 10.0]}, None, None
    if name == "FlatFieldCorrection":
        return fx.ms, {"MEAN": [150.0, 150.0, 150.0, 150.0]}, None, None
    if name in ("CalculateCloudMaskForProduct", "CalculateCloudMaskUsingFmask"):
        return fx.refl6, {}, None, None
    if name == "RadarBackscatter":
        return fx.ms, {}, None, None
    if name == "RPCOrthorectification":
        return (fx.rpc_src or fx.ms), {}, fx.rpc_dem, None
    if name == "RPCOrthorectificationDuBatch":
        return (fx.rpc_src or fx.ms), {"output_mss_pixel_size": 16.0}, None, None

    # Classification & post-processing
    if name in (
        "ClassificationAggregation", "ClassificationClumping", "ClassificationSieving",
        "ClassificationSmoothing", "LabelRegions", "LabelEntropyTexture",
    ):
        return fx.cls1, {}, None, None
    if name == "BufferZone":
        return fx.cls1, {"CLASS_NAME": ["Water"]}, None, None
    if name == "ThematicChange":
        return fx.cls1, {}, fx.cls2, None
    if name == "ISODATAClassification":
        return fx.ms, {"NUMBER_OF_CLASSES": 3, "ITERATIONS": 5}, None, None
    if name == "MahalanobisDistanceClassification":
        return fx.ms, {"MEAN": mean_2x4, "COVARIANCE": cov_2x4x4, "CLASS_PIXEL_COUNT": [4000, 4000]}, None, None
    if name == "MaximumLikelihoodClassification":
        return fx.ms, {"MEAN": mean_2x4, "COVARIANCE": cov_2x4x4}, None, None
    if name == "MinimumDistanceClassification":
        return fx.ms, {"MEAN": mean_2x4, "STDDEV": std_2x4}, None, None
    if name == "SpectralAngleMapperClassification":
        return fx.ms, {"MEAN": mean_2x4}, None, None
    if name == "ColorSliceClassification":
        return fx.gray, {}, None, None
    if name == "ChangeThresholdClassification":
        return fx.gray, {"INCREASE_THRESHOLD": 250.0}, None, None
    if name in ("AutoChangeThresholdClassification", "PercentThresholdClassification"):
        return fx.gray, {}, None, None
    if name == "ROIToClassification":
        return fx.ms, {}, None, fx.roi_xml
    if name == "TrainRandomForestModelTask":
        return fx.ms, {"number_of_trees": 20}, None, fx.roi_xml

    # Morphological & binary / mask
    if name == "BinaryMorphologicalFilter":
        return fx.binary, {"METHOD": "Dilate"}, None, None
    if name == "GrayscaleMorphologicalFilter":
        return fx.gray, {"METHOD": "Erode"}, None, None
    if name == "MaskRaster":
        return fx.ms, {"DATA_IGNORE_VALUE": 0}, fx.binary, None
    if name == "DataValuesMaskRaster":
        return fx.gray, {"INPUT_MASK_DATA_VALUES": [[0.0, 100.0]], "DATA_IGNORE_VALUE": -1.0}, None, None
    if name == "ROIMaskRaster":
        return fx.ms, {"DATA_IGNORE_VALUE": 0}, None, fx.roi_xml
    if name == "VectorMaskRaster":
        return fx.ms, {"DATA_IGNORE_VALUE": 0}, None, fx.vector_shp
    if name == "GenerateMaskFromVector":
        return fx.ms, {}, None, fx.vector_shp

    # Pan sharpening
    if name in (
        "GramSchmidtPanSharpening", "NNDiffusePanSharpening", "PCPanSharpening",
        "ENVI_Gram_Schmidt_Pan_Sharpening_Classic_Task", "PanSharpening4ServerDuBatch",
    ):
        return fx.ms, {}, fx.pan, None
    if name in ("PanSharpeningDuBatch", "PanSharpeningAutoMatching4Server"):
        return fx.ms, {}, fx.pan, None

    # Pairwise image tasks
    if name in ("ImageBandDifference", "ImageIntersection", "RadiometricNormalization", "SAMImageDifference"):
        return fx.ms, {}, fx.ms_sec, None
    if name == "ImageRegistrationDuBatch":
        return fx.ms, {}, fx.ms_sec, None
    if name in ("BuildBandStack", "BuildLayerStack", "BuildMetaspatialRaster", "BuildMosaicRaster"):
        return fx.ms, {}, fx.ms_sec, None
    if name == "BuildIrregularGridMetaspatialRaster":
        return fx.ms, {"TILE_SIZE": [128, 128], "OFFSETS": [[[0, 128]], [[0, 0]]]}, fx.ms_sec, None

    # Spectral & unmixing / target detection
    if name == "SpectralIndex":
        return fx.ms, {"INDEX": "NDVI"}, None, None
    if name in ("SpectralIndices", "SpectralIndicesDuBatch"):
        return fx.ms, {"index" if name.endswith("DuBatch") else "INDEX": ["NDVI", "SAVI"]}, None, None
    if name in ("LinearSpectralUnmixing", "MatchedFilter", "MixtureTunedMatchedFilter"):
        return fx.ms, {"ENDMEMBERS": endmembers_2x4}, None, None
    if name in (
        "SpectralAdaptiveCoherenceEstimator",
        "SpectralAdaptiveCoherenceEstimatorUsingSubspaceBackgroundStatistics",
    ):
        return fx.ms, {"SPECTRA": spectrum_4}, None, None
    if name in ("RXAnomalyDetection", "PixelPurityIndex", "VegetationSuppression"):
        return fx.ms, {}, None, None

    # Terrain / DEM
    if name in ("TopographicFeatures", "TopographicModeling"):
        return fx.dem, {}, None, None
    if name == "RasterViewshed":
        return fx.dem, {"PIXEL_LOCATION": [64.0, 64.0], "HEIGHT": [10.0], "RANGE": [400.0]}, None, None

    # Subset / dice / reproject / resample / geometry
    if name == "SubsetRaster":
        return fx.ms, {"SUB_RECT": [10, 10, 73, 73], "BANDS": [0, 2]}, None, None
    if name == "GeographicSubsetRaster":
        return fx.ms, {"SUB_RECT": [403100.0, 4322200.0, 403900.0, 4322900.0]}, None, None
    if name == "DiceRasterByDistance":
        return fx.ms, {"TILE_DISTANCE": 640.0, "DISTANCE_UNITS": "Meters"}, None, None
    if name == "DiceRasterByPixel":
        return fx.ms, {"NUMBER_OF_X_PIXELS": 64, "NUMBER_OF_Y_PIXELS": 64}, None, None
    if name == "DiceRasterBySubrects":
        return fx.ms, {"SUBRECT_ARRAY": [[0, 0, 63, 63], [64, 64, 127, 127]], "SUBRECT_NAMES": ["tile1", "tile2"]}, None, None
    if name == "DiceRasterByTileCount":
        return fx.ms, {"NUMBER_OF_X_TILES": 2, "NUMBER_OF_Y_TILES": 2}, None, None
    if name == "DiceRasterByVector":
        return fx.ms, {}, None, fx.vector_shp
    if name in ("SubsetRasterByVectorDuBatch", "SubsetRasterByVectorsDuBatch"):
        return fx.ms, {}, None, fx.vector_shp
    if name == "ReprojectRaster":
        return fx.ms, {"COORD_SYS": 4326}, None, None
    if name == "ReprojectRasterDuBatch":
        return fx.ms, {"coord_sys": 4326}, None, None
    if name == "DimensionsResampleRaster":
        return fx.ms, {"DIMENSIONS": [64, 64]}, None, None
    if name == "PixelScaleResampleRaster":
        return fx.ms, {"PIXEL_SCALE": [2.0, 2.0]}, None, None
    if name == "MappingResampleRaster":
        return fx.ms, {"COLUMN_MAPPING": [float(i) for i in range(128)], "ROW_MAPPING": [float(i) for i in range(128)]}, None, None
    if name in ("RegridRaster", "MirrorRaster", "TransposeRaster"):
        return fx.ms, {}, None, None

    # Stretch / clip / color
    if name in (
        "EqualizationStretchRaster", "GaussianStretchRaster",
        "LinearRangeStretchRaster", "LogStretchRaster", "RootStretchRaster",
    ):
        return fx.gray, {"MIN": [100.0], "MAX": [300.0]}, None, None
    if name in ("HighClipRaster", "LowClipRaster"):
        return fx.gray, {"THRESHOLD": [200.0]}, None, None
    if name in ("BinaryGTThresholdRaster", "BinaryLTThresholdRaster"):
        return fx.gray, {"THRESHOLD": [180.0]}, None, None
    if name == "BinaryAutomaticThresholdRaster":
        return fx.gray, {}, None, None
    if name in ("LinearPercentStretchRaster", "OptimizedLinearStretchRaster"):
        return fx.gray, {}, None, None
    if name == "RGBtoHSIRaster":
        return fx.rgb_u8, {}, None, None

    # Math / gain / convolution / metadata / export
    if name == "ApplyGainOffset":
        return fx.ms, {"GAIN": [1.0, 1.0, 1.0, 1.0], "OFFSET": [10.0, 10.0, 10.0, 10.0]}, None, None
    if name == "BandMathDuBatch":
        return fx.ms, {"bandmath_exp": "b1 + 10"}, None, None
    if name == "PixelwiseBandMathRaster":
        return fx.ms, {"EXPRESSION": "b1 + b2"}, None, None
    if name == "CastRaster":
        return fx.gray, {"DATA_TYPE": "float"}, None, None
    if name == "ConvertInterleave":
        return fx.ms, {"INTERLEAVE": "BIL"}, None, None
    if name == "RasterConvolution":
        return fx.gray, {"KERNEL": [[0.0, -1.0, 0.0], [-1.0, 5.0, -1.0], [0.0, -1.0, 0.0]]}, None, None
    if name == "SetRasterMetadata":
        return fx.ms, {
            "ncolumns": 128, "nrows": 128, "nbands": 4,
            "interleave": "BSQ", "byte_order": "Host (Intel)", "data_type": "Unsigned Integer",
        }, None, None
    if name == "EditRasterMetadata":
        return fx.ms, {}, None, None
    if name == "ExportRasterToPNG":
        return fx.rgb_u8, {}, None, None
    if name in ("ExportRasterToTIFF", "ExportRasterToENVI", "ExportRasterToNITF20", "ExportRasterToNITF21", "ExportRasterToNSIF10"):
        return fx.rgb_u8, {}, None, None

    # Textures / filters / transforms / segmentation / default single-raster tasks
    if name in ("FirstOrderEntropyTexture", "RankStrengthTexture"):
        return fx.gray, {}, None, None
    if name in ("ForwardICATransform", "ForwardMNFTransform", "ForwardPCATransform", "FXSegmentation", "PixelStatistics"):
        return fx.ms, {}, None, None

    return fx.gray, {}, None, None
