import json
import logging
from typing import List, Optional

from kiota_abstractions.api_error import APIError
from kiota_abstractions.base_request_configuration import RequestConfiguration
from moma_management.domain.analytical_pattern import AnalyticalPattern

from ap_management.generated.moma_management.api.v1.aps.empty_path_segment_request_builder import (
    EmptyPathSegmentRequestBuilder,
)
from ap_management.generated.moma_management.models.analytical_pattern_input import (
    AnalyticalPatternInput,
)
from ap_management.generated.moma_management.moma_management_client import (
    MomaManagementClient,
)

from .catalog import APCatalog, APSummary

logger = logging.getLogger(__name__)

_QueryParams = EmptyPathSegmentRequestBuilder.EmptyPathSegmentRequestBuilderGetQueryParameters


class MomaCatalog(APCatalog):
    """MOMA catalog implementation."""

    def __init__(self, moma_svc: MomaManagementClient):
        self.moma_svc = moma_svc

    async def search(self, task: str) -> List[AnalyticalPattern]:
        """
        Search for Analytical Patterns that match the given task.
        """
        params = _QueryParams()
        params.search_q = task
        # Let the matchmaker decide the threshold for search results
        # We might not get optimal results form the get go
        params.search_threshold = 0

        raw = await self.moma_svc.api.v1.aps.empty_path_segment.get(
            RequestConfiguration(query_parameters=params)
        )

        if not raw:
            return []

        data = json.loads(raw)
        items = data.get("aps")

        results: List[AnalyticalPattern] = []
        for item in items:
            try:
                results.append(AnalyticalPattern.model_validate(item))
            except Exception as e:
                logger.warning("Skipping AP %s: %s", item.get("id", "?"), e)

        return results

    async def get(self, id: str) -> AnalyticalPattern:
        """
        Retrieve an Analytical Pattern by its ID.
        """
        raw = await self.moma_svc.api.v1.aps.by_id(id).get()
        if not raw:
            raise ValueError(f"AP with id {id} not found")
        data = {
            "nodes": [
                {
                    "id": node.id,
                    "labels": node.labels,
                    "properties": node.properties.additional_data if node.properties else {},
                }
                for node in (raw.nodes or [])
            ],
            "edges": [edge.additional_data for edge in (raw.edges or [])],
        }
        return AnalyticalPattern.model_validate(data)

    async def find(self, id: str) -> Optional[AnalyticalPattern]:
        try:
            return await self.get(id)
        except APIError as e:
            if e.response_status_code == 404:
                return None
            raise

    async def save(self, ap: AnalyticalPattern) -> None:
        """POST /aps. moma refuses an AP whose operators already belong to another one."""
        body = AnalyticalPatternInput()
        body.additional_data = ap.model_dump(by_alias=True, mode="json")
        await self.moma_svc.api.v1.aps.empty_path_segment.post(body=body)
