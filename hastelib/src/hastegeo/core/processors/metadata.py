# Copyright (c) Microsoft Corporation. All rights reserved.
# Licensed under the MIT License.
import json
from copy import deepcopy
from typing import Any, Callable

from hastegeo.core.config import Config

from ..data_layer.conditional import JsonDocument, RevisionConflictError
from ..data_layer.unified import UnifiedDataLayer
from ..utils.blob import unsigned_label_project_urls
from ..utils.metadata import MetadataUtils
from ..utils.parallel import (
    configured_worker_count,
    parallel_map,
    validate_worker_count,
)
from ..utils.perf import timed


class MetadataProcessor:
    """Processor for managing metadata storage and retrieval operations.

    The MetadataProcessor provides a high-level interface for working with
    metadata in various storage backends. It handles data serialization,
    storage operations, and provides convenient methods for common metadata
    operations like saving, loading, and listing records.

    Args:
        data_type (str): Type of metadata being processed (e.g., 'project',
            'model', 'labels').
        partition_key (str, optional): Partition key for data organization.
            Defaults to None.
        config (Config, optional): Configuration instance. If None, creates
            a new Config instance. Defaults to None.

    Attributes:
        storage (UnifiedDataLayer): Underlying storage layer instance.
        data_type (str): The metadata type this processor handles.

    Example:
        >>> processor = MetadataProcessor('project', 'user_123')
        >>> processor.save('project_1', {'name': 'My Project'})
        >>> project = processor.load('project_1')
    """

    def __init__(
        self, data_type: str, partition_key: str = None, config: Config = None
    ):
        """Initialize the metadata processor.

        Args:
            data_type (str): Type of metadata being processed.
            partition_key (str, optional): Partition key for data organization.
                Defaults to None.
            config (Config, optional): Configuration instance. Defaults to None.
        """
        if config is None:
            config = Config()
        self.storage = UnifiedDataLayer(
            storage_type=config.storage_type,
            partition_key=partition_key,
            **config.storage_config,
        )
        self.data_type = data_type

    def save(self, key, metadata, data_format="json"):
        """Save or upsert metadata to the backend storage.

        This method performs an upsert operation - if metadata with the given
        key already exists, it will be updated; otherwise, new metadata will
        be created.

        Args:
            key (str): Unique identifier for the metadata record.
            metadata (dict): Metadata object to save.
            data_format (str, optional): Format for data serialization.
                Defaults to "json".

        Example:
            >>> processor.save('project_1', {'name': 'My Project', 'status': 'active'})
        """
        if self.data_type == "imagelayer" and data_format == "json":
            # Image layers merge top-level fields atomically at storage.
            return self.storage.merge_json(key, self.data_type, metadata)
        if data_format == "json" and isinstance(metadata, (dict, list)):
            self.mutate(
                key,
                lambda current: (
                    self._combine_metadata(current, metadata)
                    if current is not None
                    else metadata
                ),
            )
            return
        try:
            existing_metadata = self.load(key, data_format=data_format)
        except FileNotFoundError:
            existing_metadata = None

        if existing_metadata:
            metadata = self._combine_metadata(existing_metadata, metadata)
        if self.data_type == "labels" and data_format == "json":
            metadata = unsigned_label_project_urls(metadata)
        self.storage.save(
            identifier=key,
            data=metadata,
            data_type=self.data_type,
            data_format=data_format,
        )

    def mutate(
        self,
        key: str,
        mutation: Callable[[JsonDocument | None], JsonDocument | None],
    ) -> JsonDocument | None:
        """Apply a pure JSON mutation using the store's native revision fence."""
        for _ in range(8):
            try:
                current, version = self.storage.load_json_versioned(
                    key, self.data_type
                )
            except FileNotFoundError:
                current, version = None, None
            updated = mutation(deepcopy(current))
            if updated is None:
                return current
            if self.data_type == "labels" and isinstance(updated, dict):
                updated = unsigned_label_project_urls(updated)
            try:
                self.storage.save_json_if_version(
                    key, self.data_type, updated, version
                )
                return updated
            except RevisionConflictError:
                continue
        raise RevisionConflictError(
            "Metadata update exceeded its conflict budget"
        )

    def append_status_message(
        self,
        key: str,
        field: str,
        message: str,
        expected: dict[str, Any],
    ) -> JsonDocument | None:
        """Append one status entry while the ``expected`` fields still hold.

        Unlike ``save``, this never writes back a caller's snapshot, so it
        cannot undo or mislabel a concurrent update. Returns the stored
        document, or ``None`` if it does not exist.
        """

        def append(current: JsonDocument | None) -> JsonDocument | None:
            if not isinstance(current, dict) or any(
                current.get(name) != value for name, value in expected.items()
            ):
                return None
            current[field] = MetadataUtils.append_status_message(
                current.get(field), message
            )
            return current

        return self.mutate(key, append)

    def load(self, key, data_format="json"):
        """
        Load metadata from the backend storage.
        """
        with timed("load"):
            metadata = self.storage.load(
                identifier=key,
                data_type=self.data_type,
                data_format=data_format,
            )
        return metadata

    def load_all(self, data_format="json"):
        """
        Load all metadata from the backend storage.
        """
        metadata = []
        with timed("load_all"):
            metadata_list = self.storage.load_all(
                data_type=self.data_type, data_format=data_format
            )
        for each_metadata in metadata_list:
            metadata.append(each_metadata)
        return metadata

    def load_all_from_partition(self, data_format="json"):
        """
        Load all metadata from the backend storage.
        """
        metadata = []
        with timed("load_all_from_partition"):
            metadata_list = self.storage.load_all_from_partition(
                data_type=self.data_type, data_format=data_format
            )
        for each_metadata in metadata_list:
            metadata.append(each_metadata)
        return metadata

    def load_bounded(
        self, max_records: int, data_format: str = "json"
    ) -> list[dict]:
        return self.storage.load_bounded(
            data_type=self.data_type,
            max_records=max_records,
            data_format=data_format,
        )

    def load_page(
        self,
        page: int,
        page_size: int,
        data_format: str = "json",
        target: str = None,
        status: str = None,
        project_id: str = None,
        max_records: int = None,
    ) -> tuple[list[dict], int]:
        return self.storage.load_page(
            data_type=self.data_type,
            page=page,
            page_size=page_size,
            data_format=data_format,
            target=target,
            status=status,
            project_id=project_id,
            max_records=max_records,
        )

    def load_map(
        self,
        keys: list[str],
        data_format: str = "json",
        max_workers: int | None = None,
    ) -> dict[str, dict | None]:
        """Load many records by key concurrently.

        Returns ``{key: record}``; a key whose record is missing maps to
        ``None`` (mirrors a per-key ``load`` that raises ``FileNotFoundError``).
        Bounded parallelism overlaps per-key storage operations while the
        process-wide executor caps aggregate concurrency. Preserves perf
        instrumentation across worker threads by binding the active counter
        inside each task.
        """
        from ..utils.perf import bind, get_counter

        keys = list(dict.fromkeys(keys))
        if not keys:
            return {}
        workers = (
            configured_worker_count("HASTE_METADATA_LOAD_WORKERS", 8)
            if max_workers is None
            else validate_worker_count(max_workers)
        )
        if self.storage.supports_load_map():
            with timed("load_map"):
                return self.storage.load_map(
                    identifiers=keys,
                    data_type=self.data_type,
                    data_format=data_format,
                    max_workers=workers,
                )
        counter = get_counter()

        def _one(key):
            with bind(counter):
                try:
                    return key, self.load(key, data_format=data_format)
                except FileNotFoundError:
                    return key, None

        return dict(parallel_map(_one, keys, max_workers=workers))

    def load_filtered(
        self, predicate: dict[str, object], data_format: str = "json"
    ) -> list[dict]:
        """Load partition records matching every key/value in ``predicate``.

        This is an explicit client-side fallback: the partition is loaded once
        and then filtered in process. Backends need a separate query primitive
        before this can reduce transferred records.
        """
        if not isinstance(predicate, dict) or not predicate:
            raise ValueError("predicate must be a non-empty dictionary")
        records = self.load_all_from_partition(data_format=data_format)
        return [
            record
            for record in records
            if isinstance(record, dict)
            and all(
                key in record and record[key] == value
                for key, value in predicate.items()
            )
        ]

    def list_keys(self, data_format="json"):
        """List the identifiers present for this data type in the partition.

        A cheap, metadata-only alternative to ``load_all_from_partition`` for
        bulk existence checks (does not download record contents).
        """
        with timed("list_keys"):
            return self.storage.list_identifiers(
                data_type=self.data_type, data_format=data_format
            )

    def build_url(self, key, data_format="json"):
        """Build a remote URL for a record without a per-item existence check.

        Intended for callers that have already confirmed the record exists in
        bulk via :meth:`list_keys`. On the blob backend this avoids a network
        round-trip per key (the container read SAS is shared), so it is a local
        operation and is not counted as a storage round-trip.
        """
        return self.storage.get_file_remote_path(
            identifier=key,
            data_type=self.data_type,
            data_format=data_format,
            check_exists=False,
        )

    def load_and_combine_sub_data_types(self, key, data_types):
        """
        Load and combine metadata from multiple data types.
        """
        combined_metadata = self.load(key) or {}
        data_types = list(set(data_types) - {self.data_type})

        for data_type in data_types:
            try:
                metadata = self.storage.load_all(data_type=data_type)

            except FileNotFoundError:
                metadata = None
            if metadata:
                combined_metadata[data_type] = [
                    json.loads(item) for item in metadata
                ]
                combined_metadata[f"{data_type}Count"] = len(
                    combined_metadata[data_type]
                )

        return combined_metadata

    def delete(self, key, data_format="json"):
        """
        Delete metadata from the backend storage.
        """
        self.storage.delete(
            identifier=key, data_type=self.data_type, data_format=data_format
        )

    def delete_all_from_partition(self):
        """
        Delete all metadata from the backend storage.
        """
        self.storage.delete_all_from_partition()

    def _combine_metadata(self, existing_metadata, new_metadata):
        """
        Combine existing metadata with new metadata.
        """
        if isinstance(existing_metadata, dict) and isinstance(
            new_metadata, dict
        ):
            combined_metadata = existing_metadata.copy()
            combined_metadata.update(new_metadata)
            return combined_metadata
        elif isinstance(existing_metadata, list) and isinstance(
            new_metadata, list
        ):
            return new_metadata  # Do not update if both are lists
        else:
            raise ValueError(
                "Both existing metadata and new metadata should be dictionaries."
            )

    def export(self, key, data_format="json"):
        """
        Export metadata to a file in the specified format.

        Args:
            key (str): Unique identifier for the metadata record.
            data_format (str, optional): Format for data serialization.
                Defaults to "json".

        Returns:
            str: File path where the metadata is exported.
        """
        # NOTE: This is a quick method to make the export work for Azure blob storage layer.
        # Rework needed to handle different storage types and formats properly.
        with timed("export"):
            return self.storage.get_file_remote_path(
                identifier=key,
                data_type=self.data_type,
                data_format=data_format,
            )
