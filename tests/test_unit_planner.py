from uuid import uuid4
"""Planner wiring, driven by stubs.

These assert structural invariants of the plan the planner builds -- which operator each
parameter belongs to, where a magic instruction lands -- so they must not depend on which
APs a live LLM happens to pick.
"""
from pathlib import Path

import pytest
from moma_management.domain.analytical_pattern import AnalyticalPattern
from moma_management.domain.dataset import Dataset
from moma_management.domain.generated.edges.edge_schema import EdgeLabel

from ap_management.internal.graph_utils import find_entry_operator, find_terminal_operator, iter_operators
from ap_management.services.ap_catalog.local_catalog import LocalAPCatalog
from ap_management.services.composer import Composer, SimpleComposition
from ap_management.services.composer.exceptions import CompositionImpossibleError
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
from ap_management.services.query_strategy import QueryStrategy, merged_schema
from ap_management.services.planner_exceptions import (
    DatasetBindingError,
    DatasetNotFoundError,
    NoApFoundError,
    NoCompatibleDatasetError,
    PlannerCompositionError,
)
from ap_management.services.value_suggester import ValueSuggester

ASSETS = Path(__file__).parent.parent / "assets"
NL_TO_SQL_AP = "0a79a9c7-76f3-4f96-be42-e6818793f182"
RELATIONAL_DATASET = "d1000000-0000-4000-8000-000000000001"
PDF_DATASET = "d2000000-0000-4000-8000-000000000001"
F1_DATASET = "d5000000-0000-4000-8000-000000000001"
MOVIES_DATASET = "d6000000-0000-4000-8000-000000000001"
EXECUTE_SQL_AP = "0b200000-0000-4000-8000-000000000001"
MATCH_AND_QUERY_AP = "0b300000-0000-4000-8000-000000000001"
CROSS_SQL = ("SELECT c.country, COUNT(*) AS movies FROM relf1__circuits c"
             " JOIN wikidata_movies__movie_countries m ON m.country = c.country GROUP BY c.country")

INSTRUCTION = "Rewrite the given SQL query as a haiku."


class _StubLLM:
    """Returns a fixed magic spec, no parameter suggestions (so defaults win), and
    `sql` as the query strategy's SQL."""

    def __init__(self, sql=CROSS_SQL):
        self.sql = sql
        self.prompts: list[str] = []

    def text(self, prompt, **kwargs):
        self.prompts.append(prompt)
        return self.sql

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
    """Answers with the given steps. With magic off, like the real matchmaker, it cannot
    use a magic step: that step's role comes back uncovered instead."""

    def __init__(self, *steps: TaskResolution, uncovered=()):
        self.steps = list(steps)
        self.uncovered = list(uncovered)
        self.calls: list[bool] = []  # allow_magic_operator of each call

    async def resolve(self, task, datasets=None, *, allow_magic_operator=False, allow_web_search=False):
        self.calls.append(allow_magic_operator)
        magic = [s for s in self.steps if s.analytical_pattern_id == MAGIC_STEP_SENTINEL]
        if allow_magic_operator or not magic:
            return ProblemResolution(reasoning="stub", steps=self.steps, uncovered=self.uncovered)
        return ProblemResolution(
            reasoning="stub", steps=[s for s in self.steps if s not in magic],
            uncovered=self.uncovered + [s.role for s in magic])


def _planner(*steps: TaskResolution, uncovered=(), catalog=None, save=False, llm=None,
             query=False) -> Planner:
    llm = llm or _StubLLM()
    catalog = catalog or LocalAPCatalog(ASSETS)
    return Planner(
        matchmaker=_StubMatchmaker(*steps, uncovered=uncovered),
        composer=Composer(strategies=[SimpleComposition()], moma_svc=None),
        ap_catalog=catalog,
        value_suggester=ValueSuggester(llm),
        dataset_catalog=LocalDatasetCatalog(ASSETS / "datasets"),
        magic_operator_builder=MagicOperatorBuilder(llm, None),
        query_strategy=QueryStrategy(llm, catalog) if query else None,
        save_generated_aps=save,
    )


# Two CSV datasets for the query strategy: F1 circuits and the countries of movies.
QUERY_DATASETS = Path(__file__).parent / "query_datasets"


def _query_planner(*steps: TaskResolution, **kwargs) -> Planner:
    planner = _planner(*steps, query=True, **kwargs)
    planner.dataset_catalog.catalog += [Dataset.model_validate_json(p.read_text())
                                        for p in sorted(QUERY_DATASETS.glob("*.json"))]
    return planner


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
async def test_a_step_not_wired_to_the_previous_one_is_refused():
    """The composer only adds a `follows` edge when it cannot wire two steps: the plan
    would end in two answers, and chaining a third step used to be an HTTP 500."""
    class _Unwired:
        async def compose(self, ap1, ap2):
            # AP2's operator joins AP1's root and only `follows` AP1's last operator, as
            # the composer leaves it when no output fits: one line by run order, but no
            # value reaches AP2.
            root1, root2 = str(ap1.root.id), str(ap2.root.id)
            dump = lambda items: [i.model_dump(mode="json", by_alias=True) for i in items]
            edges = dump(ap1.edges or []) + dump(ap2.edges or [])
            for e in edges:
                e["from"] = root1 if e["from"] == root2 else e["from"]
            edges.append({"from": str(next(iter_operators(ap2)).id),
                          "to": str(find_terminal_operator(ap1).id), "labels": ["follows"]})
            return AnalyticalPattern.model_validate({
                "nodes": dump(ap1.nodes) + dump(n for n in ap2.nodes if str(n.id) != root2),
                "edges": edges,
            })

    planner = _planner(_step(NL_TO_SQL_AP), _step(MAGIC_STEP_SENTINEL, "haiku it"))
    planner.composer = _Unwired()
    with pytest.raises(PlannerCompositionError, match="'haiku it' takes nothing from the step before"):
        await planner.plan("translate then haiku", allow_magic_operator=True)


