"""Planner wiring, driven by stubs.

These assert structural invariants of the plan the planner builds -- which operator each
parameter belongs to, where a magic instruction lands -- so they must not depend on which
APs a live LLM happens to pick.
"""
from pathlib import Path

import pytest
from moma_management.domain.analytical_pattern import AnalyticalPattern
from moma_management.domain.generated.edges.edge_schema import EdgeLabel

from ap_management.internal.graph_utils import iter_operators
from ap_management.services.ap_catalog.local_catalog import LocalAPCatalog
from ap_management.services.composer import Composer, SimpleComposition
from ap_management.services.dataset_catalog import LocalDatasetCatalog
from ap_management.services.magic_operator import (
    INSTRUCTION_INPUT,
    MagicOperatorBuilder,
    MagicOperatorSpec,
)
from ap_management.services.matchmaker.matchmaker import (
    MAGIC_STEP_SENTINEL,
    ProblemResolution,
    TaskResolution,
)
from ap_management.services.planner import Planner, _bind_data, _composition_id
from ap_management.services.planner_exceptions import (
    DatasetBindingError,
    DatasetNotFoundError,
    NoApFoundError,
    NoCompatibleDatasetError,
)
from ap_management.services.value_suggester import ValueSuggester

ASSETS = Path(__file__).parent.parent / "assets"
NL_TO_SQL_AP = "0a79a9c7-76f3-4f96-be42-e6818793f182"
RELATIONAL_DATASET = "d1000000-0000-4000-8000-000000000001"
PDF_DATASET = "d2000000-0000-4000-8000-000000000001"

INSTRUCTION = "Rewrite the given SQL query as a haiku."


class _StubLLM:
    """Returns a fixed magic spec, and no parameter suggestions (so defaults win)."""

    def completion(self, messages, response_format, **kwargs):
        if response_format is MagicOperatorSpec:
            return MagicOperatorSpec(
                ap_name="Haiku SQL",
                ap_description="Rewrites a SQL query as a haiku.",
                instruction=INSTRUCTION,
                input_name="query",
            )
        return response_format(values=[])


class _StubMatchmaker:
    def __init__(self, *steps: TaskResolution, uncovered=()):
        self.steps = list(steps)
        self.uncovered = list(uncovered)

    async def resolve(self, task, datasets=None, *, allow_magic_operator=False, allow_web_search=False):
        return ProblemResolution(
            reasoning="stub", steps=self.steps, uncovered=self.uncovered)


def _planner(*steps: TaskResolution, uncovered=(), catalog=None, save=False) -> Planner:
    llm = _StubLLM()
    return Planner(
        matchmaker=_StubMatchmaker(*steps, uncovered=uncovered),
        composer=Composer(strategies=[SimpleComposition()], moma_svc=None),
        ap_catalog=catalog or LocalAPCatalog(ASSETS),
        value_suggester=ValueSuggester(llm),
        dataset_catalog=LocalDatasetCatalog(ASSETS / "datasets"),
        magic_operator_builder=MagicOperatorBuilder(llm, None),
        save_generated_aps=save,
    )


def _step(ap_id: str, role: str = "step") -> TaskResolution:
    return TaskResolution(role=role, analytical_pattern_id=ap_id)


@pytest.mark.asyncio
async def test_every_parameter_names_its_operator():
    """The AP Executor keys runtime state by operator node id, so every suggested
    parameter must carry the id of an operator that is actually in the AP."""
    result = await _planner(_step(NL_TO_SQL_AP), _step(MAGIC_STEP_SENTINEL, "haiku it")).plan(
        "translate then haiku", allow_magic_operator=True)

    operator_ids = {str(op.id) for op in iter_operators(result.ap)}
    assert result.verbose_plan.instantiation_parameters
    for parameter in result.verbose_plan.instantiation_parameters:
        assert parameter.operator_id in operator_ids
        assert parameter.operator_name


