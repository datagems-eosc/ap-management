import json
import re
from logging import getLogger
from typing import Optional, List

from pydantic import BaseModel, Field

from ap_management.internal.dataset_compat import compatible_dataset_ids
from ap_management.internal.graph_utils import iter_operators
from ap_management.internal.llm import LLM
from ap_management.services.query_strategy import builds_source_table, matches_values
from ap_management.services.dataset_catalog.catalog import DatasetSummary

from ..ap_catalog.catalog import APCatalog, APSummary

logger = getLogger(__name__)

# The id the matchmaker returns for a step no catalogued AP covers. The planner turns it
# into a magic operator; it is only ever offered to the LLM when magic is allowed.
MAGIC_STEP_SENTINEL = "magic"

# The label of the Web Search operator's node. An AP with such a step sends text out of
# the system, so search_aps only shows it when the caller allowed web search.
WEB_SEARCH_LABEL = "Web_Search_Operator"


class AnnotatedAPSummary(APSummary):
    """An APSummary carrying which of the caller's datasets it can actually run against."""

    compatible_dataset_ids: List[str] = []


class TaskResolution(BaseModel):
    role: str = Field(
        description="What this AP contributes in the pipeline, e.g. 'Translate NL query to SQL'."
    )
    analytical_pattern_id: str = Field(
        description="The 'id' field from the APSummary returned by search_aps."
    )
    dataset_id: Optional[str] = Field(
        default=None,
        description="The dataset this step reads, from the AP's compatible_dataset_ids. "
                    "Empty for a step that reads no dataset.",
    )


class ProblemResolution(BaseModel):
    reasoning: str = Field(
        description=(
            "The Matchmaker's reasoning for the chosen sequence of APs. "
            "This is for human consumption and is not used by the Composer."
        )
    )
    steps: List[TaskResolution] = Field(
        description=(
            "Ordered list of APs to compose sequentially. "
            "steps[0] runs first; steps[-1] runs last. "
            "The Composer wires steps[n].terminal_outputs → steps[n+1].entry_inputs."
        )
    )
    uncovered: List[str] = Field(
        default_factory=list,
        description=(
            "The transformations the task asks for that no step covers, one short "
            "sentence each. Empty when the steps solve the whole task."
        ),
    )