@pytest.mark.asyncio
async def test_a_step_wired_to_an_earlier_step_than_the_last_is_refused():
    """The composer may wire a new step to the first step's output instead of the last
    one's: data flows, but the last step stays a final step next to the new one. Seen
    live (MCQ, explain, then Web Search on the MCQs): the next magic step was a 500."""
    class _FromFirst:
        async def compose(self, ap1, ap2):
            # AP2's operator reads the first operator's output and only follows it.
            root1, root2 = str(ap1.root.id), str(ap2.root.id)
            first = str(find_entry_operator(ap1).id)
            dump = lambda items: [i.model_dump(mode="json", by_alias=True) for i in items]
            edges = dump(ap1.edges or []) + dump(ap2.edges or [])
            for e in edges:
                e["from"] = root1 if e["from"] == root2 else e["from"]
            produced = str(uuid4())
            op2 = str(next(iter_operators(ap2)).id)
            edges += [{"from": first, "to": produced, "labels": ["output"]},
                      {"from": produced, "to": op2, "labels": ["input"]},
                      {"from": op2, "to": first, "labels": ["follows"]}]
            return AnalyticalPattern.model_validate({
                "nodes": dump(ap1.nodes) + dump(n for n in ap2.nodes if str(n.id) != root2)
                + [{"id": produced, "labels": ["ResultType", "string"], "properties": {"name": "sql"}}],
                "edges": edges,
            })

    planner = _planner(_step(NL_TO_SQL_AP), _step(MAGIC_STEP_SENTINEL, "explain it"),
                       _step(MAGIC_STEP_SENTINEL, "haiku it"))
    planner.composer = _FromFirst()
    with pytest.raises(PlannerCompositionError, match="'haiku it' reads from an earlier step"):
        await planner.plan("translate, explain, then haiku", allow_magic_operator=True)


@pytest.mark.asyncio
async def test_missing_information_is_refused_even_with_magic():
    """A magic step would answer the missing part from the LLM's memory."""
    with pytest.raises(NoApFoundError) as exc:
        await _planner(_step(NL_TO_SQL_AP), uncovered=["The track length: no column holds it"]).plan(
            "Which circuit hosted most races, and how long is its track?", allow_magic_operator=True)
    assert "The track length" in exc.value.reason


@pytest.mark.asyncio
async def test_no_steps_is_refused_even_with_magic():
    """Nothing matches: no magic step answering the whole task from the LLM's memory."""
    with pytest.raises(NoApFoundError):
        await _planner().plan("What will the weather be in Monaco tomorrow?", allow_magic_operator=True)


@pytest.mark.asyncio
async def test_catalogue_alone_is_tried_first_even_with_magic_allowed():
    planner = _planner(_step(NL_TO_SQL_AP))
    result = await planner.plan("list users", allow_magic_operator=True)

    assert planner.matchmaker.calls == [False]
    assert result.verbose_plan.strategy == "catalogue"


@pytest.mark.asyncio
async def test_magic_is_tried_only_when_the_catalogue_alone_leaves_a_gap():
    planner = _planner(_step(NL_TO_SQL_AP), _step(MAGIC_STEP_SENTINEL, INSTRUCTION))
    result = await planner.plan("translate then haiku", allow_magic_operator=True)

    assert planner.matchmaker.calls == [False, True]
    assert result.verbose_plan.strategy == "catalogue_with_magic"


@pytest.mark.asyncio
async def test_without_magic_the_gap_is_reported():
    with pytest.raises(NoApFoundError) as exc:
        await _planner(_step(NL_TO_SQL_AP), _step(MAGIC_STEP_SENTINEL, INSTRUCTION)).plan("translate then haiku")
    assert INSTRUCTION in exc.value.reason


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
async def test_with_two_relational_datasets_sql_runs_on_the_one_the_step_chose():
    other = RELATIONAL_DATASET.replace("d1", "d3", 1)
    planner = _planner(TaskResolution(role="count", analytical_pattern_id=TEXT_TO_SQL_AP,
                                      dataset_id=other))
    text = (ASSETS / "datasets" / "01_relational_db.json").read_text()
    planner.dataset_catalog.catalog.append(
        Dataset.model_validate_json(text.replace("d1000000-", "d3000000-")))

    result = await planner.plan("count students", [RELATIONAL_DATASET, other])

    assert _inputs_from(result.ap, DB_NODE.replace("d1", "d3", 1)) == [
        str(_operator(result.ap, "Text to SQL").id)]
    assert DB_NODE not in {str(n.id) for n in result.ap.nodes}
    assert [d.id for d in result.verbose_plan.datasets] == [other]


@pytest.mark.asyncio
async def test_a_dataset_no_step_names_is_still_bound_when_unambiguous():
    """The LLM leaves dataset_id empty now and then: only a choice between several
    datasets of the input's type uses it."""
    planner = _planner(TaskResolution(role="count", analytical_pattern_id=TEXT_TO_SQL_AP,
                                      dataset_id=PDF_DATASET))

    result = await planner.plan("count students", [RELATIONAL_DATASET, PDF_DATASET])

    assert _inputs_from(result.ap, DB_NODE) == [str(_operator(result.ap, "Text to SQL").id)]
    assert [d.id for d in result.verbose_plan.datasets] == [RELATIONAL_DATASET]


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


