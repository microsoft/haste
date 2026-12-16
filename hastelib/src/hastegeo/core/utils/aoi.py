# Copyright (c) Microsoft Corporation. All rights reserved.
# Licensed under the MIT License.

"""Helpers for deriving an area-of-interest polygon from a GeoTIFF.

Used by the imageryprep workflow to produce the bounding polygon that the
Overture Maps building-footprint download is filtered by. Originally lived
as the standalone script ``docker/training/code/extract_data_mask_from_geotiff.py``
in the inference workflow; lifted here so the imageryprep workflow can
generate footprints once per image layer.
"""

from __future__ import annotations

import json
import logging
import os
import tempfile
from typing import Optional, Tuple

import numpy as np
import rasterio
import rasterio.features
import shapely.geometry

from .gdal_security import harden_gdal

# Harden GDAL drivers before any rasterio read (GDAL CVE compensating
# control — docs/known-vulnerabilities.md Root Cause C).
harden_gdal()

logger = logging.getLogger(__name__)


def extract_aoi_polygon(
    cog_path: str,
    *,
    simplify_tolerance_meters: float = 10.0,
) -> shapely.geometry.Polygon:
    """Extract the largest valid-data polygon from a GeoTIFF, in EPSG:4326.

    The valid-data mask is built from pixels that are non-zero in any band
    (matching the original ``extract_data_mask_from_geotiff.py`` semantics).
    When multiple disconnected valid regions exist, the largest by area is
    chosen. The exterior ring is simplified by approximately
    ``simplify_tolerance_meters`` meters and any interior holes are dropped.

    The returned polygon is in EPSG:4326 regardless of the input CRS.

    Args:
        cog_path: Path to a readable GeoTIFF (typically the post-event mosaic).
        simplify_tolerance_meters: Douglas-Peucker tolerance applied to the
            exterior ring before reprojection. Defaults to 10 m.

    Returns:
        ``shapely.geometry.Polygon`` of the largest valid-data region in
        EPSG:4326.

    Raises:
        ValueError: If no valid-data region can be derived.
    """
    import fiona.transform

    largest_shape = None
    region_count = 0
    # Keep full-resolution connectivity without retaining a scene-sized array.
    with (
        tempfile.TemporaryDirectory(prefix="haste-aoi-") as directory,
        rasterio.Env(GDAL_CACHEMAX=64 * 1024 * 1024),
        rasterio.open(cog_path) as source,
    ):
        crs = source.crs.to_string()
        mask_path = os.path.join(directory, "valid.tif")
        with rasterio.open(
            mask_path,
            "w",
            driver="GTiff",
            width=source.width,
            height=source.height,
            count=1,
            dtype="uint8",
            crs=source.crs,
            transform=source.transform,
            tiled=True,
            blockxsize=256,
            blockysize=256,
            BIGTIFF="IF_SAFER",
        ) as mask_dataset:
            for _, window in mask_dataset.block_windows(1):
                valid = np.zeros(
                    (int(window.height), int(window.width)), dtype=bool
                )
                for band in source.indexes:
                    valid |= source.read(band, window=window) != 0
                mask_dataset.write(valid.astype(np.uint8), 1, window=window)

        with rasterio.open(mask_path) as mask_dataset:
            mask_band = rasterio.band(mask_dataset, 1)
            for geom, _ in rasterio.features.shapes(
                mask_band,
                mask=mask_band,
                transform=source.transform,
            ):
                shape = shapely.geometry.shape(geom)
                region_count += 1
                if largest_shape is None or shape.area > largest_shape.area:
                    largest_shape = shape

    if largest_shape is None:
        raise ValueError(
            f"No valid-data regions found in {cog_path} (mask is all zero)."
        )

    if region_count > 1:
        logger.warning(
            "Found %d valid-data regions in %s; choosing largest by area.",
            region_count,
            cog_path,
        )
    # Drop any holes — we only want the outer footprint
    exterior_shape = shapely.geometry.Polygon(largest_shape.exterior.coords)

    if crs == "EPSG:4326":
        # 1 degree lat ≈ 111,139 m
        simplified = exterior_shape.simplify(
            simplify_tolerance_meters / 111_139.0
        )
        return simplified

    simplified = exterior_shape.simplify(simplify_tolerance_meters)
    geom_4326 = fiona.transform.transform_geom(
        crs, "EPSG:4326", shapely.geometry.mapping(simplified)
    )
    return shapely.geometry.shape(geom_4326)


def aoi_bbox_from_cog(
    cog_path: str,
) -> Tuple[float, float, float, float]:
    """Return the EPSG:4326 bounding box of the AOI polygon as (xmin, ymin, xmax, ymax)."""
    polygon = extract_aoi_polygon(cog_path)
    return polygon.bounds


def save_polygon_as_geojson(
    polygon: shapely.geometry.base.BaseGeometry,
    output_path: str,
    *,
    properties: Optional[dict] = None,
) -> str:
    """Write a shapely geometry to disk as a single-feature GeoJSON.

    The output is a FeatureCollection with one Feature whose geometry is
    ``polygon`` (assumed already in EPSG:4326) and whose properties are
    ``properties`` (defaults to ``{}``). Used by the imageryprep workflow
    to persist the AOI polygon so the UI can offer it as a downloadable
    "valid area mask" artifact.

    Args:
        polygon: A shapely geometry in EPSG:4326.
        output_path: Where to write the .geojson file.
        properties: Optional dict of feature properties. Defaults to ``{}``.

    Returns:
        ``output_path`` for caller convenience.
    """
    feature = {
        "type": "Feature",
        "geometry": shapely.geometry.mapping(polygon),
        "properties": properties or {},
    }
    fc = {"type": "FeatureCollection", "features": [feature]}
    with open(output_path, "w") as f:
        json.dump(fc, f)
    return output_path
