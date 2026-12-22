import asyncio
from datetime import date
from typing import Any, Dict, List, NamedTuple, Optional, Set
from uuid import UUID, uuid5

import structlog
from moma_management.domain.analytical_pattern import AnalyticalPattern
from moma_management.domain.dataset import Dataset
from moma_management.domain.generated.edges.edge_schema import EdgeLabel
from moma_management.domain.generated.nodes.node_schema import Node
from pydantic import BaseModel, Field

from ap_management.internal.data_types import accepts
from ap_management.internal.dataset_compat import (
    compatible_dataset_ids,
    describe_requirements,
)
from ap_management.internal.graph_utils import (
    find_entry_operator,
    reads_from,
    terminal_operators,
    find_terminal_operator,
    data_type,
    iter_operators,
    wired_input_names,
)
from ap_management.services.ap_catalog.catalog import APCatalog, OperatorPort
from ap_management.services.dataset_catalog.catalog import (
    DatasetCatalog,
    DatasetSummary,
)
from ap_management.services.magic_operator import (
    INSTRUCTION_INPUT,
    MagicOperatorBuilder,
)

from .composer import Composer
from .composer.exceptions import (
    CompositionImpossibleError,
    CompositionInputError,
    CompositionInternalError,
)
from .matchmaker import MAGIC_STEP_SENTINEL, Matchmaker, TaskResolution
from .matchmaker.matchmaker import uses_web_search
from .query_strategy import TABULAR, QueryPlan, QueryStrategy, add_sources
from .planner_exceptions import (
    ApFetchError,
    DatasetBindingError,
    DatasetFetchError,
    DatasetNotFoundError,
    MagicOperatorError,
    MatchmakerError,
    NoApFoundError,
    NoCompatibleDatasetError,
    PlannerCompositionError,
    PlannerError,
)
from .value_suggester import SuggestedParameter, ValueSuggester

logger = structlog.get_logger(__name__)

# Namespace of the fixed ids of saved compositions (UUIDv5). Never change it: the same
# chain of APs would get a new id, and be saved again.
COMPOSITION_NAMESPACE = UUID("6f3c1e52-8a0d-4c7b-9e41-2b5d7a9c0e13")

# Why a plan that only searches the web is refused when datasets were selected.
WEB_ONLY_REFUSAL = ("None of the selected datasets holds this, and a web search alone is no "
                    "answer from them. Ask without selecting datasets to search the web.")


class DatasetRef(BaseModel):
    """A dataset the plan was built against, trimmed for the API response.

    Deliberately narrower than `DatasetSummary`: the plan response does not need the
    summary's `access_urls` or table schemas.
    """

    id: str
    name: str
    kinds: List[str] = []


class VerbosePlan(BaseModel):
    """How the plan was made. For debugging and UIs: nothing here is needed to run it."""

    reasoning: str = Field(description="Why the matchmaker chose these APs.")
    steps: List[TaskResolution] = Field(
        description="The APs composed into the plan, in order, with the role of each.")
    datasets: List[DatasetRef] = []
    used_magic_operator: bool = False
    strategy: str = Field(
        default="catalogue",
        description="Which planning pass produced the plan, chosen by the planner: "
                    "`catalogue` (catalogued APs only), `query` (one SQL query over the "
                    "datasets) or `catalogue_with_magic`.")
    instantiation_parameters: List[SuggestedParameter] = Field(
        default=[],
        description="The values in `state`, one entry per input, with its type and default.")


class _Resolution(NamedTuple):
    """What a planning pass found: the steps, why, and which pass found them."""

    steps: List[TaskResolution]
    reasoning: str
    strategy: str
    # Input values the pass already knows, by input name (the query strategy's SQL).
    inputs: Dict[str, Any] = {}
    # The datasets the steps read, when a step reads several.
    dataset_ids: Set[str] = frozenset()
    # The query strategy's plan, when it gives memory tables their own branches.
    query: Optional[QueryPlan] = None


class PlanResult(BaseModel):
    """The AP produced by the planner and the values to run it with."""

    ap: AnalyticalPattern
    # What the DMM executes: the suggested value of every caller-supplied input, keyed by
    # operator node id: {operator_id: {"inputs": {name: value}}}.
    state: Dict[str, Dict[str, Dict[str, Any]]] = {}
    verbose_plan: Optional[VerbosePlan] = None