# --- the query strategy -----------------------------------------------------------

@pytest.mark.asyncio
async def test_query_strategy_matches_values_then_runs_one_query_over_both_datasets():
    """No catalogued AP covers the question: one SQL query over F1 and the movies. It joins
    the two datasets, so the plan is the catalogued Join sources -> Explain SQL, which
    matches the values and rewrites the query at run time."""
    planner = _query_planner(uncovered=["count movies per circuit country"])
    result = await planner.plan("movies per F1 circuit country", [F1_DATASET, MOVIES_DATASET])

    assert result.verbose_plan.strategy == "query"
    assert str(result.ap.root.id) == MATCH_AND_QUERY_AP
    match_op, explain_op = iter_operators(result.ap)
    inputs = result.state[str(match_op.id)]["inputs"]
    assert "relf1__circuits" in inputs["sql_query"]
    assert "wikidata_movies__movie_countries" in inputs["sql_query"]
    # The query goes as written: the rewrite through the mapping tables is the operator's.
    assert "match_" not in inputs["sql_query"]
    # moma's labels for both datasets' tables travel; the rewrite is the operator's.
    assert set(inputs["schema_info"]) == {"relf1__circuits", "wikidata_movies__movie_countries"}
    assert "samples" not in inputs["schema_info"]["relf1__circuits"]
    # `nodes` and `edges` come from Join sources: no suggested value for them.
    assert result.state.get(str(explain_op.id), {"inputs": {}})["inputs"] == {}
    # Only Join sources reads the datasets; Explain SQL reads the files it wrote.
    data_ids = {str(n.id) for n in result.ap.nodes if "CsvSet" in n.labels}
    assert {(str(e.from_), str(e.to)) for e in result.ap.edges
            if EdgeLabel.input in e.labels and str(e.from_) in data_ids} == \
        {(i, str(match_op.id)) for i in data_ids}
    assert len(data_ids) == 2
    assert {d.id for d in result.verbose_plan.datasets} == {F1_DATASET, MOVIES_DATASET}
    # The prompt holds both datasets' tables with the profiler's samples.
    assert '"relf1__circuits"' in planner.query_strategy.llm.prompts[0]
    assert "Silverstone" in planner.query_strategy.llm.prompts[0]


@pytest.mark.asyncio
async def test_without_a_matching_ap_the_join_stays_exact():
    """DataGEMS: Execute SQL alone in the catalogue."""
    planner = _query_planner(uncovered=["count movies per circuit country"])
    planner.ap_catalog.catalog[:] = [ap for ap in planner.ap_catalog.catalog
                                     if str(ap.root.id) != MATCH_AND_QUERY_AP]
    result = await planner.plan("movies per F1 circuit country", [F1_DATASET, MOVIES_DATASET])

    assert str(result.ap.root.id) == EXECUTE_SQL_AP
    operator = next(iter_operators(result.ap))
    sql = result.state[str(operator.id)]["inputs"]["sql_query"]
    assert "m.country = c.country" in sql and "match_" not in sql


@pytest.mark.asyncio
async def test_a_fan_out_in_the_catalogue_does_not_stop_the_query_strategy():
    """A fan-out anyone saved in moma must not fail every plan over two datasets."""
    planner = _query_planner(uncovered=["count movies per circuit country"])
    fan_out = AnalyticalPattern.model_validate_json((ASSETS / "06_ap_two_op_chain.json").read_text())
    fan_out.edges = [e for e in fan_out.edges if EdgeLabel.follows not in e.labels]
    planner.ap_catalog.catalog.insert(0, fan_out)

    result = await planner.plan("movies per F1 circuit country", [F1_DATASET, MOVIES_DATASET])

    assert str(result.ap.root.id) == MATCH_AND_QUERY_AP


@pytest.mark.asyncio
async def test_query_strategy_comes_after_the_catalogue():
    llm = _StubLLM()
    result = await _query_planner(_step(NL_TO_SQL_AP), llm=llm).plan("translate", [F1_DATASET])
    assert result.verbose_plan.strategy == "catalogue"
    assert llm.prompts == []


@pytest.mark.asyncio
async def test_a_query_over_both_datasets_beats_a_catalogue_plan_over_one():
    """A catalogued plan on F1 alone answers half of a question about F1 and the movies."""
    on_f1 = TaskResolution(role="count", analytical_pattern_id=EXECUTE_SQL_AP, dataset_id=F1_DATASET)
    result = await _query_planner(on_f1).plan("movies per circuit country", [F1_DATASET, MOVIES_DATASET])
    assert result.verbose_plan.strategy == "query"

    llm = _StubLLM("SELECT name FROM relf1__circuits")
    result = await _query_planner(on_f1, llm=llm).plan("circuit names", [F1_DATASET, MOVIES_DATASET])
    assert result.verbose_plan.strategy == "catalogue"
    assert len(llm.prompts) == 1
    # The catalogued plan reads F1 only: the input taking several datasets gets the chosen one.
    assert [d.id for d in result.verbose_plan.datasets] == [F1_DATASET]