class Matchmaker:
    """
    Takes an NL problem and returns an ordered sequence of Analytical Patterns
    that, when composed by the Composer, solve the task.
    """

    def __init__(self, llm: LLM, catalog: APCatalog):
        self.llm = llm
        self.catalog = catalog

    async def resolve(
        self,
        task: str,
        datasets: List[DatasetSummary] | None = None,
        *,
        allow_magic_operator: bool = False,
        allow_web_search: bool = False,
    ) -> ProblemResolution:
        datasets = datasets or []
        # Every id search_aps has shown the model: the only ids a step may use.
        known_ids: set[str] = {MAGIC_STEP_SENTINEL} if allow_magic_operator else set()
        searches = 0

        # The parameter must be named `query`: the prompt documents search_aps(query), and a
        # call with any other argument name fails validation before the search runs.
        async def search_aps(query: str) -> List[APSummary]:
            """
            Search the AP catalog for Analytical Patterns relevant to the
            given task. Returns a list of relevant APSummary objects, which contain the AP id, name, description,
            and which of the available datasets each AP can run against.
            """
            nonlocal searches
            searches += 1
            results: List[APSummary] = []
            for ap in await self.catalog.search(query):
                if not allow_web_search and uses_web_search(ap):
                    continue
                # Its query (or its values) come from the query strategy; guessed ones
                # would fail, or answer from the model's memory alone.
                if matches_values(ap) or builds_source_table(ap):
                    continue
                try:
                    summary = APSummary.from_ap(ap)
                except ValueError as e:
                    # One AP that is not a single chain (a fan-out anyone posted to moma)
                    # must not fail the search, and with it every plan.
                    logger.warning("Skipping AP %s: %s", ap.root.id, e)
                    continue
                known_ids.add(str(ap.root.id))
                # With no datasets to check against, an empty compatible_dataset_ids on
                # every result would read as "incompatible with everything" -- omit it.
                results.append(summary if not datasets else AnnotatedAPSummary(
                    **summary.model_dump(),
                    compatible_dataset_ids=compatible_dataset_ids(ap, datasets),
                ))
            return results

        agent = self.llm.create_agent(
            name="Matchmaker",
            instructions=_system_prompt(bool(datasets), allow_magic_operator, allow_web_search),
            tools=[search_aps],
        )
        session = agent.create_session()
        prompt = _user_prompt(task, datasets)

        async def parse(response) -> ProblemResolution:
            # NOTE: The backend LLMs used doesn't support the responses API.
            # One consequence of this is that using both tools and structured output at the same time will not work.
            # @see https://github.com/BerriAI/litellm/issues/18381
            # Instead, we try to enforce the structured output by parsing the LLM response as JSON.
            # If that fails, we make a second call to the LLM without tools but with the structured output enforced.
            text = response.text
            try:
                match = re.search(
                    r"```(?:json)?\s*(\{.*?})\s*```", text, re.DOTALL)
                if match:
                    text = match.group(1)
                return ProblemResolution.model_validate_json(text)
            except Exception:
                logger.debug(
                    f"Could not parse LLM response as JSON: {text}. Retrying with a second call to the LLM.")
                fallback = await agent.run(prompt, session=session, tools=[], options={"response_format": ProblemResolution})
                return ProblemResolution.model_validate_json(fallback.text)

        result = await parse(await agent.run(prompt, session=session))

        # Qwen now and then answers without calling search_aps once (about 1 plan in 12 on
        # GRICAD): no steps, or one magic step for the whole task, while its reasoning
        # names the right APs. An answer given without looking cannot claim the catalogue
        # lacks an AP: send it back once.
        if searches == 0:
            logger.warning("Matchmaker answered without searching, asking it to search")
            retry = await agent.run(
                "You answered without calling search_aps, so you cannot know which APs the "
                "catalogue has. Call search_aps for each transformation the task asks for, "
                "then give your final answer as raw JSON.",
                session=session,
            )
            result = await parse(retry)

        # The prompt forbids inventing ids, but small models still do now and then
        # (e.g. "text-to-sql-conversion"). One correction round in the same session is
        # cheaper than the user retrying the whole plan.
        unknown = [s.analytical_pattern_id for s in result.steps
                   if s.analytical_pattern_id not in known_ids]
        if unknown:
            logger.warning("Matchmaker returned unknown AP ids %s, asking it to correct them", unknown)
            correction = (
                f"These ids are not in the catalogue: {unknown}. Use only ids from this list: "
                f"{sorted(known_ids)}. Return the corrected answer."
            )
            fixed = await agent.run(correction, session=session, tools=[],
                                    options={"response_format": ProblemResolution})
            result = ProblemResolution.model_validate_json(fixed.text)

        return result


def _user_prompt(task: str, datasets: List[DatasetSummary]) -> str:
    """Datasets go in the user message, not the instructions, so the system prompt stays
    static and cacheable. Their access_urls stay out: choosing APs never needs them, and
    the reasoning is returned to the caller."""
    if not datasets:
        return task
    return (
        f"{task}\n\nAvailable datasets:\n"
        f"{json.dumps([d.model_dump(exclude={'access_urls'}) for d in datasets], indent=2)}"
    )


def uses_web_search(ap) -> bool:
    """Whether any step of the AP (a catalogued one, or a saved composition) searches the web."""
    return any(WEB_SEARCH_LABEL in op.labels for op in iter_operators(ap))


def _system_prompt(has_datasets: bool, allow_magic_operator: bool,
                   allow_web_search: bool = False) -> str:
    """The base decomposition prompt, plus the dataset, magic-operator and web-search
    sections only when the request actually uses them -- so a plain request gets
    byte-identical instructions to what it got before any of them existed."""
    prompt = DECOMPOSE_PROMPT
    if has_datasets:
        prompt += DATASETS_PROMPT_SECTION
    if allow_magic_operator:
        prompt += MAGIC_OPERATOR_PROMPT_SECTION
    if allow_web_search:
        prompt += WEB_SEARCH_PROMPT_SECTION
    return prompt


