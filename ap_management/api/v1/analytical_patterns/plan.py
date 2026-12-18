from logging import getLogger
from typing import List, Never

from fastapi import Depends, HTTPException
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from ap_management.di import get_planner
from ap_management.middlewares.auth import require_authentication
from ap_management.services.planner import Planner, PlanResult
from ap_management.services.planner_exceptions import (
    ApFetchError,
    DatasetFetchError,
    DatasetNotFoundError,
    MagicOperatorError,
    MatchmakerError,
    NoApFoundError,
    DatasetBindingError,
    NoCompatibleDatasetError,
    PlannerCompositionError,
)

logger = getLogger(__name__)


class PlanPayload(BaseModel):
    task: str = Field(description="The natural-language task to plan an AP for.")
    dataset_ids: List[str] = Field(
        default=[],
        description=(
            "IDs of the datasets the plan must run against, as returned by "
            "cross-dataset-discovery. Their types constrain which operators can apply "
            "and ground the suggested instantiation parameters. The planned AP contains "
            "no dataset nodes; it is only guaranteed to be compatible with them."
        ),
    )
    allow_magic_operator: bool = Field(
        default=False,
        description=(
            "Allow steps no catalogued AP covers to be filled by a generic LLM-backed "
            "'magic' operator, instead of failing with 404. Magic only transforms what a "
            "step already has: information no dataset holds is still a 404. Off by default."
        ),
    )
    allow_web_search: bool = Field(
        default=False,
        description=(
            "Allow steps that search the public web (the Web Search operator), only for "
            "information no selected dataset holds. The search text leaves the system, "
            "including values from the previous step's result. "
            "Off by default."
        ),
    )
    allow_model_knowledge: bool = Field(
        default=False,
        description=(
            "Allow facts no selected dataset holds to come from the LLM's memory, as a "
            "table joined to the datasets' rows (one row per entity they have), each row "
            "with the model's own confidence as its probability. Never for a column a "
            "dataset has, never an answer from memory alone. Off by default."
        ),
    )
    verbose: bool = Field(
        default=False,
        description=(
            "Also return `verbose_plan`: the matchmaker's reasoning, the composed steps "
            "and the suggested parameters with their types. Off by default: the plan "
            "itself is only `ap` and `state`."
        ),
    )


async def plan_ap(
    body: PlanPayload,
    planner: Planner = Depends(get_planner),
    _auth: Never = Depends(require_authentication()),
) -> PlanResult:
    try:
        result = await planner.plan(
            body.task,
            body.dataset_ids,
            allow_magic_operator=body.allow_magic_operator,
            allow_web_search=body.allow_web_search,
            allow_model_knowledge=body.allow_model_knowledge,
        )
        return JSONResponse(content=result.model_dump(
            mode="json", by_alias=True,
            exclude=None if body.verbose else {"verbose_plan"}))
    except NoApFoundError as e:
        raise HTTPException(status_code=404, detail=e.reason)
    except DatasetNotFoundError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except (MatchmakerError, ApFetchError, DatasetFetchError, MagicOperatorError) as e:
        logger.error("Upstream failure during planning: %s", e)
        raise HTTPException(status_code=502, detail=str(e))
    except (PlannerCompositionError, NoCompatibleDatasetError, DatasetBindingError) as e:
        raise HTTPException(status_code=422, detail=str(e))
    except Exception as e:
        logger.error("Unexpected error during planning: %s", e)
        raise HTTPException(
            status_code=500,
            detail="Unexpected error during planning. Check logs for details.",
        )