@pytest.mark.asyncio
async def test_catalogued_steps_that_do_not_chain_give_way_to_the_query_strategy():
    """Seen live (nationality chain, F1 + movies): the catalogue picked one AP per dataset,
    the composer could not wire the second to the first, and the plan was a 422 although
    one query over both datasets answers."""
    class _NoChain:
        async def compose(self, ap1, ap2):
            raise CompositionImpossibleError("AP2 requires input 'question'")

    on_f1 = TaskResolution(role="top nationality", analytical_pattern_id=EXECUTE_SQL_AP, dataset_id=F1_DATASET)
    on_movies = TaskResolution(role="movies there", analytical_pattern_id=EXECUTE_SQL_AP,
                               dataset_id=MOVIES_DATASET)
    planner = _query_planner(on_f1, on_movies)
    planner.composer = _NoChain()
    result = await planner.plan("movies of the top nationality", [F1_DATASET, MOVIES_DATASET])
    assert result.verbose_plan.strategy == "query"

    # No later pass applies: the composition error, not a vaguer one.
    planner = _planner(on_f1, on_movies)
    planner.composer = _NoChain()
    with pytest.raises(PlannerCompositionError, match="requires input 'question'"):
        await planner.plan("movies of the top nationality")


@pytest.mark.asyncio
async def test_a_catalogue_plan_that_does_not_fit_the_datasets_gives_way_to_the_query_strategy():
    """Seen live (top 5 circuit countries, F1 + movies): the catalogue plan won over a
    query reading as many datasets, then could not take the datasets (a 422), although
    the query answers."""
    on_f1 = TaskResolution(role="count", analytical_pattern_id=TEXT_TO_SQL_AP, dataset_id=F1_DATASET)
    llm = _StubLLM("SELECT name FROM relf1__circuits")
    result = await _query_planner(on_f1, llm=llm).plan("circuit names", [F1_DATASET, MOVIES_DATASET])
    assert result.verbose_plan.strategy == "query"

    # No later pass applies: the catalogue plan's error, not a vaguer one.
    planner = _query_planner(on_f1)
    planner.query_strategy = None
    with pytest.raises(NoCompatibleDatasetError, match="Text to SQL requires RelationalDatabase"):
        await planner.plan("circuit names", [F1_DATASET, MOVIES_DATASET])


@pytest.mark.asyncio
async def test_no_query_falls_through_to_magic():
    planner = _query_planner(_step(MAGIC_STEP_SENTINEL, "haiku it"), llm=_StubLLM("UNSUPPORTED"))
    result = await planner.plan("haiku", [F1_DATASET], allow_magic_operator=True)
    assert result.verbose_plan.strategy == "catalogue_with_magic"
    with pytest.raises(NoApFoundError):
        await planner.plan("haiku", [F1_DATASET])


@pytest.mark.asyncio
async def test_a_partly_covered_task_on_one_dataset_goes_to_magic_not_to_a_query():
    """"Generate questions and explain them": the catalogue generates, a magic step
    explains. A query over the dataset would return rows and drop the explanation."""
    llm = _StubLLM("SELECT name FROM relf1__circuits")
    planner = _query_planner(_step(NL_TO_SQL_AP, "generate"), _step(MAGIC_STEP_SENTINEL, "explain"), llm=llm)
    result = await planner.plan("generate and explain", [F1_DATASET], allow_magic_operator=True)
    assert result.verbose_plan.strategy == "catalogue_with_magic"
    assert llm.prompts == []


def test_merged_schema_names_tables_by_data_node():
    """`<data node name>__<table>`; a data node whose name the operator cannot use as a
    prefix (`enrolment-pg`) leaves its dataset out."""
    graphs = [Dataset.model_validate_json(p.read_text())
              for p in (ASSETS / "datasets" / "01_relational_db.json", QUERY_DATASETS / "f1.json")]
    schema, owners = merged_schema(graphs)
    assert set(schema) == {"relf1__circuits"}
    assert schema["relf1__circuits"]["columns"] == ["circuitId", "name", "country"]
    assert schema["relf1__circuits"]["samples"]["country"] == ["UK", "Italy"]
    # moma's `semanticType` and `description` reach the schema the joins are worded from; a
    # column without them (circuitId) has no entry.
    assert schema["relf1__circuits"]["semantic_types"] == {"country": "country name"}
    assert schema["relf1__circuits"]["descriptions"] == {"country": "The country in which the circuit is located."}
    assert owners == {"relf1__circuits": F1_DATASET}


# --- model memory ---------------------------------------------------------------------

from ap_management.services.query_strategy import (
    MEMORY,
    WEB,
    MemoryColumn,
    MemoryTable,
    MemoryTables,
    builds_source_table,
    dataset_first,
    source_refusal,
    values_query,
)

LENGTHS_SQL = ("SELECT c.name, m.length_km FROM relf1__circuits AS c "
               "JOIN memory__circuit_lengths AS m ON c.name = m.name WHERE c.country = 'Italy'")


class _MemoryLLM(_StubLLM):
    """Declares a table of circuit lengths when asked which facts the schema lacks."""

    def __init__(self, sql=LENGTHS_SQL):
        super().__init__(sql)
        self.declared = 0

    def completion(self, messages, response_format, **kwargs):
        if response_format is MemoryTables:
            self.declared += 1
            return MemoryTables(tables=[MemoryTable(
                name="circuit_lengths", description="Formula 1 circuit track lengths",
                columns=[MemoryColumn(name="name", description="circuit name"),
                         MemoryColumn(name="length_km", description="track length in km")])])
        return super().completion(messages, response_format, **kwargs)