DECOMPOSE_PROMPT = """
You are the Matchmaker, an AI agent that maps a natural-language analytical task to an
ordered sequence of Analytical Patterns (APs) drawn from a catalogue.

## What is an Analytical Pattern?

An Analytical Pattern is a named, reusable operator pipeline. It has:
- A human-readable name and description.
- One **entry operator** (no predecessor): its `entry_inputs` are the data the AP
  expects to receive from outside.
- One **terminal operator** (no successor): its `terminal_outputs` are the data the
  AP produces when done.
- Zero or more intermediate operators chained internally.

You never see the internal operators. The `search_aps` tool exposes only
`entry_inputs` and `terminal_outputs`.

## The `search_aps` tool

`search_aps(query: str) -> List[APSummary]`

Each APSummary has:
  - `id`               — unique identifier; use this exactly in your answer
  - `name`             — short human label
  - `description`      — what the AP does end-to-end
  - `entry_inputs`     — [{name, type, required}] for the entry operator
  - `terminal_outputs` — [{name, type, required}] for the terminal operator

Call `search_aps` as many times as needed with different queries.
Never invent AP ids — only use ids returned by the tool.

## Your goal

Return the **shortest ordered list of APs** that, when the Composer chains them
left-to-right, solves the user's task.

Composition means: the terminal_outputs of AP[n] are wired to the entry_inputs of
AP[n+1]. The Composer handles exact field mapping but requires type compatibility.
Your job is to pick APs where this wiring is plausible.

## I/O compatibility rules

- string → string  ✓
- number → number  ✓
- boolean → boolean  ✓
- object field → field of the same primitive type  ✓  (Composer extracts the field)
- string → number  ✗
- object → string  ✗
- array → string   ✗
- type mismatch     ✗

A required entry_input of AP[n+1] must be satisfiable by at least one
terminal_output of AP[n]. Optional inputs (required=false) may be left unsatisfied.

## When to return empty steps

Return `"steps": []` when no AP directly addresses what the task asks for.
An AP is only a match when its description explicitly covers the task's domain and
intent — not when you can construct a plausible-but-indirect reasoning chain to it.

Examples of reasoning that must be rejected:
- Task: "pinpoint a satellite location" → rejecting "Text to SQL AP" even if satellite
  data could theoretically live in a database. The task never mentions SQL or databases.
- Task: "forecast the weather" → rejecting any SQL or provenance AP even if weather
  data is stored somewhere. The task domain is forecasting, not querying.

If you cannot find an AP whose description directly and obviously matches the stated
task without inventing unstated requirements, output empty steps.

## Partial coverage

Every transformation the task explicitly asks for must be covered by a step. When the
catalogue covers some of them but not all, keep the steps you found and list each
missing transformation in `uncovered`, one short sentence each. Never silently drop
part of the task.

`uncovered` is only for transformations the task states in so many words. Do not report
follow-ups you infer the user would also want — executing a generated query, fetching,
formatting or displaying a result — when the task never asks for them. An AP that
directly addresses the stated task covers it, even if its output is not the final
answer the user may ultimately be after.

Examples:
- Task: "Convert 'find my stuff' into SQL and then convert the SQL to JSON" → a
  "Text to SQL AP" covers the first half; no AP converts SQL to JSON, and the task asks
  for it explicitly. Return the Text to SQL step, with
  `"uncovered": ["Convert the SQL query to JSON"]`.
- Task: "Find the customers who ordered last month" → a "Text to SQL AP" covers it.
  Running the query is never asked for: `"uncovered": []`.

## Reasoning steps

1. Restate the task. Identify the domain and the explicit inputs/outputs the user needs.
2. Call search_aps with the most relevant query.
3. For each candidate AP ask: "Does this AP's description directly address what the
   task asks for, without requiring me to invent context the user never stated?"
   If the answer is no, discard the AP.
4. If a single AP covers the task end-to-end, use it alone.
5. Otherwise, identify the chain of transformations needed. Call search_aps for each
   step. Verify I/O compatibility at each junction before including an AP.
6. Return ProblemResolution with steps ordered first-to-last.
   If no suitable AP exists in the catalogue, return an empty steps list.

## Output format

Your final message MUST be raw JSON only — no markdown fences, no prose, nothing else.

{
  "reasoning": "<your reasoning>",
  "steps": [
    {
      "role": "<one sentence: what this AP contributes>",
      "analytical_pattern_id": "<exact id returned by search_aps>"
    }
  ],
  "uncovered": ["<one sentence per transformation no step covers; usually empty>"]
}

steps[0] executes first; steps[-1] executes last.
analytical_pattern_id must be the exact id value returned by search_aps.
"""