class Planner:
    """The planner creates a composition of APs answering a given task."""

    def __init__(
        self,
        matchmaker: Matchmaker,
        composer: Composer,
        ap_catalog: APCatalog,
        value_suggester: ValueSuggester,
        dataset_catalog: DatasetCatalog,
        magic_operator_builder: MagicOperatorBuilder,
        *,
        query_strategy: Optional[QueryStrategy] = None,
        save_generated_aps: bool = False,
    ):
        self.save_generated_aps = save_generated_aps
        self.query_strategy = query_strategy
        self.matchmaker = matchmaker
        self.composer = composer
        self.ap_catalog = ap_catalog
        self.value_suggester = value_suggester
        self.dataset_catalog = dataset_catalog
        self.magic_operator_builder = magic_operator_builder

    async def plan(
        self,
        task: str,
        dataset_ids: Optional[List[str]] = None,
        *,
        allow_magic_operator: bool = False,
        allow_web_search: bool = False,
        allow_model_knowledge: bool = False,
    ) -> PlanResult:
        dataset_ids = dataset_ids or []
        logger.info("Planning AP composition", task=task,
                    dataset_count=len(dataset_ids))

        dataset_graphs = await self._fetch_datasets(dataset_ids)
        datasets = [DatasetSummary.from_dataset(d) for d in dataset_graphs]
        logger.info("Fetched datasets", kinds=[k for d in datasets for k in d.kinds])
        # A pass whose steps cannot be composed into one chain, or whose AP cannot be
        # bound to the requested datasets, gives way to the next pass (catalogue, query,
        # catalogue with magic): two catalogued APs over two datasets may not chain, and
        # a one-dataset AP cannot take two, where one query over both answers. The first
        # error is kept for when no later pass covers the task.
        skip: Set[str] = set()
        failure: Optional[PlannerError] = None
        while True:
            try:
                resolution = await self._resolve_steps(
                    task, datasets, dataset_graphs, allow_magic_operator, allow_web_search,
                    skip=skip, allow_model_knowledge=allow_model_knowledge)
            except NoApFoundError:
                if failure:
                    raise failure
                raise
            try:
                ap, parts, magic_instructions = await self._compose(
                    task, resolution.steps, datasets)
                # Input values set by the plan itself, by operator id.
                fixed: Dict[str, Dict[str, Any]] = {}
                if resolution.query and resolution.query.memory:
                    ap, fixed = add_sources(ap, resolution.query)
                chosen = ({s.dataset_id for s in resolution.steps if s.dataset_id}
                          | resolution.dataset_ids)
                # Bound here only to see that it binds: saving the composition below
                # needs the AP without its data nodes.
                _check_data(ap, datasets)
                _bind_data(ap, dataset_graphs, chosen)
                break
            except (PlannerCompositionError, NoCompatibleDatasetError,
                    DatasetBindingError) as e:
                logger.info("Planning pass did not fit the datasets, trying the next one",
                            strategy=resolution.strategy, error=str(e))
                failure = failure or e
                skip.add(resolution.strategy)
        steps = resolution.steps

        # A new composition of catalogued APs goes to moma, so that its runs are recorded
        # under an AP moma knows. Magic steps are written for one question: not saved.
        if self.save_generated_aps and len(steps) > 1 and len(parts) == len(steps):
            ap = await self._saved_composition(ap, parts)

        ap = _bind_data(ap, dataset_graphs, chosen)
        in_ap = {str(n.id) for n in ap.nodes}

        parameters = self._suggest_parameters(
            task, ap, datasets, magic_instructions, resolution.inputs, fixed)
        state: Dict[str, Dict[str, Dict[str, Any]]] = {}
        for p in parameters:
            state.setdefault(p.operator_id, {"inputs": {}})[
                "inputs"][p.name] = p.suggested_value
        # Also those no port lists: a container an upstream output is written into, a limit.
        for operator_id, values in fixed.items():
            state.setdefault(operator_id, {"inputs": {}})["inputs"].update(values)

        return PlanResult(
            ap=ap,
            state=state,
            verbose_plan=VerbosePlan(
                reasoning=resolution.reasoning,
                steps=steps,
                # The datasets the plan reads (or all requested, when it binds none).
                datasets=[DatasetRef(id=d.id, name=d.name, kinds=d.kinds)
                          for d, g in zip(datasets, dataset_graphs)
                          if any(str(n.id) in in_ap for n in g.nodes)]
                or [DatasetRef(id=d.id, name=d.name, kinds=d.kinds) for d in datasets],
                used_magic_operator=bool(magic_instructions),
                instantiation_parameters=parameters,
                strategy=resolution.strategy,
            ),
        )

    async def _compose(
        self, task: str, steps: List[TaskResolution], datasets: List[DatasetSummary],
    ) -> tuple[AnalyticalPattern, List[AnalyticalPattern], Dict[str, str]]:
        """Left-fold the steps into one AP: the AP, the catalogued APs as fetched (the
        composer edits the first one), and the instructions of the magic steps built on
        the fly, to hand back as parameters. `PlannerCompositionError` when the steps do
        not make one chain ending in one answer."""
        magic_instructions: Dict[str, str] = {}
        ap: Optional[AnalyticalPattern] = None
        parts: List[AnalyticalPattern] = []

        for step in steps:
            if step.analytical_pattern_id == MAGIC_STEP_SENTINEL:
                upstream = _terminal_outputs(ap) if ap else []
                next_ap, instruction = await self._build_magic_ap(
                    task, step.role, upstream, datasets
                )
                # Composition never rewrites operator ids, so this key still addresses
                # the same operator once the chain is stitched together.
                magic_instructions[str(
                    next(iter_operators(next_ap)).id)] = instruction
            else:
                try:
                    next_ap = await self.ap_catalog.get(step.analytical_pattern_id)
                except Exception as e:
                    logger.error("Failed to fetch AP",
                                 ap_id=step.analytical_pattern_id, error=str(e))
                    raise ApFetchError(step.analytical_pattern_id, e) from e
                parts.append(next_ap.model_copy(deep=True))

            if ap is None:
                ap = next_ap
                continue

            logger.info("Composing APs")
            earlier_ops = {str(op.id) for op in iter_operators(ap)}
            new_ends = len(terminal_operators(next_ap))
            try:
                ap = await self.composer.compose(ap, next_ap)
            except (CompositionInputError, CompositionImpossibleError, CompositionInternalError) as e:
                logger.error("AP composition failed", error=str(e))
                raise PlannerCompositionError(
                    f"Failed to compose APs: {e}") from e
            # A step the composer could not wire to the previous one at most follows it:
            # the plan forks and ends in two separate answers, one of which gets lost.
            if not reads_from(ap, earlier_ops):
                logger.error("Composed AP forks", step=step.role)
                raise PlannerCompositionError(
                    f"Failed to compose APs: the step '{step.role}' takes nothing from the "
                    "step before it, so the plan would end in two separate answers. "
                    "Ask the parts of the question separately.")
            # Wired, but to an earlier step than the last one: the last step stays a final
            # step next to the new one, and the plan ends in two answers all the same.
            if len(terminal_operators(ap)) > new_ends:
                logger.error("Composed AP branches", step=step.role)
                raise PlannerCompositionError(
                    f"Failed to compose APs: the step '{step.role}' reads from an earlier "
                    "step instead of the last one, so the plan would end in two separate "
                    "answers. Ask the parts of the question separately.")
        return ap, parts, magic_instructions

    async def _saved_composition(
        self, ap: AnalyticalPattern, parts: List[AnalyticalPattern]
    ) -> AnalyticalPattern:
        """The composition as moma holds it: the stored one if moma has its fixed id,
        else this one under that id, saved.

        Best effort: when moma fails, the plan goes on with the composition under its
        fixed id, and only its runs go unrecorded.
        """
        composition = _as_composition(ap, parts)
        ap_id = str(composition.root.id)
        try:
            find_entry_operator(composition)
            find_terminal_operator(composition)
        except ValueError as e:
            # A step fed by an earlier step's output plus another one gives a fan-out:
            # the catalogue (APSummary) only describes single chains, so keep it out.
            logger.info("Composition not saved: not a single chain", ap_id=ap_id, error=str(e))
            return composition
        try:
            stored = await self.ap_catalog.find(ap_id)
            if stored is not None:
                logger.info("Reusing a saved composition", ap_id=ap_id)
                return stored
            # shortcut: two plans of the same new chain at once both save it, and moma
            # merges them: two different mappings would end up in one AP. Rare on a demo.
            await self.ap_catalog.save(composition)
            logger.info("Saved the composition in MoMa", ap_id=ap_id)
        except Exception as e:
            logger.warning("Composition not saved in MoMa", ap_id=ap_id, error=str(e))
        return composition

    async def _resolve_steps(
        self, task: str, datasets: List[DatasetSummary], dataset_graphs: List[Dataset],
        allow_magic_operator: bool, allow_web_search: bool = False,
        skip: Set[str] = frozenset(), allow_model_knowledge: bool = False,
    ) -> _Resolution:
        """The steps of the first planning pass that covers the whole task.

        In order, so that answers read from data come before steps the LLM performs:
        catalogued APs alone, one SQL query over the datasets (`QueryStrategy`), then
        catalogued APs with the magic operator when allowed. When none covers the task:
        `NoApFoundError`, with the matchmaker's last reasons.

        One exception: a catalogue plan that reads one of several requested tabular
        datasets may answer half of a question spanning them (circuits per country in F1,
        without the movies of Wikidata), so the query strategy is asked too, and its plan
        wins when it reads more of them.

        `skip`: the passes not to return, because their steps did not compose.
        """
        ap_list = await self._match(task, datasets, False, allow_web_search)
        catalogue = None
        if ap_list.steps and not ap_list.uncovered and "catalogue" not in skip:
            catalogue = _Resolution(ap_list.steps, ap_list.reasoning, "catalogue")
        read = {s.dataset_id for s in ap_list.steps if s.dataset_id}
        tabular = [d for d in datasets if not set(TABULAR).isdisjoint(d.kinds)]
        # A catalogue plan that searches the web hands snippets to a later step; the query
        # strategy can read rows off the web into the query instead, each citing its page.
        # It is asked first then, and wins when its query reads a web table.
        searches_web = bool(catalogue and allow_web_search and await self._searches_web(ap_list.steps))
        # A plan that only searches the web reads none of the requested datasets: like a
        # query on the model's memory alone, it is no answer from the data ("Who won the
        # 1998 World Cup?" on F1 was answered from web snippets). The query may still read them.
        web_only = searches_web and bool(datasets) and not read
        if web_only:
            catalogue = None
        # With the model's memory or the web allowed, a catalogue plan on one dataset may
        # miss what no column holds without saying so ("founded earliest" answered from F1
        # alone, years missing): the query strategy is asked too, and wins when it reads
        # such a table.
        sources_allowed = allow_model_knowledge or allow_web_search
        if (catalogue and not searches_web and not sources_allowed
                and (not self.query_strategy or len(tabular) < 2 or len(read) > 1)):
            return catalogue

        # A catalogued AP that covers part of a task on one dataset leaves the rest (explain
        # the questions it returns) to a magic step; a query over that dataset would answer
        # only the data part and drop the rest without a word.
        # With model memory or the web allowed, the query may fill the rest from them.
        partial_on_one = (bool(ap_list.steps and ap_list.uncovered) and len(tabular) < 2
                          and not (allow_model_knowledge or allow_web_search))
        if self.query_strategy and dataset_graphs and not partial_on_one and "query" not in skip:
            query = await self.query_strategy.plan(
                task, dataset_graphs, allow_model_knowledge=allow_model_knowledge,
                allow_web_search=allow_web_search)
            reads_source = bool(query) and bool(query.memory)
            if query and (not catalogue or reads_source or len(query.dataset_ids) > max(len(read), 1)):
                logger.info("Query strategy resolved the task", sql=query.sql)
                role = ("Match the values the datasets share, then run one SQL query over them"
                        if query.matching else "Run one SQL query over the datasets")
                inputs = {"sql_query": query.sql,
                          **({"schema_info": query.schema_info} if query.matching else {})}
                return _Resolution(
                    [TaskResolution(role=role, analytical_pattern_id=query.ap_id)],
                    query.reasoning, "query", inputs=inputs, dataset_ids=set(query.dataset_ids),
                    query=query)
        if catalogue:
            return catalogue

        if allow_magic_operator and "catalogue_with_magic" not in skip:
            ap_list = await self._match(task, datasets, True, allow_web_search)
            if ap_list.steps and not ap_list.uncovered:
                # The same rule as above: a magic step adds no dataset to a web search.
                if not (allow_web_search and datasets and not any(s.dataset_id for s in ap_list.steps)
                        and await self._searches_web(ap_list.steps)):
                    return _Resolution(ap_list.steps, ap_list.reasoning, "catalogue_with_magic")
                web_only = True

        # Refused rather than answered in part: the user would not know what is missing.
        # A magic step is not a fallback for an empty answer either: it would answer
        # from the LLM's memory, which the matchmaker is told never to do.
        if ap_list.uncovered:
            raise NoApFoundError(
                f"{ap_list.reasoning} (not covered: {'; '.join(ap_list.uncovered)})")
        # The matchmaker's reasoning there describes the web plan, as if it answered.
        if web_only:
            raise NoApFoundError(WEB_ONLY_REFUSAL)
        raise NoApFoundError(ap_list.reasoning)

    async def _searches_web(self, steps: List[TaskResolution]) -> bool:
        """Whether a step's catalogued AP searches the web."""
        for step in steps:
            try:
                if uses_web_search(await self.ap_catalog.get(step.analytical_pattern_id)):
                    return True
            except Exception:  # an AP that cannot be read is not one that searches
                continue
        return False

    async def _match(self, task: str, datasets: List[DatasetSummary], magic: bool,
                     allow_web_search: bool):
        try:
            ap_list = await self.matchmaker.resolve(
                task, datasets, allow_magic_operator=magic, allow_web_search=allow_web_search)
        except Exception as e:
            logger.error("Matchmaker failed", error=str(e))
            raise MatchmakerError(f"Matchmaker failed to process task: {e}") from e
        logger.info("Matchmaker answered", magic=magic, step_count=len(ap_list.steps),
                    uncovered=ap_list.uncovered, reasoning=ap_list.reasoning)
        return ap_list

    async def _fetch_datasets(self, dataset_ids: List[str]) -> List[Dataset]:
        """Fetch every requested dataset concurrently."""
        if not dataset_ids:
            return []

        results = await asyncio.gather(
            *(self.dataset_catalog.get(id) for id in dataset_ids),
            return_exceptions=True,
        )

        graphs: List[Dataset] = []
        for dataset_id, result in zip(dataset_ids, results):
            if isinstance(result, ValueError):
                # The catalogs raise ValueError for "no such id", which is the caller's
                # mistake, not an upstream failure.
                logger.error("Dataset not found", dataset_id=dataset_id)
                raise DatasetNotFoundError(dataset_id) from result
            elif isinstance(result, BaseException):
                logger.error("Failed to fetch dataset",
                             dataset_id=dataset_id, error=str(result))
                raise DatasetFetchError(dataset_id, result) from result
            graphs.append(result)
        return graphs

    async def _build_magic_ap(
        self,
        task: str,
        role: Optional[str],
        upstream_outputs: List[OperatorPort],
        datasets: List[DatasetSummary],
    ):
        try:
            return await self.magic_operator_builder.build(
                task, role=role, upstream_outputs=upstream_outputs, datasets=datasets
            )
        except Exception as e:
            logger.error("Magic operator build failed", error=str(e))
            raise MagicOperatorError(
                f"Failed to build a magic operator: {e}") from e

    def _suggest_parameters(
        self,
        task: str,
        ap: AnalyticalPattern,
        datasets: List[DatasetSummary],
        magic_instructions: Dict[str, str],
        known: Dict[str, Any],
        fixed: Dict[str, Dict[str, Any]] = {},
    ) -> List[SuggestedParameter]:
        """One suggested value per operator input the AP does not already receive from
        an upstream operator. `known` values (by input name) are taken as they are, and
        `fixed` ones (by operator id, then input name) before them."""
        logger.info(
            "Planning complete. Suggesting parameters for AP instantiation",
            ap_id=str(ap.root.id),
        )

        parameters: List[SuggestedParameter] = []
        for operator in iter_operators(ap):
            ports = _unsatisfied_inputs(ap, operator)
            if not ports:
                continue

            operator_id = str(operator.id)
            operator_name = operator.properties.get("name", "")
            instruction = magic_instructions.get(operator_id)

            if instruction is not None:
                # The instruction was written by the magic operator builder for this exact
                # step; asking the value suggester to re-invent it would only lose it.
                parameters.extend(_instruction_parameters(
                    ports, instruction, operator_id, operator_name))
            else:
                values = {**known, **fixed.get(operator_id, {})}
                parameters.extend(
                    SuggestedParameter(**port.model_dump(), suggested_value=values[port.name],
                                       operator_id=operator_id, operator_name=operator_name)
                    for port in ports if port.name in values)
                ports = [port for port in ports if port.name not in values]
                if not ports:
                    continue
                parameters.extend(self.value_suggester.suggest(
                    task, ports,
                    datasets=datasets,
                    operator_id=operator_id,
                    operator_name=operator_name,
                ))

        return parameters


