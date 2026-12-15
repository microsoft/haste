# Copyright (c) Microsoft Corporation. All rights reserved.
# Licensed under the MIT License.
import os
import unittest
from unittest.mock import MagicMock, patch
from urllib.parse import parse_qs, quote, urlparse

from hastegeo.core.config import Config
from hastegeo.core.models.projects import (
    ImageLayer,
    LabelProject,
    Model,
    Project,
)
from hastegeo.core.processors.labels import (
    LabelTaskGenerator,
    materialize_label_project_urls,
)
from hastegeo.core.processors.metadata import MetadataProcessor
from hastegeo.core.processors.visualizer import build_visualizer


class TestLabelMaterialization(unittest.TestCase):
    def setUp(self) -> None:
        self.layer = ImageLayer(
            projectId="p1",
            imageLayerId="layer1",
            postEventProcessedImageryUrl=(
                "https://acct.blob.core.windows.net/data/post.tif"
            ),
        )
        self.label = {
            "projectId": "p1",
            "imageLayerId": "layer1",
            "imagery": {
                "tileUrl": "https://untrusted.example/?url=some-other-project",
                "bounds": [1, 2, 3, 4],
            },
        }

    def test_rebuilds_tiles_from_trusted_layer_without_mutation(self) -> None:
        with patch(
            "hastegeo.core.processors.labels.sign_project_raster_url",
            side_effect=lambda url, *_args: (
                f"{url}?sig=fresh" if url else None
            ),
        ) as signer:
            result = materialize_label_project_urls(
                self.label, self.layer, "/api/titiler/"
            )
        tile = result["imagery"]["tileUrl"]
        self.assertTrue(tile.startswith("/api/titiler/cog/tiles/"))
        self.assertEqual(
            parse_qs(urlparse(tile).query)["url"],
            [f"{self.layer.postEventProcessedImageryUrl}?sig=fresh"],
        )
        self.assertEqual(result["imagery"]["preEventTileUrl"], "")
        self.assertEqual(result["imagery"]["bounds"], [1, 2, 3, 4])
        self.assertIn("untrusted", self.label["imagery"]["tileUrl"])
        self.assertEqual(
            signer.call_args.args[1:],
            ("p1", "blob"),
        )

    def test_wrong_project_or_layer_fails_before_signing(self) -> None:
        for field in ("projectId", "imageLayerId"):
            with self.subTest(field=field), patch(
                "hastegeo.core.processors.labels.sign_project_raster_url"
            ) as signer:
                with self.assertRaises(ValueError):
                    materialize_label_project_urls(
                        {**self.label, field: "another"},
                        self.layer,
                        "/api/titiler/",
                    )
                signer.assert_not_called()

    def test_local_filesystem_source_does_not_require_blob_configuration(
        self,
    ) -> None:
        self.layer.postEventProcessedImageryUrl = "/data/project/image.tif"
        result = materialize_label_project_urls(
            self.label, self.layer, "/api/titiler/", "local"
        )
        self.assertEqual(
            parse_qs(urlparse(result["imagery"]["tileUrl"]).query)["url"],
            ["/data/project/image.tif"],
        )

    def test_local_label_generation_opens_the_filesystem_path(self) -> None:
        self.layer.postEventProcessedImageryUrl = "/data/project/image.tif"
        config = Config()
        config.storage_type = "local"
        dataset = MagicMock()
        dataset.bounds = (0, 0, 1, 1)
        dataset.crs.to_epsg.return_value = 4326
        with patch(
            "hastegeo.core.processors.labels.rasterio.open"
        ) as raster_open:
            raster_open.return_value.__enter__.return_value = dataset
            LabelTaskGenerator(self.layer, config).generate_task_files()
        raster_open.assert_called_once_with("/data/project/image.tif")

    def test_local_visualizer_uses_the_filesystem_source(self) -> None:
        self.layer.postEventProcessedImageryUrl = "/data/project/image.tif"
        result = build_visualizer(
            Model(projectId="p1", imageLayerId="layer1", modelId="m1"),
            self.layer,
            Project(projectId="p1"),
            LabelProject(),
            "/tiles/",
            storage_type="local",
        )
        self.assertEqual(
            parse_qs(urlparse(result.postDisasterImagery.url).query)["url"],
            ["/data/project/image.tif"],
        )


