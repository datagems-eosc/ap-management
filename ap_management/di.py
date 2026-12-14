import logging
from functools import lru_cache
from os import getenv
from pathlib import Path
from typing import Optional

from dotenv import load_dotenv
from fastapi import Depends
from fastapi.security import HTTPAuthorizationCredentials
from kiota_abstractions.authentication import AuthenticationProvider
from kiota_abstractions.authentication.anonymous_authentication_provider import (
    AnonymousAuthenticationProvider,
)
from kiota_abstractions.request_information import RequestInformation
from kiota_http.httpx_request_adapter import HttpxRequestAdapter

from ap_management.internal.llm import LLM
from ap_management.middlewares.auth import bearer_scheme
from ap_management.services.ap_catalog.catalog import APCatalog
from ap_management.services.ap_catalog.local_catalog import LocalAPCatalog
from ap_management.services.ap_catalog.moma_catalog import MomaCatalog
from ap_management.services.authentication import Authentication
from ap_management.services.composer import AgenticComposition, Composer
from ap_management.services.composer.strategies.simple import SimpleComposition
from ap_management.services.dataset_catalog import DatasetCatalog, MomaDatasetCatalog
from ap_management.services.magic_operator import (
    DEFAULT_OPERATOR_NAME,
    MagicOperatorBuilder,
)
from ap_management.services.matchmaker import Matchmaker
from ap_management.services.planner import Planner
from ap_management.services.query_strategy import QueryStrategy
from ap_management.services.value_suggester import ValueSuggester

from .generated.moma_management.moma_management_client import MomaManagementClient
from .logger import configure_logging

load_dotenv()
configure_logging()


logger = logging.getLogger(__name__)


def get_llm(model_variable: str = "LLM_API_MODEL") -> LLM:
    api_base = getenv("LLM_API_BASE")
    api_key = getenv("LLM_API_KEY", None)
    model = getenv(model_variable) or getenv("LLM_API_MODEL")
    ssl_verify = getenv("LLM_SSL_VERIFY", "true").lower() == "true"

    if not all([api_base, model]):
        raise ValueError(
            "Missing required environment variables for LLM explanation: LLM_API_BASE, LLM_API_MODEL"
        )

    return LLM(api_base, model, api_key, ssl_verify=ssl_verify)


class ForwardedBearer(AuthenticationProvider):
    """Sends the caller's own bearer token to moma-management, which checks it itself."""

    def __init__(self, token: str):
        self.token = token

    async def authenticate_request(
        self, request: RequestInformation, additional_authentication_context: dict = {}
    ) -> None:
        request.headers.try_add("Authorization", f"Bearer {self.token}")


def get_moma_svc(
    credentials: Optional[HTTPAuthorizationCredentials] = Depends(bearer_scheme),
) -> MomaManagementClient:
    """A moma-management client acting as the caller: their token, if any, is forwarded."""
    base_url = getenv("MOMA_MANAGEMENT_BASE_URL",
                      "http://moma-management:5000")
    adapter = HttpxRequestAdapter(
        ForwardedBearer(credentials.credentials) if credentials
        else AnonymousAuthenticationProvider()
    )
    adapter.base_url = base_url

    return MomaManagementClient(adapter)


def get_composer(moma_svc: MomaManagementClient = Depends(get_moma_svc)) -> Composer:
    """
    Retrieve the composer with all the strategies configured.
    """

    return Composer(
        strategies=[
            SimpleComposition(),
            AgenticComposition(get_llm())
        ],
        moma_svc=moma_svc
    )


def get_catalog(moma_svc: MomaManagementClient = Depends(get_moma_svc)) -> APCatalog:
    # return LocalAPCatalog(Path("/workspaces/ap-management/assets"))
    return MomaCatalog(moma_svc)


def get_matchmaker(catalog: APCatalog = Depends(get_catalog)) -> Matchmaker:
    return Matchmaker(llm=get_llm(), catalog=catalog)


def get_value_suggester() -> ValueSuggester:
    return ValueSuggester(llm=get_llm())


def get_dataset_catalog(moma_svc: MomaManagementClient = Depends(get_moma_svc)) -> DatasetCatalog:
    return MomaDatasetCatalog(moma_svc)


def get_magic_operator_builder(
    moma_svc: MomaManagementClient = Depends(get_moma_svc),
) -> MagicOperatorBuilder:
    return MagicOperatorBuilder(
        llm=get_llm(),
        moma_svc=moma_svc,
        # The AP Executor slugifies this into the Consul service name it resolves the
        # operator under ("Magic Operator" -> "magic-operator"), so it must match the
        # name the magic operator deployment registers itself with.
        operator_name=getenv("MAGIC_OPERATOR_NAME", DEFAULT_OPERATOR_NAME),
        # Left unset on purpose: pinning a version filters Consul on Service.Meta.version,
        # which consul-k8s Service Sync cannot set.
        version=getenv("MAGIC_OPERATOR_VERSION") or None,
    )


def get_planner(
    matchmaker: Matchmaker = Depends(get_matchmaker),
    composer: Composer = Depends(get_composer),
    ap_catalog: APCatalog = Depends(get_catalog),
    value_suggester: ValueSuggester = Depends(get_value_suggester),
    dataset_catalog: DatasetCatalog = Depends(get_dataset_catalog),
    magic_operator_builder: MagicOperatorBuilder = Depends(get_magic_operator_builder),
) -> Planner:
    return Planner(
        matchmaker=matchmaker,
        composer=composer,
        ap_catalog=ap_catalog,
        value_suggester=value_suggester,
        dataset_catalog=dataset_catalog,
        magic_operator_builder=magic_operator_builder,
        # Writing SQL over several datasets needs a stronger model than the rest.
        query_strategy=QueryStrategy(llm=get_llm("QUERY_LLM_MODEL"), catalog=ap_catalog),
        save_generated_aps=getenv("SAVE_GENERATED_APS_IN_MOMA", "false").lower() == "true",
    )


@lru_cache(maxsize=1)
def get_authentication_service() -> Optional[Authentication]:
    """Return a JwtValidator configured from environment variables."""
    if not getenv("OIDC_ISSUER"):
        logger.warning("OIDC_ISSUER not set, authentication disabled")
        return None

    return Authentication(
        issuer=getenv("OIDC_ISSUER", ""),
        ttl=int(getenv("JWKS_TTL_SECONDS", "300")),
        client_id=getenv("OIDC_CLIENT_ID") or None,
        client_secret=getenv("OIDC_CLIENT_SECRET") or None,
        exchange_scope=getenv("OIDC_EXCHANGE_SCOPE"),
    )