@pytest.mark.asyncio
async def test_wired_inputs_get_no_parameter():
    """A magic operator's payload arrives from upstream; only its instruction is left
    for the caller to supply."""
    result = await _planner(_step(NL_TO_SQL_AP), _step(MAGIC_STEP_SENTINEL, "haiku it")).plan(
        "translate then haiku", allow_magic_operator=True)

    magic_op = next(op for op in iter_operators(result.ap)
                    if "Magic_Operator" in op.labels)
    magic_params = {p.name: p.suggested_value
                    for p in result.verbose_plan.instantiation_parameters
                    if p.operator_id == str(magic_op.id)}

    assert magic_params == {INSTRUCTION_INPUT: INSTRUCTION}
    assert result.verbose_plan.used_magic_operator


@pytest.mark.asyncio
async def test_state_keys_inputs_by_operator():
    """The DMM executes {ap, state}, with state = {operator_id: {"inputs": {name: value}}}."""
    result = await _planner(_step(NL_TO_SQL_AP), _step(MAGIC_STEP_SENTINEL, "haiku it")).plan(
        "translate then haiku", allow_magic_operator=True)

    magic_op = next(op for op in iter_operators(result.ap)
                    if "Magic_Operator" in op.labels)
    state = result.model_dump(mode="json")["state"]

    assert state[str(magic_op.id)] == {"inputs": {INSTRUCTION_INPUT: INSTRUCTION}}
    assert set(state) == {p.operator_id for p in result.verbose_plan.instantiation_parameters}


@pytest.mark.asyncio
async def test_magic_is_opt_in():
    with pytest.raises(NoApFoundError):
        await _planner().plan("something uncovered")


@pytest.mark.asyncio
async def test_partially_covered_task_is_rejected():
    """Steps that cover only part of the task are not a plan: returning them would look
    like an answer while silently dropping the rest."""
    planner = _planner(
        _step(NL_TO_SQL_AP), uncovered=["Convert the SQL query to JSON"])

    with pytest.raises(NoApFoundError) as exc:
        await planner.plan(
            "Convert 'find my stuff' into SQL and then convert the SQL to JSON")
    assert "Convert the SQL query to JSON" in exc.value.reason


@pytest.mark.asyncio
async def test_gap_without_steps_still_falls_back_to_magic():
    result = await _planner(uncovered=["everything"]).plan(
        "something uncovered", allow_magic_operator=True)
    assert result.verbose_plan.used_magic_operator


@pytest.mark.asyncio
async def test_magic_answers_the_whole_task_when_nothing_matches():
    """No steps + the flag: the matchmaker's empty result becomes one synthetic magic
    step, which the compose loop turns into a single-operator AP."""
    result = await _planner().plan("something uncovered", allow_magic_operator=True)

    operators = list(iter_operators(result.ap))
    assert len(operators) == 1
    assert "Magic_Operator" in operators[0].labels
    assert result.verbose_plan.used_magic_operator

    instruction = next(
        p for p in result.verbose_plan.instantiation_parameters if p.name == "instruction")
    assert instruction.suggested_value == INSTRUCTION
    assert instruction.operator_id == str(operators[0].id)


@pytest.mark.asyncio
async def test_verbose_plan_explains_the_choice():
    result = await _planner(_step(NL_TO_SQL_AP, "Translate NL to SQL")).plan("list users")

    assert result.verbose_plan.reasoning == "stub"
    assert [(s.analytical_pattern_id, s.role) for s in result.verbose_plan.steps] == [
        (NL_TO_SQL_AP, "Translate NL to SQL")]


@pytest.mark.asyncio
async def test_incompatible_dataset_is_rejected():
    with pytest.raises(NoCompatibleDatasetError):
        await _planner(_step(NL_TO_SQL_AP)).plan("list users", [PDF_DATASET])


@pytest.mark.asyncio
async def test_compatible_dataset_is_reported():
    result = await _planner(_step(NL_TO_SQL_AP)).plan("list users", [RELATIONAL_DATASET])

    assert [d.id for d in result.verbose_plan.datasets] == [RELATIONAL_DATASET]
    assert "RelationalDatabase" in result.verbose_plan.datasets[0].kinds
    assert not result.verbose_plan.used_magic_operator


@pytest.mark.asyncio
async def test_unknown_dataset_is_rejected():
    with pytest.raises(DatasetNotFoundError):
        await _planner(_step(NL_TO_SQL_AP)).plan("list users", ["nope"])


# --- data inputs: the dataset node is wired into the plan -----------------------------