class TestLabelPersistence(unittest.TestCase):
    def setUp(self) -> None:
        endpoint = "https://acct.blob.core.windows.net"
        self.source = f"{endpoint}/data/p1/post.tif"
        self.signed_tile = self._tile(f"{self.source}?sv=1&sig=response-token")
        self.label = {
            "projectId": "p1",
            "imageLayerId": "layer1",
            "imagery": {
                "tileUrl": self.signed_tile,
                "preEventTileUrl": self.signed_tile,
                "postEventTileUrl": self.signed_tile,
                "bounds": [1, 2, 3, 4],
            },
            "labels": [{"properties": {"primaryClass": "Damaged"}}],
        }
        env = patch.dict(
            os.environ,
            {"BLOB_ACCOUNT_URL": endpoint, "BLOB_CONTAINER": "data"},
            clear=True,
        )
        env.start()
        self.addCleanup(env.stop)
        client = patch("hastegeo.core.utils.blob.get_app_blob_service_client")
        client.start().return_value.url = endpoint
        self.addCleanup(client.stop)
        self.processor = MetadataProcessor.__new__(MetadataProcessor)
        self.processor.data_type = "labels"
        self.processor.storage = MagicMock()
        self.processor.storage.load_json_versioned.return_value = (None, None)

    @staticmethod
    def _tile(source: str) -> str:
        return (
            "/tiles/cog/tiles/WebMercatorQuad/{z}/{x}/{y}"
            f"?scale=1&url={quote(source, safe='')}&rescale=0,255"
        )

    def test_saving_response_label_strips_all_owned_tile_credentials(
        self,
    ) -> None:
        self.processor.save("labels-1", self.label)
        stored = self.processor.storage.save_json_if_version.call_args.args[2]
        for field in ("tileUrl", "preEventTileUrl", "postEventTileUrl"):
            self.assertEqual(stored["imagery"][field], self._tile(self.source))
        self.assertEqual(stored["labels"], self.label["labels"])
        self.assertEqual(stored["imagery"]["bounds"], [1, 2, 3, 4])
        self.assertEqual(self.label["imagery"]["tileUrl"], self.signed_tile)

    def test_partial_save_cleans_legacy_imagery_after_merging(self) -> None:
        self.processor.storage.load_json_versioned.return_value = (
            self.label,
            "revision",
        )
        self.processor.save("labels-1", {"labels": []})
        stored = self.processor.storage.save_json_if_version.call_args.args[2]
        self.assertEqual(stored["imagery"]["tileUrl"], self._tile(self.source))
        self.assertEqual(stored["labels"], [])
        self.assertEqual(self.label["imagery"]["tileUrl"], self.signed_tile)

    def test_save_preserves_external_source_credentials(self) -> None:
        provider_tile = self._tile(
            "https://provider.blob.core.windows.net/public/image.tif?sig=keep"
        )
        self.label["imagery"]["preEventTileUrl"] = provider_tile
        self.processor.save("labels-1", self.label)
        stored = self.processor.storage.save_json_if_version.call_args.args[2]
        self.assertEqual(stored["imagery"]["preEventTileUrl"], provider_tile)
        self.assertEqual(stored["imagery"]["tileUrl"], self._tile(self.source))

    def test_conditional_mutation_strips_owned_tile_credentials(self) -> None:
        self.processor.storage.load_json_versioned.return_value = (
            self.label,
            "revision",
        )
        self.processor.mutate("labels-1", lambda current: current)
        stored = self.processor.storage.save_json_if_version.call_args.args[2]
        self.assertEqual(stored["imagery"]["tileUrl"], self._tile(self.source))
        self.assertEqual(self.label["imagery"]["tileUrl"], self.signed_tile)
