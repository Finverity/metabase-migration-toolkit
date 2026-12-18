"""Export service for orchestrating Metabase content export."""

import datetime
import logging
from pathlib import Path
from typing import Any

from tqdm import tqdm

from lib.client import MetabaseAPIError, MetabaseClient
from lib.config import ExportConfig
from lib.constants import (
    CARD_REF_PREFIX,
    JOINS_KEY,
    SOURCE_TABLE_KEY,
    STAGES_KEY,
    V57_SOURCE_CARD_KEY,
    MetabaseVersion,
)
from lib.models import Card, Collection, Dashboard, Manifest, ManifestMeta, PermissionGroup
from lib.utils import (
    TOOL_VERSION,
    calculate_checksum,
    sanitize_filename,
    write_json_file,
)
from lib.utils.query import extract_metric_deps_from_clause, extract_parameter_card_dependencies

logger = logging.getLogger("metabase_migration")


class ExportService:
    """Orchestrates the export of Metabase content to an export package."""

    def __init__(self, config: ExportConfig) -> None:
        """Initialize the ExportService with the given configuration.

        Args:
            config: The export configuration.
        """
        self.config = config
        self.client = MetabaseClient(
            base_url=config.source_url,
            username=config.source_username,
            password=config.source_password,
            session_token=config.source_session_token,
            personal_token=config.source_personal_token,
        )
        self.export_dir = Path(config.export_dir)
        self.manifest = self._initialize_manifest()
        self._collection_path_map: dict[int, str] = {}
        self._processed_collections: set[int] = set()
        self._exported_cards: set[int] = set()  # Track exported cards to prevent duplicates
        self._excluded_cards: set[int] = set()  # Cards skipped due to excluded databases
        self._skipped_documents: list[str] = []  # v63 documents found but not migrated
        self._dependency_chain: list[int] = (
            []
        )  # Track current dependency chain for circular detection

    def _initialize_manifest(self) -> Manifest:
        """Initializes the manifest with metadata.

        Returns:
            A new Manifest object with metadata.
        """
        cli_args = self.config.model_dump()
        # Redact secrets and the login from the manifest, which is often committed
        for field in [
            "source_username",
            "source_password",
            "source_session_token",
            "source_personal_token",
        ]:
            if cli_args.get(field):
                cli_args[field] = "********"

        # Convert MetabaseVersion enum to string for CLI args
        if "metabase_version" in cli_args:
            cli_args["metabase_version"] = str(cli_args["metabase_version"])

        meta = ManifestMeta(
            source_url=self.config.source_url,
            export_timestamp=datetime.datetime.now(datetime.timezone.utc).isoformat(),
            tool_version=TOOL_VERSION,
            cli_args=cli_args,
            metabase_version=str(self.config.metabase_version),
        )
        return Manifest(meta=meta)

    def run_export(self) -> None:
        """Main entry point to start the export process."""
        logger.info(f"Starting Metabase export from {self.config.source_url}")
        logger.info(f"Export directory: {self.export_dir.resolve()}")

        if self.config.exclude_database_ids:
            logger.info(
                f"Excluding cards from databases: {sorted(set(self.config.exclude_database_ids))}"
            )

        self.export_dir.mkdir(parents=True, exist_ok=True)

        try:
            logger.info("Fetching source databases...")
            self._fetch_and_store_databases()

            logger.info("Fetching collection tree...")
            tree_params: dict[str, Any] = {}
            if self.config.include_library:
                if self.config.metabase_version == MetabaseVersion.V63:
                    # v63 excludes the Library (Data Studio) subtree from the
                    # collection tree unless explicitly requested.
                    tree_params["include-library"] = "true"
                else:
                    logger.warning(
                        "--include-library is only supported for Metabase v63; ignoring."
                    )
            if tree_params:
                collection_tree = self.client.get_collections_tree(params=tree_params)
            else:
                # Regression guard: never pass params here unless required —
                # e.g. {"archived": "true"} makes the API return only archived
                # collections instead of the full tree.
                collection_tree = self.client.get_collections_tree()

            # Filter tree if root_collection_ids are specified
            if self.config.root_collection_ids:
                collection_tree = [
                    c for c in collection_tree if c.get("id") in self.config.root_collection_ids
                ]
                logger.info(
                    f"Export restricted to root collections: {self.config.root_collection_ids}"
                )

            if not collection_tree:
                logger.warning("No collections found to export.")
                return

            # Process collections recursively
            self._traverse_collections(collection_tree)

            # If include_archived, fetch archived cards separately.
            # Metabase removes archived cards from collection item listings;
            # they must be retrieved via the /api/card?f=archived endpoint.
            if self.config.include_archived:
                self._export_archived_cards()

            # Export permissions if requested
            if self.config.include_permissions:
                logger.info("Exporting permissions...")
                self._export_permissions()

            # Export measures (v63 Data Studio saved aggregations)
            if self.config.metabase_version == MetabaseVersion.V63:
                self._export_measures()

            # Write the final manifest file
            manifest_path = self.export_dir / "manifest.json"
            logger.info(f"Writing manifest to {manifest_path}")
            write_json_file(self.manifest, manifest_path)

            # Print summary
            logger.info("=" * 80)
            logger.info("Export Summary:")
            logger.info(f"  Collections: {len(self.manifest.collections)}")
            logger.info(f"  Cards: {len(self.manifest.cards)}")
            if self.config.exclude_database_ids:
                logger.info(f"  Cards skipped (excluded databases): {len(self._excluded_cards)}")
            logger.info(f"  Dashboards: {len(self.manifest.dashboards)}")
            logger.info(f"  Databases: {len(self.manifest.databases)}")
            if self.config.include_permissions:
                logger.info(f"  Permission Groups: {len(self.manifest.permission_groups)}")
            if self.manifest.measures:
                logger.info(f"  Measures: {len(self.manifest.measures)}")
            if self._skipped_documents:
                logger.warning(
                    f"  Documents skipped (migration not supported): "
                    f"{len(self._skipped_documents)}"
                )
            logger.info("=" * 80)
            logger.info("Export completed successfully.")

        except MetabaseAPIError as e:
            logger.error(f"A Metabase API error occurred: {e}", exc_info=True)
            raise
        except Exception as e:
            logger.error(f"An unexpected error occurred: {e}", exc_info=True)
            raise

    def _fetch_and_store_databases(self) -> None:
        """Fetches all databases from the source and adds them to the manifest."""
        databases_response = self.client.get_databases()

        # Handle different response formats
        if isinstance(databases_response, dict) and "data" in databases_response:
            databases = databases_response["data"]
        elif isinstance(databases_response, list):
            databases = databases_response
        else:
            logger.error(f"Unexpected databases response format: {type(databases_response)}")
            databases = []

        self.manifest.databases = {db["id"]: db["name"] for db in databases}
        logger.info(f"Found {len(self.manifest.databases)} databases.")

        # Fetch and store metadata for each database (tables and fields)
        logger.info("Fetching database metadata (tables and fields)...")
        for db in databases:
            db_id = db["id"]
            try:
                metadata = self.client.get_database_metadata(db_id)

                # Store simplified metadata: only id and name for tables and fields
                simplified_metadata = {
                    "tables": [
                        {
                            "id": table["id"],
                            "name": table["name"],
                            "fields": [
                                {"id": field["id"], "name": field["name"]}
                                for field in table.get("fields", [])
                            ],
                        }
                        for table in metadata.get("tables", [])
                    ]
                }
                self.manifest.database_metadata[db_id] = simplified_metadata
            except Exception as e:
                logger.warning(f"Failed to fetch metadata for database {db_id}: {e}")
                # Continue with other databases

    def _export_measures(self) -> None:
        """Exports v63 measures (Data Studio saved aggregations) into the manifest.

        Only measures attached to tables of exported databases are kept — the
        importer needs the table in the database metadata to remap it.
        """
        logger.info("Fetching measures...")
        try:
            measures = self.client.get_measures()
        except MetabaseAPIError as e:
            logger.warning(f"Failed to fetch measures: {e}. Continuing without measures.")
            return

        known_table_ids = {
            table["id"]
            for metadata in self.manifest.database_metadata.values()
            for table in metadata.get("tables", [])
        }

        for measure in measures:
            if measure.get("archived"):
                continue
            table_id = measure.get("table_id")
            if table_id not in known_table_ids:
                logger.debug(
                    f"Skipping measure '{measure.get('name')}' (ID: {measure.get('id')}): "
                    f"table {table_id} is not part of the exported databases."
                )
                continue
            self.manifest.measures.append(
                {
                    "id": measure.get("id"),
                    "name": measure.get("name"),
                    "description": measure.get("description"),
                    "table_id": table_id,
                    "definition": measure.get("definition"),
                }
            )

        logger.info(f"Exported {len(self.manifest.measures)} measure(s).")

    def _traverse_collections(
        self, collections: list[dict], parent_path: str = "", parent_id: int | None = None
    ) -> None:
        """Recursively traverses the collection tree and processes each collection.

        Args:
            collections: List of collection dictionaries to process.
            parent_path: The parent path for the current collection.
            parent_id: The parent collection ID.
        """
        for collection_data in tqdm(collections, desc="Processing Collections"):
            collection_id = collection_data.get("id")

            # Skip personal collections unless explicitly included
            if collection_data.get("personal_owner_id") and collection_id not in (
                self.config.root_collection_ids or []
            ):
                logger.info(
                    f"Skipping personal collection '{collection_data['name']}' (ID: {collection_id})"
                )
                continue

            # Handle "root" collection which is a special case
            if isinstance(collection_id, str) and collection_id == "root":
                logger.info("Processing root collection content...")
                current_path = "collections"
                self._process_collection_items("root", current_path)
            elif isinstance(collection_id, int):
                if collection_id in self._processed_collections:
                    continue
                self._processed_collections.add(collection_id)

                sanitized_name = sanitize_filename(collection_data["name"])
                current_path = f"{parent_path}/{sanitized_name}".lstrip("/")
                self._collection_path_map[collection_id] = current_path

                # Extract parent_id from location field if not provided
                # Location format: "/24/25/" means parent is 25, grandparent is 24
                actual_parent_id = parent_id
                if actual_parent_id is None and collection_data.get("location"):
                    location = collection_data["location"].strip("/")
                    if location:
                        parts = location.split("/")
                        if len(parts) > 0:
                            try:
                                actual_parent_id = int(parts[-1])
                            except (ValueError, IndexError):
                                # If parsing fails, keep actual_parent_id as None
                                pass

                collection_obj = Collection(
                    id=collection_id,
                    name=collection_data["name"],
                    description=collection_data.get("description"),
                    slug=collection_data.get("slug"),
                    parent_id=actual_parent_id,
                    personal_owner_id=collection_data.get("personal_owner_id"),
                    path=current_path,
                )
                self.manifest.collections.append(collection_obj)

                # Write collection metadata file
                collection_meta_path = self.export_dir / current_path / "_collection.json"
                write_json_file(collection_data, collection_meta_path)

                logger.info(
                    f"Processing collection '{collection_data['name']}' (ID: {collection_id})"
                )
                self._process_collection_items(collection_id, current_path)

                # Recurse into children, passing current collection_id as parent
                if "children" in collection_data and collection_data["children"]:
                    self._traverse_collections(
                        collection_data["children"], current_path, collection_id
                    )

    def _process_collection_items(self, collection_id: Any, base_path: str) -> None:
        """Fetches and processes all items (cards, dashboards, models) in a single collection.

        Args:
            collection_id: The collection ID to process.
            base_path: The base path for the export.
        """
        try:
            # Include 'dataset' to fetch models (Metabase models are returned as model='dataset')
            # Use pinned_state="all" to get both pinned and non-pinned items.
            # Note: archived items never appear in collection item listings — they are
            # fetched separately via _export_archived_cards() when include_archived=True.
            models = ["card", "dashboard", "dataset", "metric"]
            if self.config.metabase_version == MetabaseVersion.V63:
                # v63 collections can also contain documents; request them so the
                # export can report what the migration does not carry.
                models.append("document")
            params = {
                "models": models,
                "archived": "false",
                "pinned_state": "all",
            }
            items_response = self.client.get_collection_items(collection_id, params)
            items = items_response.get("data", [])

            if not items:
                return

            for item in items:
                model = item.get("model")
                item_type = item.get("type")
                # Both 'card' and 'dataset' (models) are exported as cards
                if model in ("card", "dataset", "metric"):
                    # Determine if this is a model from collection listing
                    # Check both 'model' field (dataset) and 'type' field (model)
                    is_model_hint = model == "dataset" or item_type == "model"
                    self._export_card_with_dependencies(
                        item["id"], base_path, is_model_hint=is_model_hint
                    )
                elif model == "dashboard" and self.config.include_dashboards:
                    self._export_dashboard(item["id"], base_path)
                elif model == "document":
                    document_name = item.get("name") or f"id={item.get('id')}"
                    self._skipped_documents.append(document_name)
                    logger.warning(
                        f"Skipping document '{document_name}' (ID: {item.get('id')}) in "
                        f"collection {collection_id}: document migration is not supported. "
                        f"Recreate it manually on the target instance."
                    )

        except MetabaseAPIError as e:
            logger.error(f"Failed to process items for collection {collection_id}: {e}")

    def _export_archived_cards(self) -> None:
        """Fetches all archived cards and exports those belonging to processed collections.

        Metabase moves archived cards out of collection item listings — they no longer
        appear in /api/collection/{id}/items even with archived=true. The only way to
        retrieve them is via /api/card?f=archived. This method handles that case when
        include_archived=True.
        """
        try:
            archived_cards = self.client.get_archived_cards()
        except MetabaseAPIError as e:
            logger.error(f"Failed to fetch archived cards: {e}")
            return

        for card in archived_cards:
            card_id = card.get("id")
            collection_id = card.get("collection_id")
            if card_id is None:
                continue
            # Only export archived cards that belong to one of the collections we traversed
            if collection_id in self._processed_collections:
                base_path = self._collection_path_map.get(collection_id, "")
                logger.info(
                    f"Exporting archived card '{card.get('name')}' (ID: {card_id}) "
                    f"from collection {collection_id}"
                )
                self._export_card_with_dependencies(card_id, base_path)
            elif collection_id is None:
                # Cards in the root collection
                logger.debug(
                    f"Skipping archived card '{card.get('name')}' (ID: {card_id}): "
                    "no collection_id (root collection)"
                )

    @staticmethod
    def _resolve_card_database_id(card_data: dict) -> int | None:
        """Resolves the database ID a card belongs to.

        Args:
            card_data: The card data dictionary.

        Returns:
            The database ID, or None if the card has no database reference.
        """
        return card_data.get("database_id") or (card_data.get("dataset_query") or {}).get(
            "database"
        )

    def _is_card_excluded(self, card_id: int, card_data: dict) -> bool:
        """Checks whether a card belongs to an excluded database.

        Args:
            card_id: The ID of the card being checked.
            card_data: The card data dictionary.

        Returns:
            True if the card's database is in the configured exclusion list.
        """
        if not self.config.exclude_database_ids:
            return False

        db_id = self._resolve_card_database_id(card_data)
        if db_id in self.config.exclude_database_ids:
            self._excluded_cards.add(card_id)
            logger.info(
                f"Skipping card '{card_data.get('name', 'Unknown')}' (ID: {card_id}): "
                f"database {db_id} is excluded"
            )
            return True

        return False

    @staticmethod
    def _extract_card_dependencies(card_data: dict) -> set[int]:
        """Extracts card IDs that this card depends on.

        Handles both v56 (MBQL 4) and v57 (MBQL 5) query formats:
        - v56: "source-table": "card__123" string refs
        - v57: "source-card": 123 integer refs (in stages and joins)
        - v57: ["metric", {metadata}, card_id] aggregation refs (saved metrics)
        - Parameter value sources (values_source_config.card_id)

        Args:
            card_data: The card data dictionary.

        Returns:
            A set of card IDs that must be exported before this card.
        """
        dependencies = extract_parameter_card_dependencies(card_data)

        # Check for card references in dataset query
        dataset_query = card_data.get("dataset_query", {})

        # v57 MBQL 5 format: iterate over stages
        stages = dataset_query.get(STAGES_KEY, [])
        if stages and isinstance(stages, list):
            for stage in stages:
                if isinstance(stage, dict):
                    ExportService._extract_mbql_stage_deps(stage, dependencies)
        else:
            # v56 MBQL 4 format
            query = dataset_query.get("query", {})
            if query:
                ExportService._extract_mbql_stage_deps(query, dependencies)

        return dependencies

    @staticmethod
    def _extract_mbql_stage_deps(stage: dict, dependencies: set[int]) -> None:
        """Extracts card dependencies from a single MBQL stage or v56 query dict."""
        # source-table: "card__N" (v56)
        source_table = stage.get(SOURCE_TABLE_KEY)
        if isinstance(source_table, str) and source_table.startswith(CARD_REF_PREFIX):
            try:
                dependencies.add(int(source_table.replace(CARD_REF_PREFIX, "")))
            except ValueError:
                logger.warning(f"Invalid card reference format: {source_table}")

        # source-card: N (v57 MBQL)
        source_card = stage.get(V57_SOURCE_CARD_KEY)
        if isinstance(source_card, int):
            dependencies.add(source_card)

        # joins
        for join in stage.get(JOINS_KEY, []):
            # v57: source-card in join
            join_source_card = join.get(V57_SOURCE_CARD_KEY)
            if isinstance(join_source_card, int):
                dependencies.add(join_source_card)
            # v56: source-table in join
            join_source_table = join.get(SOURCE_TABLE_KEY)
            if isinstance(join_source_table, str) and join_source_table.startswith(CARD_REF_PREFIX):
                try:
                    dependencies.add(int(join_source_table.replace(CARD_REF_PREFIX, "")))
                except ValueError:
                    logger.warning(f"Invalid card reference in join: {join_source_table}")

        # v57 MBQL metric refs: ["metric", {metadata}, card_id]
        for agg in stage.get("aggregation", []):
            extract_metric_deps_from_clause(agg, dependencies)

    def _export_card_with_dependencies(
        self,
        card_id: int,
        base_path: str,
        is_model_hint: bool = False,
        dependency_chain: list[int] | None = None,
    ) -> None:
        """Exports a card and recursively exports all its dependencies.

        Args:
            card_id: The ID of the card to export.
            base_path: The base path for the export.
            is_model_hint: Hint from collection listing that this is a model (model='dataset').
            dependency_chain: List of card IDs in the current dependency chain (for circular detection).
        """
        # Skip if already exported or already excluded
        if card_id in self._exported_cards or card_id in self._excluded_cards:
            return

        # Initialize dependency chain if not provided
        if dependency_chain is None:
            dependency_chain = []

        # Check for circular dependencies
        if card_id in dependency_chain:
            chain_str = " -> ".join(str(c) for c in dependency_chain + [card_id])
            logger.warning(f"Circular dependency detected: {chain_str}. Breaking cycle.")
            return

        # Add to current chain
        current_chain = dependency_chain + [card_id]

        try:
            card_data = self.client.get_card(card_id)

            # Skip cards from excluded databases before traversing their dependencies
            if self._is_card_excluded(card_id, card_data):
                return

            # Extract dependencies
            dependencies = self._extract_card_dependencies(card_data)

            if dependencies:
                logger.info(
                    f"Card {card_id} ('{card_data.get('name', 'Unknown')}') depends on cards: {sorted(dependencies)}"
                )

                # Recursively export dependencies first
                for dep_id in sorted(dependencies):
                    if dep_id not in self._exported_cards:
                        logger.info(
                            f"  -> Exporting dependency: Card {dep_id} (required by Card {card_id})"
                        )

                        # Try to fetch the dependency card to determine its collection
                        try:
                            dep_card_data = self.client.get_card(dep_id)
                            dep_collection_id = dep_card_data.get("collection_id")

                            # Determine the base path for the dependency
                            if dep_collection_id and dep_collection_id in self._collection_path_map:
                                dep_base_path = self._collection_path_map[dep_collection_id]
                            else:
                                # Use a special "dependencies" folder for cards outside the export scope
                                dep_base_path = "dependencies"
                                logger.info(
                                    f"     Card {dep_id} is outside export scope, placing in '{dep_base_path}' folder"
                                )

                            # Check if dependency is archived
                            if (
                                dep_card_data.get("archived", False)
                                and not self.config.include_archived
                            ):
                                logger.warning(
                                    f"     Card {dep_id} is archived but --include-archived not set. Exporting anyway due to dependency."
                                )

                            # Recursively export the dependency
                            self._export_card_with_dependencies(
                                dep_id, dep_base_path, dependency_chain=current_chain
                            )

                        except MetabaseAPIError as e:
                            logger.error(f"     Failed to fetch dependency card {dep_id}: {e}")
                            logger.warning(
                                f"     Card {card_id} may fail to import due to missing dependency {dep_id}"
                            )

            # Now export the card itself
            self._export_card(card_id, base_path, card_data, is_model_hint)

        except MetabaseAPIError as e:
            logger.error(f"Failed to fetch card {card_id} for dependency analysis: {e}")

    def _export_card(
        self,
        card_id: int,
        base_path: str,
        card_data: dict | None = None,
        is_model_hint: bool = False,
    ) -> None:
        """Exports a single card.

        Args:
            card_id: The ID of the card to export.
            base_path: The base path for the export.
            card_data: Optional pre-fetched card data (to avoid redundant API calls).
            is_model_hint: Hint from collection listing that this is a model (model='dataset').
        """
        # Skip if already exported
        if card_id in self._exported_cards:
            return

        try:
            # Fetch card data if not provided
            if card_data is None:
                card_data = self.client.get_card(card_id)

            if self._is_card_excluded(card_id, card_data):
                return

            if not card_data.get("dataset_query"):
                logger.warning(
                    f"Card ID {card_id} ('{card_data['name']}') has no dataset_query. Skipping."
                )
                return

            db_id = self._resolve_card_database_id(card_data)
            if db_id is None:
                logger.warning(
                    f"Card ID {card_id} ('{card_data['name']}') has no database ID. Skipping."
                )
                return

            card_slug = sanitize_filename(card_data["name"])
            file_path_str = f"{base_path}/cards/card_{card_id}_{card_slug}.json"
            file_path = self.export_dir / file_path_str

            write_json_file(card_data, file_path)
            checksum = calculate_checksum(file_path)

            # Check if this card is a model (dataset)
            # Priority: 1. type="model" (Metabase 0.49+)
            #           2. dataset=True (older versions)
            #           3. is_model_hint from collection listing (model='dataset')
            card_type = card_data.get("type")
            card_dataset = card_data.get("dataset")
            is_model = card_type == "model" or card_dataset is True or is_model_hint

            card_obj = Card(
                id=card_id,
                name=card_data["name"],
                collection_id=card_data.get("collection_id"),
                database_id=db_id,
                file_path=file_path_str,
                checksum=checksum,
                archived=card_data.get("archived", False),
                dataset=is_model,
                card_type=card_type,
            )
            self.manifest.cards.append(card_obj)

            # Mark as exported
            self._exported_cards.add(card_id)

            # Log with model/question distinction
            item_type = "Model" if is_model else "Card"
            logger.info(f"  -> Exported {item_type}: '{card_data['name']}' (ID: {card_id})")

        except MetabaseAPIError as e:
            logger.error(f"Failed to export card ID {card_id}: {e}")
        except Exception as e:
            logger.error(f"An unexpected error occurred while exporting card ID {card_id}: {e}")

    def _export_dashboard(self, dashboard_id: int, base_path: str) -> None:
        """Exports a single dashboard.

        Args:
            dashboard_id: The ID of the dashboard to export.
            base_path: The base path for the export.
        """
        try:
            dashboard_data = self.client.get_dashboard(dashboard_id)
        except MetabaseAPIError as e:
            # Metabase API returns 404 for archived dashboards even when include_archived=True
            # The /collection/items endpoint returns them, but /dashboard/{id} doesn't allow fetching them
            if e.status_code == 404 and "archived" in str(e).lower():
                logger.warning(
                    f"  -> Skipping archived dashboard ID {dashboard_id} "
                    f"(Metabase API does not allow fetching archived dashboards)"
                )
                return
            # Re-raise other errors
            raise

        try:

            dash_slug = sanitize_filename(dashboard_data["name"])
            file_path_str = f"{base_path}/dashboards/dash_{dashboard_id}_{dash_slug}.json"
            file_path = self.export_dir / file_path_str

            write_json_file(dashboard_data, file_path)
            checksum = calculate_checksum(file_path)

            # Extract card IDs from dashcards
            card_ids = []
            if dashboard_data.get("dashcards"):
                for dashcard in dashboard_data["dashcards"]:
                    if dashcard.get("card_id"):
                        card_ids.append(dashcard["card_id"])

            # Extract card IDs from dashboard parameters (filters with values from cards)
            if dashboard_data.get("parameters"):
                for param in dashboard_data["parameters"]:
                    if "values_source_config" in param and isinstance(
                        param["values_source_config"], dict
                    ):
                        source_card_id = param["values_source_config"].get("card_id")
                        if source_card_id and source_card_id not in card_ids:
                            card_ids.append(source_card_id)
                            logger.info(
                                f"     Dashboard parameter '{param.get('name')}' references card {source_card_id} - will be exported as dependency"
                            )

            # Export all card dependencies
            for card_id in card_ids:
                if card_id not in self._exported_cards and card_id not in self._excluded_cards:
                    logger.info(
                        f"     Exporting card {card_id} (required by dashboard {dashboard_id})"
                    )
                    try:
                        # Fetch the card to determine its collection
                        card_data = self.client.get_card(card_id)
                        card_collection_id = card_data.get("collection_id")

                        # Determine the base path for the card
                        if card_collection_id and card_collection_id in self._collection_path_map:
                            card_base_path = self._collection_path_map[card_collection_id]
                        else:
                            # Use a special "dependencies" folder for cards outside the export scope
                            card_base_path = "dependencies"
                            logger.info(
                                f"        Card {card_id} is outside export scope, placing in '{card_base_path}' folder"
                            )

                        # Export the card with its dependencies
                        self._export_card_with_dependencies(card_id, card_base_path)

                    except MetabaseAPIError as e:
                        logger.error(f"        Failed to export card {card_id}: {e}")
                        logger.warning(
                            f"        Dashboard {dashboard_id} may fail to import due to missing card {card_id}"
                        )

            dashboard_obj = Dashboard(
                id=dashboard_id,
                name=dashboard_data["name"],
                collection_id=dashboard_data.get("collection_id"),
                ordered_cards=card_ids,
                file_path=file_path_str,
                checksum=checksum,
                archived=dashboard_data.get("archived", False),
            )
            self.manifest.dashboards.append(dashboard_obj)
            logger.info(f"  -> Exported Dashboard: '{dashboard_data['name']}' (ID: {dashboard_id})")

        except MetabaseAPIError as e:
            logger.error(f"Failed to export dashboard ID {dashboard_id}: {e}")
        except Exception as e:
            logger.error(
                f"An unexpected error occurred while exporting dashboard ID {dashboard_id}: {e}"
            )

    def _export_permissions(self) -> None:
        """Exports permission groups and permissions graphs."""
        try:
            # Fetch permission groups
            logger.info("Fetching permission groups...")
            groups_data = self.client.get_permission_groups()

            # Filter out built-in groups that shouldn't be exported
            # We'll keep all groups but mark built-in ones
            for group in groups_data:
                group_obj = PermissionGroup(
                    id=group["id"], name=group["name"], member_count=group.get("member_count", 0)
                )
                self.manifest.permission_groups.append(group_obj)

            logger.info(f"Exported {len(self.manifest.permission_groups)} permission groups")

            # Fetch data permissions graph
            logger.info("Fetching data permissions graph...")
            self.manifest.permissions_graph = self.client.get_permissions_graph()
            logger.info("Data permissions graph exported")

            # Fetch collection permissions graph
            logger.info("Fetching collection permissions graph...")
            self.manifest.collection_permissions_graph = (
                self.client.get_collection_permissions_graph()
            )
            logger.info("Collection permissions graph exported")

        except MetabaseAPIError as e:
            logger.error(f"Failed to export permissions: {e}")
            logger.warning(
                "Permissions export failed. The export will continue without permissions data."
            )
        except Exception as e:
            logger.error(f"An unexpected error occurred while exporting permissions: {e}")
            logger.warning(
                "Permissions export failed. The export will continue without permissions data."
            )