@pytest.mark.asyncio
async def test_a_fact_no_dataset_holds_comes_from_model_memory_when_allowed():
    llm = _MemoryLLM()
    planner = _query_planner(uncovered=["track lengths"], llm=llm)
    result = await planner.plan("races and track length of each Italian circuit", [F1_DATASET],
                                allow_model_knowledge=True)

    assert result.verbose_plan.strategy == "query"
    assert str(result.ap.root.id) == MATCH_AND_QUERY_AP
    match_op = next(op for op in iter_operators(result.ap) if op.properties["name"] == "Join sources")
    inputs = result.state[str(match_op.id)]["inputs"]
    assert "memory__circuit_lengths" in inputs["sql_query"]
    # Join sources joins the table: its mark and its columns travel in schema_info.
    memory = inputs["schema_info"]["memory__circuit_lengths"]
    assert memory["source"] == MEMORY and memory["columns"] == ["name", "length_km"]
    assert memory["description"] == "Formula 1 circuit track lengths"
    # Only the dataset is bound; memory is no dataset.
    assert [d.id for d in result.verbose_plan.datasets] == [F1_DATASET]
    assert "model's memory" in result.verbose_plan.reasoning
    # The query writer saw the memory table in its schema.
    assert '"memory__circuit_lengths"' in llm.prompts[0]

    # The table gets its own branch: Execute SQL lists the Italian circuits, Ask model
    # knowledge builds one row per circuit, and Join sources takes it in `tables`.
    ops = {op.properties["name"]: op for op in iter_operators(result.ap)}
    assert set(ops) == {"Join sources", "Explain SQL", "Execute SQL", "Ask model knowledge"}
    run, ask = str(ops["Execute SQL"].id), str(ops["Ask model knowledge"].id)
    assert result.state[run]["inputs"] == {
        "sql_query": "SELECT DISTINCT c.name AS name FROM relf1__circuits AS c WHERE c.country = 'Italy'",
        "max_rows": 200}
    assert result.state[ask]["inputs"] == {"table": {
        "name": "memory__circuit_lengths", "columns": ["name", "length_km"],
        "description": "Formula 1 circuit track lengths",
        "predicates": []}}
    assert inputs["tables"] == {}
    edges = result.ap.edges
    mapped = {(str(e.from_), str(e.to)): e.properties.mapping for e in edges
              if e.properties and e.properties.mapping}
    [(values, _)] = [(to, m) for (frm, to), m in mapped.items() if frm == run]
    assert mapped[(values, ask)] == {"to['inputs']['values']": "from['values']"}
    [built] = [to for (frm, to) in mapped if frm == ask]
    assert mapped[(built, str(match_op.id))] == {
        "to['inputs']['tables']['memory__circuit_lengths']": "from['table']"}
    follows = {(str(e.from_), str(e.to)) for e in edges if EdgeLabel.follows in e.labels}
    assert {(ask, run), (str(match_op.id), ask)} <= follows
    # Execute SQL reads the dataset the query reads.
    assert any(str(e.to) == run and EdgeLabel.input in e.labels and not (e.properties and e.properties.mapping)
               for e in edges)


@pytest.mark.asyncio
async def test_without_a_source_ap_no_memory_table_is_used():
    """Join sources no longer builds memory tables itself: no branch, no query."""
    planner = _query_planner(uncovered=["track lengths"], llm=_MemoryLLM())
    planner.ap_catalog.catalog[:] = [ap for ap in planner.ap_catalog.catalog
                                     if not builds_source_table(ap)]
    with pytest.raises(NoApFoundError):
        await planner.plan("races and track length of each Italian circuit", [F1_DATASET],
                           allow_model_knowledge=True)


@pytest.mark.asyncio
async def test_without_the_flag_no_memory_table_is_declared():
    llm = _MemoryLLM()
    planner = _query_planner(uncovered=["track lengths"], llm=llm)
    with pytest.raises(NoApFoundError):
        await planner.plan("races and track length of each Italian circuit", [F1_DATASET])
    assert llm.declared == 0


@pytest.mark.asyncio
async def test_an_answer_from_memory_alone_is_refused():
    llm = _MemoryLLM("SELECT m.name FROM memory__circuit_lengths AS m")
    planner = _query_planner(uncovered=["world cup winner"], llm=llm)
    with pytest.raises(NoApFoundError):
        await planner.plan("who won the 1998 world cup", [F1_DATASET], allow_model_knowledge=True)


@pytest.mark.parametrize("sql, refused", [
    (LENGTHS_SQL, None),
    ("SELECT c.name FROM relf1__circuits AS c LEFT JOIN memory__l AS m ON c.name = m.name", None),
    ("SELECT c.name FROM relf1__circuits AS c", None),
    ("SELECT m.name FROM memory__l AS m JOIN relf1__circuits AS c ON c.name = m.name", "first"),
    ("SELECT c.name FROM relf1__circuits AS c RIGHT JOIN memory__l AS m ON c.name = m.name", "keeps rows"),
    ("SELECT c.name FROM relf1__circuits AS c JOIN memory__l AS m ON m.length > 3", "not joined"),
    ("SELECT c.name FROM relf1__circuits AS c JOIN memory__a AS a ON c.name = a.name "
     "JOIN memory__b AS b ON a.name = b.name", "not joined"),
])
def test_memory_tables_are_only_joined_to_dataset_rows(sql, refused):
    reason = source_refusal(sql)
    assert (reason is None) if refused is None else (refused in reason)


@pytest.mark.parametrize("sql, expected", [
    # Every refusal of the 2026-12-20 benchmark: the source table first, inner-joined.
    (("SELECT m.name FROM memory__l AS m JOIN relf1__circuits AS c ON c.name = m.name "
      "JOIN relf1__races AS r ON r.circuit_id = c.circuit_id"),
     ("SELECT m.name FROM relf1__circuits AS c JOIN memory__l AS m ON c.name = m.name "
      "JOIN relf1__races AS r ON r.circuit_id = c.circuit_id")),
    # Already dataset first, an outer join, or an ON clause naming a third table: unchanged.
    (LENGTHS_SQL, LENGTHS_SQL),
    ("SELECT m.name FROM memory__l AS m LEFT JOIN relf1__circuits AS c ON c.name = m.name", None),
    (("SELECT m.name FROM memory__l AS m JOIN relf1__circuits AS c ON c.name = m.name AND x.a = 1 "
      "JOIN other__x AS x ON x.a = c.a"), None),
])
def test_a_query_starting_from_a_source_table_is_turned_dataset_first(sql, expected):
    turned = dataset_first(sql)
    assert turned == (expected or sql)
    if expected and expected != sql:
        assert source_refusal(turned) is None