def _unsatisfied_inputs(ap: AnalyticalPattern, operator: Node) -> List[OperatorPort]:
    """The operator's inputs that still need a caller-supplied value.

    Inputs already fed by an `input` edge are excluded: the executor resolves those from
    the upstream operator at run time, and that value overrides anything suggested here.
    So are data inputs, which `_bind_data` wires to a dataset node.
    """
    wired = wired_input_names(ap, str(operator.id))
    return [
        port for port in OperatorPort.from_properties(
            [i for i in operator.properties.get("inputs", []) if not data_type(i)])
        if port.name not in wired
    ]


def _bind_data(ap: AnalyticalPattern, datasets: List[Dataset],
               chosen: Set[str] = frozenset()) -> AnalyticalPattern:
    """Wire each data input to the node of its type (or of a subtype, for a parent
    type such as StructuredData) in the requested datasets.

    The node is added to the AP with the tables it contains (`Table -containedIn->` it),
    plus an `input` edge without a mapping from it to the operator: the AP Executor
    passes the whole node to the input of that type. New nodes go at the end, so node
    positions that mappings point at (`to['inputs']['nodes'][3]...`) stay valid.

    When an input matches nodes of several datasets, the ones the steps read (`chosen`
    dataset ids) win. A list of datasets (`type: array`, `items: <data type>`) takes all
    of them.

    Raises:
        DatasetBindingError: when a required data input matches no node, or when an
            input matches several (the caller would have to say which one).
    """
    graph = ap.model_dump(mode="json", by_alias=True)
    present = {n["id"] for n in graph["nodes"]}

    def add(node: Node) -> None:
        if str(node.id) not in present:
            present.add(str(node.id))
            graph["nodes"].append(node.model_dump(mode="json", by_alias=True))

    def wire(dataset: Dataset, node: Node, operator: Node) -> None:
        if str(node.id) not in present:
            add(node)
            by_id = {str(n.id): n for n in dataset.nodes}
            for edge in dataset.edges or []:
                if (EdgeLabel.contained_in in edge.labels and str(edge.to) == str(node.id)
                        and str(edge.from_) in by_id):
                    add(by_id[str(edge.from_)])
                    graph["edges"].append(edge.model_dump(mode="json", by_alias=True))
        graph["edges"].append(
            {"from": str(node.id), "to": str(operator.id), "labels": ["input"]})

    for operator in iter_operators(ap):
        for port in operator.properties.get("inputs", []):
            type_ = data_type(port)
            if not type_:
                continue
            fits = [(ds, node) for ds in datasets for node in ds.nodes
                    if accepts(type_, node.labels)]
            if len(fits) > 1:
                fits = [f for f in fits if str(f[0].root_id) in chosen] or fits
            if port.get("type") == "array" and fits:
                for dataset, node in fits:
                    wire(dataset, node, operator)
                continue
            if len(fits) != 1:
                if not fits and not port.get("required", True):
                    continue
                # shortcut: two datasets of the same type would need the request to say
                # which input gets which; no AP needs that yet.
                raise DatasetBindingError(
                    operator.properties.get("name", str(operator.id)),
                    port["name"], type_, len(fits))

            wire(*fits[0], operator)

    return AnalyticalPattern.model_validate(graph)