TEXT_TO_SQL_AP = "0b100000-0000-4000-8000-000000000001"
EXECUTE_SQL_AP = "0b200000-0000-4000-8000-000000000001"
DB_NODE = "d1000000-0000-4000-8000-000000000002"
TABLES = {"d1000000-0000-4000-8000-000000000003", "d1000000-0000-4000-8000-000000000007"}


def _operator(ap, name):
    return next(op for op in iter_operators(ap) if op.properties["name"] == name)


def _inputs_from(ap, node_id):
    """The operators an unmapped `input` edge from node_id feeds."""
    return [str(e.to) for e in ap.edges
            if str(e.from_) == node_id and EdgeLabel.input in e.labels
            and not (e.properties and e.properties.mapping)]


@pytest.mark.asyncio
async def test_data_input_gets_the_dataset_node_and_its_tables():
    before = await LocalAPCatalog(ASSETS).get(TEXT_TO_SQL_AP)

    result = await _planner(_step(TEXT_TO_SQL_AP)).plan("count students", [RELATIONAL_DATASET])

    ap = result.ap
    # Appended after the AP's own nodes, so index mappings into `nodes` stay valid.
    assert [str(n.id) for n in ap.nodes[:len(before.nodes)]] == [str(n.id) for n in before.nodes]
    assert {str(n.id) for n in ap.nodes[len(before.nodes):]} == {DB_NODE} | TABLES
    assert {str(e.from_) for e in ap.edges if EdgeLabel.contained_in in e.labels
            and str(e.to) == DB_NODE} == TABLES
    assert _inputs_from(ap, DB_NODE) == [str(_operator(ap, "Text to SQL").id)]
    # The node is the value: nothing is suggested for `db`.
    assert result.model_dump(mode="json")["state"] == {
        str(_operator(ap, "Text to SQL").id): {"inputs": {"question": None}}}


@pytest.mark.asyncio
async def test_a_chain_shares_one_dataset_node():
    result = await _planner(_step(TEXT_TO_SQL_AP), _step(EXECUTE_SQL_AP)).plan(
        "count students", [RELATIONAL_DATASET])

    ap = result.ap
    assert [str(n.id) for n in ap.nodes].count(DB_NODE) == 1
    assert sorted(_inputs_from(ap, DB_NODE)) == sorted(
        str(_operator(ap, name).id) for name in ("Text to SQL", "Execute SQL"))
    execute = result.model_dump(mode="json")["state"][str(_operator(ap, "Execute SQL").id)]
    assert execute == {"inputs": {"max_rows": 100}}


@pytest.mark.asyncio
async def test_a_parent_data_type_takes_the_node_of_a_subtype():
    """No node is labelled StructuredData: the input takes the RelationalDatabase."""
    ap = (await LocalAPCatalog(ASSETS).get(TEXT_TO_SQL_AP)).model_copy(deep=True)
    for port in _operator(ap, "Text to SQL").properties["inputs"]:
        if port["name"] == "db":
            port["type"] = "StructuredData"
    dataset = next(d for d in LocalDatasetCatalog(ASSETS / "datasets").catalog
                   if any(str(n.id) == RELATIONAL_DATASET for n in d.nodes))

    bound = _bind_data(ap, [dataset])

    assert _inputs_from(bound, DB_NODE) == [str(_operator(bound, "Text to SQL").id)]


@pytest.mark.asyncio
async def test_a_data_input_without_its_dataset_is_rejected():
    with pytest.raises(DatasetBindingError, match="needs one RelationalDatabase dataset"):
        await _planner(_step(TEXT_TO_SQL_AP)).plan("count students")


@pytest.mark.asyncio
async def test_a_typed_data_input_needs_that_kind_of_dataset():
    with pytest.raises(NoCompatibleDatasetError, match="Text to SQL requires RelationalDatabase"):
        await _planner(_step(TEXT_TO_SQL_AP)).plan("count students", [PDF_DATASET])


# ---- Saved compositions (SAVE_GENERATED_APS_IN_MOMA) ----

async def _chain(catalog, save=True):
    return await _planner(_step(TEXT_TO_SQL_AP), _step(EXECUTE_SQL_AP),
                          catalog=catalog, save=save).plan("count students", [RELATIONAL_DATASET])


