# Copyright (c) Microsoft Corporation. All rights reserved.
# Licensed under the MIT License.

"""Tests for hastegeo.core.utils.aoi helpers."""

import json
import os
import tempfile
import unittest
from unittest.mock import MagicMock, patch

import numpy as np
import rasterio
import rasterio.warp
import shapely.geometry
from hastegeo.core.utils.aoi import (
    extract_aoi_polygon,
    save_polygon_as_geojson,
)


class TestExtractAoiPolygon(unittest.TestCase):
    def test_reads_bounded_windows_and_preserves_connected_regions(
        self,
    ) -> None:
        data = np.zeros((2, 600, 700), dtype=np.uint8)
        data[1, 100:550, 100:650] = 1
        data[:, 200:250, 200:250] = 0
        data[0, 0:20, 0:20] = 1
        transform = rasterio.transform.from_origin(85, 29, 0.001, 0.001)
        real_open = rasterio.open
        windows = []

        def guarded_open(path: str, *args, **kwargs):
            dataset = real_open(path, *args, **kwargs)
            if str(path) != image_path or args or kwargs:
                return dataset
            guarded = MagicMock(wraps=dataset)
            guarded.__enter__.return_value = guarded
            guarded.__exit__.side_effect = dataset.__exit__
            guarded.indexes = dataset.indexes
            guarded.crs = dataset.crs
            guarded.transform = dataset.transform
            guarded.width = dataset.width
            guarded.height = dataset.height

            def read(band: int, *, window):
                self.assertLessEqual(window.width, 256)
                self.assertLessEqual(window.height, 256)
                windows.append(window)
                return dataset.read(band, window=window)

            guarded.read.side_effect = read
            return guarded

        with tempfile.TemporaryDirectory() as directory:
            image_path = os.path.join(directory, "source.tif")
            with real_open(
                image_path,
                "w",
                driver="GTiff",
                width=700,
                height=600,
                count=2,
                dtype="uint8",
                crs="EPSG:4326",
                transform=transform,
            ) as dataset:
                dataset.write(data)
            with patch(
                "hastegeo.core.utils.aoi.rasterio.open",
                side_effect=guarded_open,
            ):
                polygon = extract_aoi_polygon(image_path)
        self.assertTrue(windows)
        expected = shapely.geometry.box(85.1, 28.45, 85.65, 28.9)
        self.assertTrue(
            polygon.equals_exact(expected, 1e-8)
            or polygon.symmetric_difference(expected).area < 1e-10
        )
        self.assertEqual(len(polygon.interiors), 0)

    def test_projected_image_returns_geographic_bounds(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, "projected.tif")
            transform = rasterio.transform.from_origin(500000, 3100000, 10, 10)
            with rasterio.open(
                path,
                "w",
                driver="GTiff",
                width=300,
                height=300,
                count=1,
                dtype="uint8",
                crs="EPSG:32645",
                transform=transform,
            ) as dataset:
                dataset.write(np.ones((1, 300, 300), dtype=np.uint8))
            polygon = extract_aoi_polygon(path)
        expected = rasterio.warp.transform_bounds(
            "EPSG:32645",
            "EPSG:4326",
            500000,
            3097000,
            503000,
            3100000,
        )
        for actual, bound in zip(polygon.bounds, expected):
            self.assertAlmostEqual(actual, bound, places=5)

    def test_zero_image_has_no_valid_region(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, "empty.tif")
            with rasterio.open(
                path,
                "w",
                driver="GTiff",
                width=32,
                height=32,
                count=1,
                dtype="uint8",
                crs="EPSG:4326",
                transform=rasterio.transform.from_origin(85, 29, 0.01, 0.01),
            ) as dataset:
                dataset.write(np.zeros((1, 32, 32), dtype=np.uint8))
            with self.assertRaisesRegex(ValueError, "all zero"):
                extract_aoi_polygon(path)


class TestSavePolygonAsGeojson(unittest.TestCase):
    """Unit tests for ``save_polygon_as_geojson``."""

    def _polygon(self):
        return shapely.geometry.Polygon(
            [(-1.0, 0.0), (1.0, 0.0), (1.0, 1.0), (-1.0, 1.0)]
        )

    def test_writes_featurecollection_with_polygon_geometry(self):
        with tempfile.TemporaryDirectory() as tmp:
            out = os.path.join(tmp, "mask.geojson")
            returned = save_polygon_as_geojson(self._polygon(), out)
            self.assertEqual(returned, out)
            self.assertTrue(os.path.exists(out))

            with open(out) as f:
                fc = json.load(f)

            self.assertEqual(fc["type"], "FeatureCollection")
            self.assertEqual(len(fc["features"]), 1)
            feat = fc["features"][0]
            self.assertEqual(feat["type"], "Feature")
            self.assertEqual(feat["geometry"]["type"], "Polygon")
            # First coordinate matches what we passed in.
            ring = feat["geometry"]["coordinates"][0]
            self.assertEqual(ring[0], [-1.0, 0.0])
            self.assertEqual(feat["properties"], {})

    def test_properties_are_written_when_provided(self):
        with tempfile.TemporaryDirectory() as tmp:
            out = os.path.join(tmp, "mask.geojson")
            save_polygon_as_geojson(
                self._polygon(),
                out,
                properties={"source": "post_event_mosaic"},
            )
            with open(out) as f:
                fc = json.load(f)
            self.assertEqual(
                fc["features"][0]["properties"]["source"],
                "post_event_mosaic",
            )


if __name__ == "__main__":
    unittest.main()