def _check_data(ap: AnalyticalPattern, datasets: List[DatasetSummary]) -> None:
    """An AP whose operators cannot touch the caller's data would only fail later, in
    the executor, where the reason is much harder to see."""
    if datasets and not compatible_dataset_ids(ap, datasets):
        raise NoCompatibleDatasetError(
            describe_requirements(ap), [k for d in datasets for k in d.kinds])


def _composition_id(parts: List[AnalyticalPattern]) -> UUID:
    """The same id for every composition of the same APs in the same order.

    Each step's operator names and versions are part of it: once an operator gets a new
    version, a plan saves a new composition rather than reusing one built on the old.
    shortcut: an AP changed without any version change keeps its compositions; delete
    them in moma to have them rebuilt.
    """
    key = " | ".join(
        f"{p.root.id}@" + ",".join(
            f"{op.properties.get('name', '')}:{op.properties.get('version', '')}"
            for op in iter_operators(p))
        for p in parts
    )
    return uuid5(COMPOSITION_NAMESPACE, key)


def _as_composition(ap: AnalyticalPattern, parts: List[AnalyticalPattern]) -> AnalyticalPattern:
    """The composed AP as a catalogue AP of its own: fixed root id, a name and description
    built from its steps, and new ids for its operators and the ResultType nodes between
    them. moma refuses an AP whose operators already belong to another one, and the
    composer keeps the catalogued APs' operator ids.
    """
    ap_id = _composition_id(parts)
    graph = ap.model_dump(mode="json", by_alias=True)
    old_root = str(ap.root.id)
    new_ids = {old_root: str(ap_id)}
    for node in graph["nodes"]:
        labels = node["labels"]
        if "Operator" in labels or ("ResultType" in labels and "Data" not in labels):
            new_ids[node["id"]] = str(uuid5(ap_id, node["id"]))
    for node in graph["nodes"]:
        node["id"] = new_ids.get(node["id"], node["id"])
    for edge in graph.get("edges") or []:
        edge["from"] = new_ids.get(edge["from"], edge["from"])
        edge["to"] = new_ids.get(edge["to"], edge["to"])

    steps = [p.root.properties for p in parts]
    # Some catalogued descriptions are stored wrapped in quotes.
    descriptions = [str(s.get("description", "")).strip('"') for s in steps]
    root = next(n for n in graph["nodes"] if n["id"] == str(ap_id))
    root["properties"].update({k: v for k, v in {
        "name": " → ".join(str(s.get("name", "")) for s in steps),
        "description": " Then ".join(
            f"{s.get('name', '')}: {d}" for s, d in zip(steps, descriptions)),
        "process": steps[0].get("process"),
        "publishedDate": date.today().isoformat(),
        "composedFrom": [str(p.root.id) for p in parts],
    }.items() if v is not None})
    return AnalyticalPattern.model_validate(graph)


def _terminal_outputs(ap: AnalyticalPattern) -> List[OperatorPort]:
    """The outputs a following step would consume, used to name a magic step's input."""
    terminal = find_terminal_operator(ap)
    return OperatorPort.from_properties(terminal.properties.get("outputs", []))


def _instruction_parameters(
    ports: List[OperatorPort],
    instruction: str,
    operator_id: str,
    operator_name: str,
) -> List[SuggestedParameter]:
    """
    Bind a magic operator's `instruction` input to the generated instruction, and leave its
    payload input for the caller (or, mid-chain, for the upstream operator that feeds it).
    """
    return [
        SuggestedParameter(
            **port.model_dump(),
            suggested_value=instruction if port.name == INSTRUCTION_INPUT else port.default,
            operator_id=operator_id,
            operator_name=operator_name,
        )
        for port in ports
    ]
