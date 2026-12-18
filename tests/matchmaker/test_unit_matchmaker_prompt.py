"""The optional prompt sections must not leak into a request that didn't ask for them.

A dataset-free request that still saw the datasets rules would be told to "reject any AP
whose compatible_dataset_ids is empty" while every AP it is shown has exactly that --
a contradiction that pushes the model toward returning no steps at all.
"""
import asyncio
import inspect
import json
from pathlib import Path

import pytest
from moma_management.domain.analytical_pattern import AnalyticalPattern
from moma_management.domain.generated.edges.edge_schema import EdgeLabel

from ap_management.services.ap_catalog.catalog import APSummary
from ap_management.services.dataset_catalog import DatasetSummary, LocalDatasetCatalog
from ap_management.services.matchmaker.matchmaker import (
    DECOMPOSE_PROMPT,
    MAGIC_STEP_SENTINEL,
    WEB_SEARCH_LABEL,
    AnnotatedAPSummary,
    Matchmaker,
    _system_prompt,
    _user_prompt,
)

ASSETS = Path(__file__).parent.parent.parent / "assets"


@pytest.mark.parametrize("has_datasets,allow_magic", [(False, False), (True, False),
                                                      (False, True), (True, True)])
def test_sections_appear_only_when_they_apply(has_datasets: bool, allow_magic: bool):
    prompt = _system_prompt(has_datasets, allow_magic)

    assert ("compatible_dataset_ids" in prompt) is has_datasets
    assert ("## Datasets" in prompt) is has_datasets
    assert (MAGIC_STEP_SENTINEL in prompt) is allow_magic


def test_plain_prompt_is_the_base_prompt():
    assert _system_prompt(False, False) == DECOMPOSE_PROMPT


@pytest.mark.parametrize("allow", [False, True])
def test_the_web_search_rules_appear_only_when_allowed(allow: bool):
    prompt = _system_prompt(True, False, allow)
    assert ("## Web search" in prompt) is allow
    assert ("Data in the system comes first" in prompt) is allow


@pytest.mark.asyncio
@pytest.mark.parametrize("allow", [False, True])
async def test_web_search_aps_are_shown_only_when_allowed(allow: bool):
    """Web search sends text out of the system, so the model must not even see the AP --
    a step may only use an id search_aps returned."""
    catalog = _StubCatalog("06_ap_two_op_chain.json", "09_ap_text_to_sql_db.json")
    web = catalog._aps[0]
    next(n for n in web.nodes if "Operator" in n.labels).labels.append(WEB_SEARCH_LABEL)

    summaries = await _run_search(catalog, datasets=[], allow_web_search=allow)

    shown = [s.id for s in summaries]
    assert (str(web.root.id) in shown) is allow
    assert str(catalog._aps[1].root.id) in shown


@pytest.mark.asyncio
async def test_search_aps_omits_the_field_without_datasets():
    """Without datasets there is nothing to be compatible with, so the field is absent
    rather than an empty list the model would read as 'incompatible with everything'."""
    catalog = _StubCatalog()

    plain = await _run_search(catalog, datasets=[])
    assert plain
    assert all(type(s) is APSummary for s in plain)
    assert all("compatible_dataset_ids" not in s.model_dump() for s in plain)

    datasets = [DatasetSummary.from_dataset(d)
                for d in LocalDatasetCatalog(ASSETS / "datasets").catalog]
    annotated = await _run_search(catalog, datasets=datasets)
    assert all(isinstance(s, AnnotatedAPSummary) for s in annotated)
    # The catalogued AP is a SQL one: it matches the relational dataset, not the PDF one.
    assert len(annotated[0].compatible_dataset_ids) == 1


@pytest.mark.asyncio
async def test_search_aps_leaves_data_inputs_out_of_entry_inputs():
    """A `db` input is bound to the dataset, not to a previous step."""
    catalog = _StubCatalog("09_ap_text_to_sql_db.json")

    [summary] = await _run_search(catalog, datasets=[])

    assert [i.name for i in summary.entry_inputs] == ["question"]


@pytest.mark.asyncio
async def test_an_ap_that_is_not_one_chain_is_left_out_not_fatal():
    """A fan-out saved in moma once made every search, and so every plan, fail."""
    catalog = _StubCatalog("06_ap_two_op_chain.json", "09_ap_text_to_sql_db.json")
    two_ends = catalog._aps[0]
    two_ends.edges = [e for e in two_ends.edges if EdgeLabel.follows not in e.labels]

    summaries = await _run_search(catalog, datasets=[])

    assert [s.id for s in summaries] == [str(catalog._aps[1].root.id)]