@pytest.mark.parametrize("sql, expected", [
    (LENGTHS_SQL, "SELECT DISTINCT c.name AS name FROM relf1__circuits AS c WHERE c.country = 'Italy'"),
    # Grouping and its conditions are left out: more values, never fewer.
    ("SELECT c.name, count(*) AS n, m.length_km FROM relf1__circuits AS c "
     "JOIN relf1__races AS r ON r.circuit_id = c.circuit_id "
     "JOIN memory__l AS m ON m.name = c.name GROUP BY c.name, m.length_km HAVING count(*) > 3",
     # The groups the query keeps: only the circuits with more than 3 races.
     "SELECT DISTINCT q.__key AS name FROM (SELECT c.name, COUNT(*) AS n, c.name AS __key "
     "FROM relf1__circuits AS c JOIN relf1__races AS r ON r.circuit_id = c.circuit_id "
     "GROUP BY c.name HAVING COUNT(*) > 3) AS q"),
    # The one circuit with the most races, not all 77 (the web asks one search per value).
    ("SELECT c.name, COUNT(*) AS races, w.length_km FROM relf1__circuits AS c "
     "JOIN relf1__races AS r ON r.circuit_id = c.circuit_id JOIN web__l AS w ON w.name = c.name "
     "GROUP BY c.name, w.length_km ORDER BY races DESC LIMIT 1",
     "SELECT DISTINCT q.__key AS name FROM (SELECT c.name, COUNT(*) AS races, c.name AS __key "
     "FROM relf1__circuits AS c JOIN relf1__races AS r ON r.circuit_id = c.circuit_id "
     "GROUP BY c.name ORDER BY races DESC NULLS FIRST LIMIT 1) AS q"),
    # Ordered by the memory table's own column: every value is needed.
    ("SELECT c.name, m.length_km FROM relf1__circuits AS c JOIN memory__l AS m ON m.name = c.name "
     "ORDER BY m.length_km DESC LIMIT 3",
     "SELECT DISTINCT c.name AS name FROM relf1__circuits AS c"),
    # A join to another dataset needs matching: left out, with its conditions.
    ("SELECT c.name, m.length_km FROM relf1__circuits AS c "
     "JOIN movies__countries AS k ON c.country = k.name "
     "JOIN memory__l AS m ON c.name = m.name WHERE k.name = 'Italy' AND c.country <> ''",
     "SELECT DISTINCT c.name AS name FROM relf1__circuits AS c WHERE c.country <> ''"),
    # The side's table is joined to the first one, of another dataset: its values alone.
    ("SELECT k.name, m.length_km FROM movies__countries AS k "
     "JOIN relf1__circuits AS c ON c.country = k.name JOIN memory__l AS m ON c.name = m.name",
     "SELECT DISTINCT c.name AS name FROM relf1__circuits AS c"),
    # As the query strategy writes it: both sides cast to text.
    ("SELECT c.name, m.length_km FROM relf1__races AS r "
     "JOIN relf1__circuits AS c ON r.circuit_id = c.circuit_id "
     "JOIN memory__l AS m ON CAST(c.name AS TEXT) = CAST(m.name AS TEXT) WHERE r.year = 2021",
     "SELECT DISTINCT CAST(c.name AS TEXT) AS name FROM relf1__races AS r "
     "JOIN relf1__circuits AS c ON r.circuit_id = c.circuit_id WHERE r.year = 2021"),
    # A LEFT JOIN stays one: circuits without races are asked about too.
    ("SELECT c.name, m.length_km FROM relf1__circuits AS c "
     "LEFT JOIN relf1__races AS r ON r.circuit_id = c.circuit_id JOIN memory__l AS m ON m.name = c.name",
     "SELECT DISTINCT c.name AS name FROM relf1__circuits AS c "
     "LEFT JOIN relf1__races AS r ON r.circuit_id = c.circuit_id"),
    # A condition on a table left out of the values query is left out too.
    ("SELECT c.name, m.length_km FROM relf1__races AS r JOIN movies__countries AS k ON k.name = r.country "
     "JOIN relf1__circuits AS c ON c.country = k.name JOIN memory__l AS m ON m.name = r.name "
     "WHERE c.country = 'Italy'",
     "SELECT DISTINCT r.name AS name FROM relf1__races AS r"),
])
def test_the_values_query_lists_the_dataset_side_of_the_memory_join(sql, expected):
    table = next(t for t in ("memory__l", "web__l", "memory__circuit_lengths") if t in sql)
    query, column = values_query(sql, table)
    assert (query, column) == (expected, "name")


@pytest.mark.parametrize("join", [
    "m.x > 3",
    # Unqualified: which table it reads is unknown.
    "m.name = name",
    # Values asked for under one column could not match an expression of two.
    "concat(m.first, m.last) = concat(c.first, c.last)",
])
def test_a_memory_table_without_a_plain_join_has_no_values_query(join):
    """Then the table gets no branch, and the query is not used."""
    with pytest.raises(ValueError):
        values_query(f"SELECT c.name FROM relf1__circuits AS c JOIN memory__l AS m ON {join}", "memory__l")


