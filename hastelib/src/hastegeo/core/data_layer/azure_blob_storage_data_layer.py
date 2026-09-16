# Copyright (c) Microsoft Corporation. All rights reserved.
# Licensed under the MIT License.
import hashlib
import json
import logging
import time
from contextlib import contextmanager
from threading import Lock

import yaml
from azure.core.exceptions import (
    HttpResponseError,
    ResourceExistsError,
    ResourceNotFoundError,
)
from azure.storage.blob import BlobBlock  # type: ignore

from ..utils.blob import (
    get_blob_service_client,
    get_cached_user_delegation_key,
)
from ..utils.blob_sas import DELEGATION_KEY_MARGIN, blob_read_sas
from ..utils.metadata import matches_metadata_type
from ..utils.parallel import parallel_map
from .abstract_data_layer import AbstractDataLayer
from .conditional import JsonDocument, read_blob_document, write_blob_document
from .json_merge import merge_blob_json

_INITIALIZED_CONTAINERS = set()
_INITIALIZED_CONTAINERS_LOCK = Lock()


class AzureBlobStorageDataLayer(AbstractDataLayer):
    _UPLOAD_COMPLETE = "haste_upload_complete"
    _UPLOAD_TOTAL_CHUNKS = "haste_upload_total_chunks"

    def __init__(
        self,
        account_url,
        container,
        connection_string,
        container_read_policy_name="image-r-policy",
        partition_key=None,
    ):
        super().__init__(partition_key)
        if connection_string:
            self.blob_service_client = get_blob_service_client(
                connection_string=connection_string
            )
            self.user_delegation_key = None
            self.account_key = self.blob_service_client.credential.account_key
            # On real Azure, sign with the app identity so the account key is
            # never needed to mint tokens. Azurite keeps the account key.
            self.identity_blob_service_client = (
                get_blob_service_client(account_url=account_url)
                if str(account_url or "").startswith("https://")
                else None
            )
        else:
            self.blob_service_client = get_blob_service_client(
                account_url=account_url
            )
            self.user_delegation_key = None
            self.account_key = None
            self.identity_blob_service_client = self.blob_service_client

        # Kept for call compatibility; no container policy is maintained, so
        # deleting the legacy one revokes old tokens for good.
        self.container_read_policy = container_read_policy_name
        self.container_client = self.blob_service_client.get_container_client(
            container
        )
        cache_key = (self.blob_service_client.url, container)
        with _INITIALIZED_CONTAINERS_LOCK:
            if cache_key not in _INITIALIZED_CONTAINERS:
                try:
                    self.container_client.create_container()
                    logging.info(
                        f"Container '{container}' created successfully."
                    )
                except ResourceExistsError:
                    logging.info(f"Container '{container}' already exists.")
                _INITIALIZED_CONTAINERS.add(cache_key)

    def get_file_path(
        self,
        identifier,
        data_type=None,
        data_format="json",
        extra_partition_keys=None,
    ):
        partition_keys = []
        if self.partition_key:
            partition_keys.append(self.partition_key)
        if extra_partition_keys and isinstance(extra_partition_keys, list):
            partition_keys += extra_partition_keys
        if extra_partition_keys and isinstance(extra_partition_keys, str):
            partition_keys.append(extra_partition_keys)

        data_type = data_type + "_" if data_type else ""

        if identifier.endswith("." + data_format):
            filename = f"{data_type}{identifier}"
        else:
            filename = f"{data_type}{identifier}.{data_format}"
        return (
            f'{"/".join(partition_keys)}/{filename}'
            if partition_keys
            else f"{filename}"
        )

    def get_file_remote_path(
        self,
        identifier=None,
        data_type=None,
        data_format="json",
        extra_partition_keys=None,
        check_exists=True,
        include_sas=True,
    ):
        blob_name = self.get_file_path(
            identifier,
            data_type,
            data_format=data_format,
            extra_partition_keys=extra_partition_keys,
        )
        blob_client = self.container_client.get_blob_client(blob_name)

        # ``check_exists=False`` skips the per-blob existence HEAD request. Use
        # it when the caller has already confirmed presence in bulk (e.g. via
        # ``list_identifiers``) — the token is signed locally for this blob,
        # so building the URL needs no request.
        if not check_exists or blob_client.exists():
            if not include_sas:
                return str(blob_client.url).split("?", 1)[0]
            account_key = self.account_key
            user_delegation_key = self.user_delegation_key
            if self.identity_blob_service_client is not None:
                account_key = None
                user_delegation_key = get_cached_user_delegation_key(
                    self.identity_blob_service_client,
                    min_remaining=DELEGATION_KEY_MARGIN,
                )
            sas_token = blob_read_sas(
                account_name=self.container_client.account_name,
                container_name=self.container_client.container_name,
                blob_name=blob_name,
                account_key=account_key,
                user_delegation_key=user_delegation_key,
            )

            sas_url = f"{blob_client.url}?{sas_token}"
            return str(sas_url)
        else:
            return None

    def save(
        self,
        identifier,
        data_type,
        data=None,
        data_file_path=None,
        data_format="json",
        extra_partition_keys=None,
    ):
        self.validate_data_input(data, data_file_path)

        if data_file_path:
            data = self.load_data_from_file(data_file_path)

        blob_name = self.get_file_path(
            identifier=identifier,
            data_type=data_type,
            data_format=data_format,
            extra_partition_keys=extra_partition_keys,
        )
        blob_client = self.container_client.get_blob_client(blob_name)
        if self.is_bytes(data):
            blob_client.upload_blob(data, overwrite=True)
        elif self.is_json(data):
            blob_client.upload_blob(
                json.dumps(data),
                overwrite=True,
                metadata=self._index_metadata(data_type, data),
            )
        elif self.is_yaml(data):
            logging.info("data is yaml, dumping to blob")
            blob_client.upload_blob(
                yaml.dump(data, default_flow_style=False), overwrite=True
            )
        else:
            raise ValueError(
                f"{self.__class__.__name__}.save: Unsupported data format. Only json, yaml and bytes are supported."
            )

    def load_json_versioned(
        self, identifier: str, data_type: str
    ) -> tuple[JsonDocument, str]:
        client = self.container_client.get_blob_client(
            self.get_file_path(identifier, data_type)
        )
        return read_blob_document(client)

    def save_json_if_version(
        self,
        identifier: str,
        data_type: str,
        data: JsonDocument,
        expected_version: str | None,
    ) -> None:
        client = self.container_client.get_blob_client(
            self.get_file_path(identifier, data_type)
        )
        write_blob_document(
            client,
            data,
            expected_version,
            metadata=self._index_metadata(data_type, data),
        )

    def merge_json(
        self, identifier: str, data_type: str, fields: dict
    ) -> dict:
        blob = self.container_client.get_blob_client(
            self.get_file_path(identifier, data_type, "json")
        )
        return merge_blob_json(
            blob, fields, lambda data: self._index_metadata(data_type, data)
        )

    def save_chunk(
        self,
        identifier,
        data_type,
        data=None,
        data_file_path=None,
        data_format="tif",
        chunk_id=None,
        lease=None,
    ):
        self.validate_data_input(data, data_file_path)
        if data_file_path:
            with open(data_file_path, "rb") as chunk_file:
                data = chunk_file.read()
        if not isinstance(data, (bytes, bytearray)):
            raise ValueError("Chunk data must be bytes.")
        if chunk_id is None or int(chunk_id) < 0:
            raise ValueError("chunk_id must be a non-negative integer.")
        blob_client = self._chunk_blob_client(
            identifier, data_type, data_format
        )
        blob_client.stage_block(
            block_id=self._block_id(int(chunk_id)),
            data=bytes(data),
            length=len(data),
            lease=lease,
        )
        return str(blob_client.url)

    @staticmethod
    def _block_id(chunk_id: int) -> str:
        return hashlib.sha256(str(chunk_id).encode()).hexdigest()

    def _chunk_blob_client(self, identifier, data_type, data_format):
        return self.container_client.get_blob_client(
            self.get_file_path(identifier, data_type, data_format)
        )

    @contextmanager
    def chunk_upload_lock(self, identifier, data_type, data_format="tif"):
        client = self._chunk_blob_client(identifier, data_type, data_format)
        try:
            client.get_blob_properties()
        except ResourceNotFoundError:
            try:
                client.upload_blob(b"", overwrite=False)
            except ResourceExistsError:
                pass
        deadline = time.monotonic() + 30
        while True:
            try:
                lease = client.acquire_lease(lease_duration=60)
                break
            except HttpResponseError as error:
                if (
                    getattr(error, "error_code", None) != "LeaseAlreadyPresent"
                    or time.monotonic() >= deadline
                ):
                    raise
                time.sleep(0.25)
        try:
            yield lease
        finally:
            try:
                lease.release()
            except ResourceNotFoundError:
                pass

    def get_chunk_upload_state(
        self, identifier, data_type, data_format="tif", total_chunks=None
    ) -> dict:
        if total_chunks is None or not 0 < int(total_chunks) <= 2048:
            raise ValueError("total_chunks must be between 1 and 2048.")
        total_chunks = int(total_chunks)
        client = self._chunk_blob_client(identifier, data_type, data_format)
        try:
            properties = client.get_blob_properties()
            metadata = properties.metadata or {}
            if metadata.get(self._UPLOAD_COMPLETE) == "true":
                if metadata.get(self._UPLOAD_TOTAL_CHUNKS) != str(
                    total_chunks
                ):
                    raise ValueError(
                        "Completed upload has a different chunk count."
                    )
                return {
                    "complete": True,
                    "committed": [],
                    "missing": [],
                    "unexpected": [],
                    "total_size": properties.size or 0,
                    "output_url": self.get_file_remote_path(
                        identifier, data_type, data_format, include_sas=False
                    ),
                }
        except ResourceNotFoundError:
            pass
        try:
            committed, uncommitted = client.get_block_list(
                block_list_type="all"
            )
        except ResourceNotFoundError:
            committed, uncommitted = [], []
        expected = {
            self._block_id(index): index for index in range(total_chunks)
        }
        sizes = {
            expected[block.id]: int(block.size or 0)
            for block in uncommitted
            if block.id in expected
        }
        return {
            "complete": False,
            "committed": [block.id for block in committed],
            "missing": [
                index for index in range(total_chunks) if index not in sizes
            ],
            "unexpected": [
                block.id for block in uncommitted if block.id not in expected
            ],
            "total_size": sum(sizes.values()),
            "output_url": None,
        }

    def finalize_save(
        self,
        identifier,
        data_type,
        data_format="tif",
        data_file_path=None,
        total_chunks=None,
        lease=None,
    ):
        state = self.get_chunk_upload_state(
            identifier, data_type, data_format, total_chunks
        )
        if state["complete"]:
            return state["output_url"]
        if state["missing"] or state["unexpected"]:
            raise ValueError("Upload has missing or unexpected staged chunks.")
        client = self._chunk_blob_client(identifier, data_type, data_format)
        client.commit_block_list(
            [
                BlobBlock(block_id=self._block_id(index))
                for index in range(int(total_chunks))
            ],
            metadata={
                self._UPLOAD_COMPLETE: "true",
                self._UPLOAD_TOTAL_CHUNKS: str(total_chunks),
            },
            lease=lease,
        )
        return self.get_file_remote_path(
            identifier, data_type, data_format, include_sas=False
        )

    def discard_chunk_upload(
        self,
        identifier,
        data_type,
        data_format="tif",
        total_chunks=None,
        lease=None,
    ) -> bool:
        state = self.get_chunk_upload_state(
            identifier, data_type, data_format, total_chunks
        )
        if state["complete"]:
            return False
        client = self._chunk_blob_client(identifier, data_type, data_format)
        if state["committed"]:
            client.commit_block_list(
                [BlobBlock(block_id=value) for value in state["committed"]],
                lease=lease,
            )
        else:
            client.commit_block_list([], lease=lease)
            client.delete_blob(delete_snapshots="include", lease=lease)
        return True

    def update(
        self,
        identifier,
        data_type,
        data=None,
        data_file_path=None,
        data_format="json",
    ):
        self.save(data, identifier, data_type, data_file_path, data_format)

    def load(self, identifier, data_type, data_format="json"):
        blob_name = self.get_file_path(identifier, data_type, data_format)
        blob_client = self.container_client.get_blob_client(blob_name)
        try:
            downloader = blob_client.download_blob()
            if data_format == "json":
                contents = json.loads(downloader.readall())
                if isinstance(contents, str):
                    # Need to do this conversion again. TODO: Investigate why projects nd image_layers needs this converted twice
                    # but models does not
                    contents = json.loads(contents)
                return contents
            elif data_format == "yaml":
                return yaml.safe_load(downloader.readall())
            raise ValueError(f"Unsupported data_format: {data_format}")
        except ResourceNotFoundError as error:
            raise FileNotFoundError(
                f"{self.__class__.__name__}.load: No data found for identifier: {identifier} and data_type: {data_type}"
            ) from error

    def load_all(self, data_type, data_format="json"):
        # Collect the matching blobs first (a cheap listing pass), then download
        # + deserialize them concurrently.
        matched = []

        def matches(blob_name):
            in_partition = not self.partition_key or blob_name.startswith(
                f"{self.partition_key}/"
            )
            return in_partition and matches_metadata_type(blob_name, data_type)

        blobs = (
            self.container_client.walk_blobs(
                name_starts_with=f"{self.partition_key}/{data_type}_"
            )
            if self.partition_key
            else self.container_client.walk_blobs()
        )
        for blob in blobs:
            # Ignore stats file
            if "stats" in blob.name:
                continue
            # Check if the blob is a directory
            if blob.name.endswith("/"):
                sub_blobs = self.container_client.walk_blobs(
                    name_starts_with=blob.name
                )
                for sub_blob in sub_blobs:
                    if matches(sub_blob.name):
                        matched.append(sub_blob)
            else:
                if matches(blob.name):
                    matched.append(blob)
        return self._read_blobs_parallel(matched, data_format)

    def _read_blob_content(self, blob, data_format):
        """Download and deserialize a single blob's content.

        Tolerates records that were double-serialized on save (parse again when
        the first parse yields a string) so both legacy and current blobs read
        correctly.
        """
        blob_client = self.container_client.get_blob_client(blob)
        raw = blob_client.download_blob().readall()
        if data_format == "json":
            contents = json.loads(raw)
            if isinstance(contents, str):
                contents = json.loads(contents)
            return contents
        elif data_format == "yaml":
            return yaml.safe_load(raw)
        raise ValueError(f"Unsupported data_format: {data_format}")

    def _read_blobs_parallel(self, blobs, data_format):
        """Download+parse a list of blobs concurrently, preserving order."""
        return parallel_map(
            lambda blob: self._read_blob_content(blob, data_format), blobs
        )

    def load_all_from_partition(self, data_type, data_format="json"):
        if not self.partition_key:
            raise ValueError(
                f"{self.__class__.__name__}.load_all_from_partition: Partition key is not set."
            )

        blobs = self.container_client.walk_blobs(
            name_starts_with=f"{self.partition_key}/{data_type}_"
        )
        matching_blobs = (
            blob
            for blob in blobs
            if matches_metadata_type(blob.name, data_type)
        )
        return self._read_blobs_parallel(matching_blobs, data_format)

    def load_map(
        self,
        identifiers,
        data_type,
        data_format="json",
        max_workers=None,
    ):
        identifiers = list(dict.fromkeys(identifiers))

        def load_one(identifier):
            try:
                return identifier, self.load(
                    identifier, data_type, data_format=data_format
                )
            except FileNotFoundError:
                return identifier, None

        return dict(
            parallel_map(load_one, identifiers, max_workers=max_workers)
        )

    def load_bounded(self, data_type, max_records, data_format="json"):
        records, _ = self.load_page(
            data_type=data_type,
            page=1,
            page_size=max_records,
            data_format=data_format,
            max_records=max_records,
        )
        return records

    def load_page(
        self,
        data_type,
        page,
        page_size,
        data_format="json",
        target=None,
        status=None,
        project_id=None,
        max_records=None,
    ):
        if page < 1 or page_size < 1:
            raise ValueError("page and page_size must be positive")
        if max_records is not None and max_records < 1:
            raise ValueError("max_records must be positive")

        prefix = (
            f"{self.partition_key}/{data_type}_"
            if self.partition_key
            else None
        )
        matching_blobs = []
        catalog_record_count = 0
        scanned_blob_count = 0
        scan_limit = max_records * 10 if max_records is not None else None
        list_options = {
            "name_starts_with": prefix,
            "include": ["metadata"],
        }
        if max_records is not None:
            list_options["results_per_page"] = max_records + 1
        blobs = self.container_client.list_blobs(**list_options)
        pages = blobs.by_page()
        for blob_page in pages:
            for blob in blob_page:
                scanned_blob_count += 1
                if scan_limit is not None and scanned_blob_count > scan_limit:
                    raise ValueError(
                        "Catalog storage scan exceeds the bounded envelope"
                    )
                parts = blob.name.split("/")
                if "stats" in blob.name or len(parts) > 2:
                    continue
                matches = matches_metadata_type(blob.name, data_type)
                if not matches or not blob.name.endswith(f".{data_format}"):
                    continue
                catalog_record_count += 1
                if (
                    max_records is not None
                    and catalog_record_count > max_records
                ):
                    raise ValueError(
                        f"Catalog exceeds the {max_records:,}-record limit"
                    )
                metadata = blob.metadata or {}
                if target and metadata.get("hastetarget") != target:
                    continue
                if status and metadata.get("hastestatus") != status:
                    continue
                if project_id and metadata.get("hasteproject") != project_id:
                    continue
                matching_blobs.append(blob)

        matching_blobs.sort(
            key=lambda blob: (
                (blob.metadata or {}).get("hastesort")
                or blob.last_modified.isoformat(),
                blob.name,
            ),
            reverse=True,
        )
        total_count = len(matching_blobs)
        start = (page - 1) * page_size
        page_names = [
            blob.name for blob in matching_blobs[start : start + page_size]
        ]
        records = self._load_blob_names(page_names, data_format)
        total_count -= len(page_names) - len(records)
        return records, total_count

    @staticmethod
    def _index_metadata(data_type, data):
        if data_type != "published_dataset" or not isinstance(data, dict):
            return None
        return {
            "hastesort": str(
                data.get("publishedDate") or data.get("createdDate") or ""
            ),
            "hastetarget": str(data.get("target") or ""),
            "hastestatus": str(data.get("status") or ""),
            "hasteproject": str(data.get("projectId") or ""),
        }

    def _load_blob_names(self, blob_names, data_format):
        """Like :meth:`_read_blobs_parallel`, but tolerates blobs deleted
        between listing and download (they are dropped from the result)."""
        if not blob_names:
            return []

        missing_blob = object()

        def load_blob(blob_name):
            try:
                return self._read_blob_content(blob_name, data_format)
            except ResourceNotFoundError:
                return missing_blob

        records = parallel_map(load_blob, blob_names)
        return [record for record in records if record is not missing_blob]

    def list_identifiers(self, data_type, data_format="json"):
        if not self.partition_key:
            raise ValueError(
                f"{self.__class__.__name__}.list_identifiers: Partition key is not set."
            )
        prefix = f"{self.partition_key}/{data_type}_"
        suffix = f".{data_format}"
        identifiers = []
        for name in self.container_client.list_blob_names(
            name_starts_with=prefix
        ):
            if name.endswith(suffix) and matches_metadata_type(
                name, data_type
            ):
                identifiers.append(name[len(prefix) : -len(suffix)])
        return identifiers

    def delete(self, identifier, data_type, data_format="json"):
        blob_name = self.get_file_path(identifier, data_type, data_format)
        blob_client = self.container_client.get_blob_client(blob_name)
        blob_client.delete_blob()

    def delete_all_from_partition(self):
        if not self.partition_key:
            raise ValueError(
                f"{self.__class__.__name__}.delete_all_from_partition: Partition key is not set."
            )

        blobs = self.container_client.list_blob_names(
            name_starts_with=f"{self.partition_key}/"
        )
        for blob in blobs:
            blob_client = self.container_client.get_blob_client(blob)
            blob_client.delete_blob()
        return True

    def get_base_url(self):
        # Use the actual service URL so this works with both Azure Blob
        # Storage and local emulators like Azurite.
        return f"{self.blob_service_client.url.rstrip('/')}/{self.container_client.container_name}"