@pytest.mark.asyncio
async def test_an_ap_only_the_query_strategy_can_fill_is_not_shown():
    """Join sources → Execute SQL needs `pairs` only the query strategy's rewrite makes."""
    catalog = _StubCatalog("11_ap_match_and_query.json", "10_ap_execute_sql.json")

    summaries = await _run_search(catalog, datasets=[])

    assert [s.id for s in summaries] == [str(catalog._aps[1].root.id)]


class _StubCatalog:
    def __init__(self, *files: str):
        self._aps = [AnalyticalPattern.model_validate_json((ASSETS / f).read_text())
                     for f in files or ["01_ap_nl_to_sql.json"]]

    async def search(self, task: str):
        return self._aps

    async def get(self, id: str):
        return self._aps[0]


async def _run_search(catalog, datasets, **flags):
    """Drive the tool closure the way the agent would, without an LLM."""
    captured = {}

    class _StubLLM:
        def create_agent(self, name, instructions, tools=None, **kw):
            captured["tool"] = tools[0]
            raise _Stop

    class _Stop(Exception):
        pass

    try:
        await Matchmaker(_StubLLM(), catalog).resolve("t", datasets, **flags)
    except Exception:
        pass
    return await captured["tool"]("t")


def test_user_prompt_hides_connection_strings():
    """The matchmaker's reasoning goes back to the caller, so it must never see credentials."""
    dataset = DatasetSummary(id="d1", name="db", kinds=["RelationalDatabase"],
                             access_urls=["postgresql://user:secret@host/db"])

    prompt = _user_prompt("list users", [dataset])

    assert "secret" not in prompt
    assert "RelationalDatabase" in prompt


@pytest.mark.asyncio
async def test_an_invented_ap_id_is_sent_back_for_correction():
    """Small models sometimes return an id search_aps never showed them; the matchmaker
    asks once for a correction instead of letting the planner fail on it."""
    catalog = _StubCatalog()
    real_id = str(catalog._aps[0].root.id)
    prompts = []

    def answer(ap_id):
        return type("R", (), {"text": json.dumps({
            "reasoning": "r", "steps": [{"role": "x", "analytical_pattern_id": ap_id}]})})()

    class _Agent:
        def __init__(self, tool):
            self.tool = tool

        def create_session(self):
            return None

        async def run(self, prompt, session=None, **kw):
            prompts.append(prompt)
            if len(prompts) == 1:
                await self.tool("t")
                return answer("text-to-sql-conversion")
            return answer(real_id)

    class _LLM:
        def create_agent(self, name, instructions, tools=None, **kw):
            return _Agent(tools[0])

    result = await Matchmaker(_LLM(), catalog).resolve("t")

    assert result.steps[0].analytical_pattern_id == real_id
    assert len(prompts) == 2
    assert "text-to-sql-conversion" in prompts[1] and real_id in prompts[1]


@pytest.mark.asyncio
@pytest.mark.parametrize("first_steps", [
    [],
    [{"role": "Generate and explain the questions", "analytical_pattern_id": MAGIC_STEP_SENTINEL}],
])
async def test_an_answer_without_a_search_is_sent_back_once(first_steps):
    """Qwen sometimes answers without calling search_aps at all, with no steps or with a
    single whole-task magic step; that is a skipped search, not an empty catalogue, so
    the matchmaker asks it to search."""
    catalog = _StubCatalog()
    real_id = str(catalog._aps[0].root.id)
    prompts = []

    def answer(steps):
        return type("R", (), {"text": json.dumps({"reasoning": "r", "steps": steps})})()

    class _Agent:
        def __init__(self, tool):
            self.tool = tool

        def create_session(self):
            return None

        async def run(self, prompt, session=None, **kw):
            prompts.append(prompt)
            if len(prompts) == 1:
                return answer(first_steps)
            await self.tool("t")
            return answer([{"role": "x", "analytical_pattern_id": real_id}])

    class _LLM:
        def create_agent(self, name, instructions, tools=None, **kw):
            return _Agent(tools[0])

    result = await Matchmaker(_LLM(), catalog).resolve("t", allow_magic_operator=True)

    assert [s.analytical_pattern_id for s in result.steps] == [real_id]
    assert len(prompts) == 2 and "search_aps" in prompts[1]


def test_search_aps_argument_matches_the_prompt():
    """The prompt documents search_aps(query: str); the tool must accept that name, or
    every search the model makes as told fails validation."""
    captured = {}

    class _LLM:
        def create_agent(self, name, instructions, tools=None, **kw):
            captured["tool"] = tools[0]
            raise RuntimeError("stop")

    with pytest.raises(RuntimeError):
        asyncio.run(Matchmaker(_LLM(), _StubCatalog()).resolve("t"))

    assert "search_aps(query: str)" in DECOMPOSE_PROMPT
    assert list(inspect.signature(captured["tool"]).parameters) == ["query"]