# --- web search -----------------------------------------------------------------------

WEB_SQL = ("SELECT c.name, w.population FROM relf1__circuits AS c "
           "JOIN web__circuit_populations AS w ON c.name = w.name WHERE c.country = 'Italy'")


class _WebLLM(_StubLLM):
    """Declares a web table when asked which facts the schema lacks."""

    def __init__(self, sql=WEB_SQL):
        super().__init__(sql)
        self.declared = 0

    def completion(self, messages, response_format, **kwargs):
        if response_format is MemoryTables:
            self.declared += 1
            return MemoryTables(tables=[MemoryTable(
                name="web__circuit_populations", description="Circuit populations",
                columns=[MemoryColumn(name="name", description="circuit name"),
                         MemoryColumn(name="population", description="population")])])
        return super().completion(messages, response_format, **kwargs)


@pytest.mark.asyncio
async def test_a_fact_no_dataset_holds_comes_from_web_search_when_allowed():
    llm = _WebLLM()
    planner = _query_planner(uncovered=["populations"], llm=llm)
    result = await planner.plan("races and population of each Italian circuit", [F1_DATASET],
                                allow_web_search=True)

    assert result.verbose_plan.strategy == "query"
    assert str(result.ap.root.id) == MATCH_AND_QUERY_AP
    match_op = next(op for op in iter_operators(result.ap) if op.properties["name"] == "Join sources")
    inputs = result.state[str(match_op.id)]["inputs"]
    assert "web__circuit_populations" in inputs["sql_query"]
    web = inputs["schema_info"]["web__circuit_populations"]
    assert web["source"] == WEB and web["columns"] == ["name", "population"]
    assert web["description"] == "Circuit populations"
    assert [d.id for d in result.verbose_plan.datasets] == [F1_DATASET]
    assert "the web" in result.verbose_plan.reasoning
    assert '"web__circuit_populations"' in llm.prompts[0]

    ops = {op.properties["name"]: op for op in iter_operators(result.ap)}
    assert set(ops) == {"Join sources", "Explain SQL", "Execute SQL", "Ask the web"}
    run, ask = str(ops["Execute SQL"].id), str(ops["Ask the web"].id)
    assert result.state[run]["inputs"] == {
        "sql_query": "SELECT DISTINCT c.name AS name FROM relf1__circuits AS c WHERE c.country = 'Italy'",
        "max_rows": 10}
    assert result.state[ask]["inputs"] == {"table": {
        "name": "web__circuit_populations", "columns": ["name", "population"],
        "description": "Circuit populations",
        "predicates": []}}
    assert inputs["tables"] == {}
    edges = result.ap.edges
    mapped = {(str(e.from_), str(e.to)): e.properties.mapping for e in edges
              if e.properties and e.properties.mapping}
    [(values, _)] = [(to, m) for (frm, to), m in mapped.items() if frm == run]
    assert mapped[(values, ask)] == {"to['inputs']['values']": "from['values']"}
    [built] = [to for (frm, to) in mapped if frm == ask]
    assert mapped[(built, str(match_op.id))] == {
        "to['inputs']['tables']['web__circuit_populations']": "from['table']"}
    follows = {(str(e.from_), str(e.to)) for e in edges if EdgeLabel.follows in e.labels}
    assert {(ask, run), (str(match_op.id), ask)} <= follows


class _MixedLLM(_StubLLM):
    """Declares one memory and one web table."""

    def __init__(self):
        super().__init__("SELECT c.name, m.length_km, w.population FROM relf1__circuits AS c "
                         "JOIN memory__circuit_lengths AS m ON c.name = m.name "
                         "JOIN web__circuit_populations AS w ON c.name = w.name "
                         "WHERE c.country = 'Italy'")
        self.declared = 0

    def completion(self, messages, response_format, **kwargs):
        if response_format is MemoryTables:
            self.declared += 1
            return MemoryTables(tables=[
                MemoryTable(
                    name="memory__circuit_lengths", description="Formula 1 circuit track lengths",
                    columns=[MemoryColumn(name="name", description="circuit name"),
                             MemoryColumn(name="length_km", description="track length in km")]),
                MemoryTable(
                    name="web__circuit_populations", description="Circuit populations",
                    columns=[MemoryColumn(name="name", description="circuit name"),
                             MemoryColumn(name="population", description="population")]),
            ])
        return super().completion(messages, response_format, **kwargs)


@pytest.mark.asyncio
async def test_both_flags_give_one_memory_and_one_web_branch():
    llm = _MixedLLM()
    planner = _query_planner(uncovered=["track lengths", "populations"], llm=llm)
    result = await planner.plan("races, track length and population of each Italian circuit", [F1_DATASET],
                                allow_model_knowledge=True, allow_web_search=True)

    assert result.verbose_plan.strategy == "query"
    ops = {op.properties["name"]: op for op in iter_operators(result.ap)}
    assert set(ops) >= {"Join sources", "Explain SQL", "Execute SQL",
                        "Ask model knowledge", "Ask the web"}
    match_op = next(op for op in iter_operators(result.ap) if op.properties["name"] == "Join sources")

    # Find the branch Execute SQL nodes (they have max_rows in their state)
    branch_runs = [op_id for op_id, vals in result.state.items()
                   if "max_rows" in vals.get("inputs", {})]
    assert len(branch_runs) == 2
    for run_id in branch_runs:
        inputs = result.state[run_id]["inputs"]
        if inputs["max_rows"] == 10:
            # web branch
            ask_id = [str(e.to) for e in result.ap.edges
                      if str(e.from_) == run_id and EdgeLabel.output in e.labels][0]
            ask_op = next(n for n in result.ap.nodes if str(n.id) == ask_id)
            # follow the output edge to the Ask the web node
            ask_real_id = [str(e.to) for e in result.ap.edges
                           if str(e.from_) == ask_id and EdgeLabel.input in e.labels][0]
            ask_real = next(n for n in result.ap.nodes if str(n.id) == ask_real_id)
            assert ask_real.properties["name"] == "Ask the web"
        else:
            assert inputs["max_rows"] == 200
            ask_id = [str(e.to) for e in result.ap.edges
                      if str(e.from_) == run_id and EdgeLabel.output in e.labels][0]
            ask_real_id = [str(e.to) for e in result.ap.edges
                           if str(e.from_) == ask_id and EdgeLabel.input in e.labels][0]
            ask_real = next(n for n in result.ap.nodes if str(n.id) == ask_real_id)
            assert ask_real.properties["name"] == "Ask model knowledge"