@pytest.mark.asyncio
async def test_a_composition_is_saved_once_as_a_catalogue_ap_of_its_own():
    catalog = LocalAPCatalog(ASSETS)
    size = len(catalog.catalog)
    catalogued_ops = {str(op.id) for id in (TEXT_TO_SQL_AP, EXECUTE_SQL_AP)
                      for op in iter_operators(await catalog.get(id))}

    first = await _chain(catalog)

    saved = await catalog.find(str(first.ap.root.id))
    assert saved is not None and len(catalog.catalog) == size + 1
    assert saved.root.properties["name"] == "Text to SQL → Execute SQL"
    assert saved.root.properties["composedFrom"] == [TEXT_TO_SQL_AP, EXECUTE_SQL_AP]
    # moma refuses operators that already belong to another AP.
    assert not {str(op.id) for op in iter_operators(saved)} & catalogued_ops
    # Saved as a template: the dataset is bound in the plan only.
    assert DB_NODE not in {str(n.id) for n in saved.nodes}
    assert DB_NODE in {str(n.id) for n in first.ap.nodes}
    # The plan runs what moma holds: same root, same steps.
    assert {str(op.id) for op in iter_operators(first.ap)} == {
        str(op.id) for op in iter_operators(saved)}

    second = await _chain(catalog)
    assert second.ap.root.id == first.ap.root.id
    assert len(catalog.catalog) == size + 1


@pytest.mark.asyncio
async def test_a_new_operator_version_gives_a_new_composition():
    catalog = LocalAPCatalog(ASSETS)
    parts = [await catalog.get(TEXT_TO_SQL_AP), await catalog.get(EXECUTE_SQL_AP)]
    before = _composition_id(parts)
    next(iter_operators(parts[1])).properties["version"] = "2.0.0"
    assert _composition_id(parts) != before


@pytest.mark.asyncio
async def test_nothing_is_saved_when_switched_off_nor_for_one_step_or_magic_plans():
    catalog = LocalAPCatalog(ASSETS)
    size = len(catalog.catalog)

    off = await _chain(catalog, save=False)
    await _planner(_step(TEXT_TO_SQL_AP), catalog=catalog, save=True).plan(
        "count students", [RELATIONAL_DATASET])
    await _planner(_step(NL_TO_SQL_AP), _step(MAGIC_STEP_SENTINEL, "haiku it"),
                   catalog=catalog, save=True).plan("translate then haiku", allow_magic_operator=True)

    assert len(catalog.catalog) == size
    assert await catalog.find(str(off.ap.root.id)) is None


@pytest.mark.asyncio
async def test_a_fan_out_is_not_saved():
    """Text to SQL feeding both Execute SQL and another step has two last operators:
    the catalogue cannot describe it, so it stays out of moma."""
    catalog = LocalAPCatalog(ASSETS)
    size = len(catalog.catalog)
    chain = (await _chain(catalog, save=False)).ap
    graph = chain.model_dump(mode="json", by_alias=True)
    last = next(n for n in graph["nodes"] if n["properties"].get("name") == "Execute SQL"
                and "Operator" in n["labels"])
    twin = {**last, "id": "00000000-0000-4000-8000-0000000000aa"}
    graph["nodes"].append(twin)
    graph["edges"] += [{**e, "from": twin["id"]} for e in graph["edges"] if e["from"] == last["id"]]
    parts = [await catalog.get(TEXT_TO_SQL_AP), await catalog.get(EXECUTE_SQL_AP)]

    planner = _planner(catalog=catalog, save=True)
    result = await planner._saved_composition(AnalyticalPattern.model_validate(graph), parts)

    assert len(catalog.catalog) == size
    assert len(list(iter_operators(result))) == 3


@pytest.mark.asyncio
async def test_a_failed_save_still_returns_the_plan():
    class _Down(LocalAPCatalog):
        async def save(self, ap):
            raise RuntimeError("moma is down")

    catalog = _Down(ASSETS)
    result = await _chain(catalog)

    assert result.ap.root.properties["name"] == "Text to SQL → Execute SQL"
    assert await catalog.find(str(result.ap.root.id)) is None