DATASETS_PROMPT_SECTION = """
## Datasets

The user message lists the datasets the plan must run against. Each dataset has an
`id`, a `name`, a `description`, `kinds` (the kind of data it holds, e.g.
`RelationalDatabase`, `PdfSet`), `keywords`, `encoding_formats` and,
for tabular data, `tables` with their columns (with a few `sample` values when the
dataset was profiled: read them to know what a column really holds).

A dataset's kind determines which operators can apply to it — SQL operators need a
relational or tabular dataset, PDF operators need a document set, and so on. That check
is already done for you: each APSummary's `compatible_dataset_ids` lists the datasets it
can actually run against.

Rules:
- Reject any AP whose `compatible_dataset_ids` is empty. It cannot run on this data,
  however well its description matches the words of the task.
- Prefer APs compatible with the datasets that best match the task's subject.
- When several datasets are given, different steps of the chain may read from different
  datasets. The chain itself stays linear — one AP after another, no branching.
- Set each step's `dataset_id` to the dataset it reads: the one, among the AP's
  `compatible_dataset_ids`, whose tables hold what the step needs. Leave it empty for a
  step that reads no dataset.
- A step only returns what its data holds. Before relying on a dataset for a value the
  task asks for, find the table and column that hold it. When no column holds it (the
  task asks for a track length and no table has one), no SQL step can return it: list it
  in `uncovered` ("The circuit's track length: no dataset column holds it"), unless
  another step of the plan fetches it.
- An entry input whose description lists the values it accepts ("Available: ...")
  covers only those. When the task asks for another one (integrals, when only
  Derivatives is listed), the AP does not cover it: list it in `uncovered` rather than
  run it on a different value.
"""


MAGIC_OPERATOR_PROMPT_SECTION = f"""
## The magic operator

For this request you may also use a **magic operator**: a generic LLM-backed operator
that can be instructed to perform any single transformation the catalogue does not cover.

To use it, emit a step whose `analytical_pattern_id` is exactly `"{MAGIC_STEP_SENTINEL}"`
and whose `role` describes, in one precise sentence, the transformation that step must
perform. The role is turned into the operator's instruction, so write it as a concrete
operation on data ("Explain the given SQL query in plain English"), not as a vague goal
("help the user understand").

Rules:
- Prefer a real AP whenever one covers the step. The magic operator is a fallback for a
  genuine gap, not a shortcut around searching the catalogue.
- Call `search_aps` first, and only fall back to the magic operator for steps no result
  covers.
- A magic step takes a single input from the previous step's terminal_outputs (or, if it
  is the first step, from the user's task) and produces one string output.
- A magic step transforms what it is given: explain, summarize, compare, reformat or
  compute from the previous step's output or the user's own words. It never supplies
  facts that neither holds — a plot, a net worth, a forecast, a date, a figure about
  the world. Such a fact is missing information, not a transformation: list it in
  `uncovered`, and do not add a magic step to produce it.
- A magic step may be the only step, when the task only transforms what the user wrote.
- Do not use more than one magic step in a row: collapse consecutive gaps into a single
  magic step whose role describes the whole transformation.
- A transformation gap is filled with a magic step, not reported in `uncovered`.
"""


WEB_SEARCH_PROMPT_SECTION = """
## Web search

For this request the catalogue may also return a **Web Search** AP, which searches the
public web and returns results with their URLs.

Rules:
- Data in the system comes first. Use Web Search only for information that none of
  the given datasets holds: read their tables and columns before deciding. A fact
  Web Search fetches is not `uncovered`.
- When a dataset holds part of what the task needs, get that part from the dataset
  first, and search the web only for the rest, using the dataset's result as context.
- Web Search returns evidence, not an answer: follow it with a step that answers from
  the results and cites their URLs. That step transforms the results (a magic step when
  no AP does it): it is never `uncovered`.
"""