@pytest.mark.asyncio
async def test_without_the_web_flag_no_web_table_is_declared():
    llm = _WebLLM()
    planner = _query_planner(uncovered=["populations"], llm=llm)
    with pytest.raises(NoApFoundError):
        await planner.plan("races and population of each Italian circuit", [F1_DATASET])
    assert llm.declared == 0


@pytest.mark.asyncio
async def test_without_the_web_source_ap_no_web_table_is_used():
    """No branch builds web tables: the query is not used."""
    planner = _query_planner(uncovered=["populations"], llm=_WebLLM())
    planner.ap_catalog.catalog[:] = [ap for ap in planner.ap_catalog.catalog
                                     if not (builds_source_table(ap) and
                                             any(n.properties.get("name") == "Ask the web"
                                                 for n in ap.nodes))]
    with pytest.raises(NoApFoundError):
        await planner.plan("races and population of each Italian circuit", [F1_DATASET],
                           allow_web_search=True)


@pytest.mark.asyncio
async def test_rows_from_the_web_win_over_a_catalogue_plan_that_searches_the_web():
    """A catalogue plan with a Web Search step hands snippets to a later step; a query that
    reads a web table puts each row in the answer with its page, so it is preferred."""
    planner = _query_planner(_step(NL_TO_SQL_AP), llm=_WebLLM())

    async def searches_web(steps):
        return True
    planner._searches_web = searches_web
    result = await planner.plan("races and population of each Italian circuit", [F1_DATASET],
                                allow_web_search=True)
    assert result.verbose_plan.strategy == "query"
    assert "Ask the web" in {op.properties["name"] for op in iter_operators(result.ap)}


@pytest.mark.asyncio
async def test_with_the_web_allowed_a_query_reading_a_web_table_beats_a_catalogue_plan():
    """The catalogue plan answers from F1 alone and misses the populations without saying
    so (seen live: the founding years of constructors); the query reads them off the web."""
    planner = _query_planner(_step(NL_TO_SQL_AP), llm=_WebLLM())
    result = await planner.plan("races and population of each Italian circuit", [F1_DATASET],
                                allow_web_search=True)
    assert result.verbose_plan.strategy == "query"


@pytest.mark.asyncio
async def test_with_sources_allowed_a_catalogue_plan_is_kept_when_the_query_reads_none():
    llm = _MemoryLLM("SELECT c.name FROM relf1__circuits AS c")
    planner = _query_planner(_step(NL_TO_SQL_AP), llm=llm)
    result = await planner.plan("names of the Italian circuits", [F1_DATASET],
                                allow_model_knowledge=True, allow_web_search=True)
    assert result.verbose_plan.strategy == "catalogue"


@pytest.mark.asyncio
async def test_a_plan_that_only_searches_the_web_is_no_answer_from_the_datasets():
    """Seen live: "Who won the 1998 World Cup?" on F1 was answered by Web Search alone."""
    web_only = _query_planner(_step(NL_TO_SQL_AP), llm=_StubLLM("SELECT w.name FROM web__winners AS w"))

    async def searches_web(steps):
        return True
    web_only._searches_web = searches_web
    with pytest.raises(NoApFoundError, match="None of the selected datasets holds this"):
        await web_only.plan("who won the 1998 world cup", [F1_DATASET], allow_web_search=True)

    # With magic allowed, the matchmaker's second pass gives the same web search: refused too.
    with pytest.raises(NoApFoundError, match="None of the selected datasets holds this"):
        await web_only.plan("who won the 1998 world cup", [F1_DATASET], allow_web_search=True,
                            allow_magic_operator=True)
    assert web_only.matchmaker.calls[-2:] == [False, True]

    # The same plan reading F1 first is kept.
    on_f1 = TaskResolution(role="search", analytical_pattern_id=NL_TO_SQL_AP, dataset_id=F1_DATASET)
    reads_f1 = _query_planner(on_f1, llm=_StubLLM("SELECT w.name FROM web__winners AS w"))
    reads_f1._searches_web = searches_web
    result = await reads_f1.plan("circuits, then the web", [F1_DATASET], allow_web_search=True)
    assert result.verbose_plan.strategy == "catalogue"


def test_the_values_query_carries_the_querys_own_columns_of_that_table_as_context():
    """Values that are ids come with what the query shows of them: a source step searches
    for the title, not for "Q152456"."""
    sql = ("SELECT m.title AS title FROM wikidata_movies__movies AS m JOIN web__awards AS a "
           "ON a.movie = m.movie_id WHERE a.won = TRUE")
    assert values_query(sql, "web__awards") == (
        "SELECT DISTINCT m.movie_id AS movie, m.title AS title FROM wikidata_movies__movies AS m", "movie")
