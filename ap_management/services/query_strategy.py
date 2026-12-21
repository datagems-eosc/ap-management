"""The query strategy: one SQL query over the caller's tabular datasets.

Used when no catalogued AP answers the question (see `Planner._resolve_steps`). The
query is written by Alessandra Cicciarelli's NL-to-SQL (`resolve_query`, from
LIG-DAISY-MoMa/ap-management-strategy-query-source-decomposition) over one schema that
merges every dataset, each table named ``<dataset>__<table>`` (her NL-to-SQL refuses
``dataset.table``). It runs in a catalogued AP whose operator takes a `sql_query` and
several datasets: Execute SQL on GRICAD. Without such an AP in the catalogue (DataGEMS),
the strategy does not apply.

Datasets share no keys, so a join between two of them goes through a mapping table when
the catalogue has an AP that makes one: Join sources → Explain SQL. Join sources pairs the
values at run time ("USA" with the row "United States"), rewrites the query to join through
its mapping tables and hands the result on. The planner only decides that the query needs
it (`joins_two_datasets`) and passes moma's column labels (`schema_info`). Without that AP
in the catalogue, the join stays exact.

The planner only reads metadata: names, types and the profiler's samples, never the data.

With `allow_model_knowledge`, a question that needs facts no dataset holds (the length of
each circuit) gets them from the model's memory: the planner declares each missing table
(``memory__<name>``, its columns) in the schema the query is written over, and each is
built at run time with Alessandra's `llm-internal` pipeline, each row with its rating as
its probability. The rules: the query reads at least one dataset table first, and each
memory table is joined to a dataset table, so that no answer row comes from memory alone.

With `allow_web_search`, the query may also read tables filled from web search
(``web__<name>``), exactly like memory tables but capped at 10 values per branch.
When both flags are on, the prompt chooses per table: stable well-known facts go to
memory, facts that change or need a citation go to the web.

When the catalogue has an AP that builds such a table (Ask model knowledge or Ask the
web: each takes the `table` and the `values` to ask about), each source table gets its own
branch in front of Join sources (`add_sources`): Execute SQL lists the values of the
dataset side of its join (`values_query`), the source AP builds the table from them, and
Join sources takes the table in its `tables` input. Without that AP, or when a table gets
no branch, the query is not used.
"""
import asyncio
import json
import uuid
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional

import sqlglot
import structlog
from gateway_provenance.planning.nl_to_sql import resolve_query
from gateway_provenance.planning.planner import build_query_plan
from moma_management.domain.analytical_pattern import AnalyticalPattern
from moma_management.domain.dataset import Dataset
from pydantic import BaseModel
from sqlglot import exp

from ap_management.internal.data_types import accepts
from ap_management.internal.graph_utils import (
    data_type,
    find_entry_operator,
    find_terminal_operator,
    iter_operators,
)
from ap_management.internal.llm import LLM
from ap_management.services.ap_catalog.catalog import APCatalog
from ap_management.services.dataset_catalog.catalog import ROOT_LABEL, _summarize_tables

logger = structlog.get_logger(__name__)

# The data nodes a SQL query can read, and the input the query operator takes them on.
TABULAR = ("CsvSet", "RelationalDatabase")
SQL_INPUT = "sql_query"
# The input Join sources takes moma's column labels on.
SCHEMA_INPUT = "schema_info"
# What the catalogue is searched with to find the query AP.
QUERY_AP_SEARCH = "Run a SQL query over tabular datasets"
# The tables filled from the model's memory: their prefix, and their mark in `schema_info`
# (Join sources reads it).
MEMORY_PREFIX = "memory"
MEMORY = "model memory"
WEB_PREFIX = "web"
WEB = "web search"
SOURCE_PREFIXES = {MEMORY_PREFIX, WEB_PREFIX}
# What the catalogue is searched with to find the AP that builds a table from the model's
# memory or the web, the inputs that tell it, and the input Join sources takes the built
# tables on.
MEMORY_SOURCE_AP_SEARCH = "Ask the model's knowledge for a table no dataset has"
WEB_SOURCE_AP_SEARCH = "Ask the web (search results) for a table no dataset has"
SOURCE_INPUTS = {"table", "values"}
TABLES_INPUT = "tables"
# The values one memory table may be asked for: Ask model knowledge refuses a longer list.
MAX_VALUES = 200
MAX_WEB_ROWS = 10

MEMORY_PROMPT = """The question below is asked about the datasets of the schema. List the facts
it needs that no table or column of the schema holds, as tables to fill from general
knowledge, one row per entity the datasets already have.

Each table has a name (snake_case), a description (what one row is, with the subject
domain), and columns: first the column holding the entity's name, the same kind of value as
a column of a dataset table, to join on; then one column per missing fact.

- Never a fact a dataset column already holds: the datasets always win.
- Return no table when the schema answers the question, or when the question is not about the
  entities of the datasets (then the datasets cannot ground it).
- No column named id or ending in _id.

Schema:
{schema}

Question:
{question}"""


class MemoryColumn(BaseModel):
    name: str
    description: str


class MemoryTable(BaseModel):
    name: str
    description: str
    columns: List[MemoryColumn]


class MemoryTables(BaseModel):
    tables: List[MemoryTable] = []


@dataclass
class QueryPlan:
    ap_id: str
    sql: str
    # The ids of the datasets the query reads.
    dataset_ids: List[str]
    reasoning: str
    # moma's column labels for the query's tables, for Join sources (empty without it).
    schema_info: Dict[str, Dict[str, Any]] = field(default_factory=dict)
    # Whether the plan is the matching AP: the query joins two datasets.
    matching: bool = False
    # Per memory table built by its own branch: {"sql": its values query, "table": {name,
    # columns, description}}, and the operators of that branch, as catalogued (`add_sources`).
    memory: Dict[str, Dict[str, Any]] = field(default_factory=dict)
    query_operator: Optional[Dict[str, Any]] = None
    source_operator: Optional[Dict[str, Any]] = None


class QueryStrategy:
    def __init__(self, llm: LLM, catalog: APCatalog):
        self.llm = llm
        self.catalog = catalog

    async def plan(self, task: str, datasets: List[Dataset], *,
                   allow_model_knowledge: bool = False,
                   allow_web_search: bool = False) -> Optional[QueryPlan]:
        """The query answering the task and the AP to run it in, or None when the
        datasets have no tables, the catalogue has no such AP, or no query answers it.
        With `allow_model_knowledge`, the query may read tables filled from the model's
        memory; with `allow_web_search`, tables filled from web search
        (see the module's docstring)."""
        schema, owners = merged_schema(datasets)
        if not schema:
            return None
        plain, matching = await self._query_aps()
        if plain is None and matching is None:
            logger.info("Query strategy skipped: no AP runs a SQL query over several datasets")
            return None
        # Source tables are joined by Join sources: without it, none.
        if (allow_model_knowledge or allow_web_search) and matching:
            schema = {**schema, **await self._source_tables(
                task, schema, allow_model_knowledge=allow_model_knowledge,
                allow_web_search=allow_web_search)}
        try:
            sql = (await asyncio.to_thread(resolve_query, task, schema, self.llm.text))["sql"]
        except ValueError as e:
            logger.info("Query strategy found no query", reason=str(e))
            return None
        sql = dataset_first(sql)
        if refusal := source_refusal(sql):
            logger.info("Query strategy refused a query on external sources", reason=refusal, sql=sql)
            return None
        matched = bool(matching) and joins_two_datasets(sql, schema)
        if matched:
            ap = matching
        elif plain:
            ap = plain
        else:
            logger.info("Query strategy skipped: the query joins no two datasets", sql=sql)
            return None
        used = {t.name for t in sqlglot.parse_one(sql, read="postgres").find_all(exp.Table)}
        dataset_ids = list(dict.fromkeys(owners[t] for t in used if t in owners))
        names = {t: schema[t]["dataset"] for t in used if t in schema}
        from_sources = sorted(t for t in used if _dataset(t) in SOURCE_PREFIXES and t in schema)
        branches = await self._branches(sql, from_sources, schema, plain) if from_sources else None
        if from_sources and branches is None:
            logger.info("Query strategy skipped: no branch builds its source tables", sql=sql)
            return None
        source_phrases = []
        for t in from_sources:
            prefix = _dataset(t)
            source_name = "the model's memory" if prefix == MEMORY_PREFIX else "the web"
            source_phrases.append(f"{schema[t]['description']} from {source_name}")
        source_text = (", with " + ", ".join(source_phrases) + ",") if source_phrases else ""
        return QueryPlan(
            ap_id=str(ap.root.id), sql=sql, dataset_ids=dataset_ids, matching=matched,
            **(branches or {}),
            schema_info=schema_info(sql, schema) if matched else {},
            reasoning="No catalogued pattern answers the question; one SQL query over "
                      + ", ".join(sorted(set(names.values()) - {MEMORY, WEB}))
                      + source_text
                      + (" does, its values matched first." if matched else " does."))

    async def _source_tables(self, task: str, schema: Dict[str, Dict[str, Any]], *,
                             allow_model_knowledge: bool = False,
                             allow_web_search: bool = False) -> Dict[str, Dict[str, Any]]:
        """The tables the question needs that no dataset has, in the schema's shape, named
        ``memory__<name>`` or ``web__<name>`` and marked as from the model's memory or the
        web. None when the model fails: the query is then written over the datasets alone."""
        shown = {name: {k: v for k, v in info.items() if k in ("dataset", "columns", "descriptions")}
                 for name, info in schema.items()}
        prompt = MEMORY_PROMPT.format(schema=json.dumps(shown, ensure_ascii=False),
                                      question=json.dumps(task, ensure_ascii=False))
        if allow_web_search:
            prompt += ("\n\nPrefix each table with `memory__` for stable well-known facts or "
                       "`web__` for facts that change or need a citation." if allow_model_knowledge
                       else "\n\nPrefix each table with `web__`: it is filled from web search.")
        try:
            answer = await asyncio.to_thread(
                self.llm.completion, [{"role": "user", "content": prompt}], MemoryTables)
        except Exception as e:
            logger.warning("Source tables not declared", error=str(e))
            return {}
        tables = {}
        for table in answer.tables:
            raw = table_name(table.name)
            if allow_web_search and "__" in raw:
                prefix, base = raw.split("__", 1)
                prefix = prefix.lower()
                if prefix not in SOURCE_PREFIXES:
                    continue
            else:
                prefix = MEMORY_PREFIX
                base = raw
            if prefix == MEMORY_PREFIX and not allow_model_knowledge:
                continue
            if prefix == WEB_PREFIX and not allow_web_search:
                continue
            name = f"{prefix}__{table_name(base)}"
            columns = [c for c in table.columns if c.name.isidentifier()]
            if not name.isidentifier() or len(columns) < 2:
                continue
            source_label = MEMORY if prefix == MEMORY_PREFIX else WEB
            tables[name] = {"dataset": source_label, "source": source_label,
                            "description": table.description,
                            "columns": [c.name for c in columns],
                            "descriptions": {c.name: c.description for c in columns}}
        logger.info("Source tables declared", tables=sorted(tables))
        return tables

    async def _branches(self, sql: str, tables: List[str], schema: Dict[str, Dict[str, Any]],
                        plain: Optional[AnalyticalPattern]) -> Optional[Dict[str, Any]]:
        """The `QueryPlan` fields that give each source table its own branch, or None when
        the catalogue cannot build one (the query is then not used)."""
        memory_source = None
        for ap in await self.catalog.search(MEMORY_SOURCE_AP_SEARCH):
            if builds_source_table(ap) and _source_ap_name(ap) == "Ask model knowledge":
                memory_source = ap
                break
        web_source = None
        for ap in await self.catalog.search(WEB_SOURCE_AP_SEARCH):
            if builds_source_table(ap) and _source_ap_name(ap) == "Ask the web":
                web_source = ap
                break
        if plain is None:
            return None
        sources = {}
        try:
            plan = build_query_plan(sql)
        except ValueError as e:
            logger.info("No branch: the query has no plan", reason=str(e))
            return None
        dump = lambda ap: next(iter_operators(ap)).model_dump(mode="json", by_alias=True)
        for table in tables:
            prefix = _dataset(table)
            source_ap = memory_source if prefix == MEMORY_PREFIX else web_source
            if source_ap is None:
                logger.info("No branch for a source table", table=table, reason=f"no {prefix} source AP")
                return None
            try:
                query, column = values_query(sql, table)
            except ValueError as e:
                logger.info("No branch for a source table", table=table, reason=str(e))
                return None
            info = schema[table]
            leaf = next((t for t in plan.leaf_tasks if t.table_name == table), None)
            predicates = leaf.local_predicates if leaf else []
            sources[table] = {"sql": query, "table": {
                "name": table, "columns": info["columns"], "description": info.get("description", ""),
                "key": column, "predicates": predicates},
                "source_operator": dump(source_ap)}
        return {"memory": sources, "query_operator": dump(plain),
                "source_operator": dump(memory_source) if memory_source else dump(web_source) if web_source else None}

    async def _query_aps(self) -> tuple[Optional[AnalyticalPattern], Optional[AnalyticalPattern]]:
        """The catalogued APs running a query: one operator taking a `sql_query` and several
        tabular datasets (Execute SQL), and one whose first step matches the values first."""
        plain = matching = None
        # shortcut: moma's search returns its 10 best matches; once 10 saved compositions
        # rank above these, the strategy no longer finds them (7 APs on GRICAD today).
        for ap in await self.catalog.search(QUERY_AP_SEARCH):
            operators = list(iter_operators(ap))
            if len(operators) == 1 and _runs_query(operators[0]):
                plain = plain or ap
            elif matches_values(ap):
                matching = matching or ap
        return plain, matching


def matches_values(ap: AnalyticalPattern) -> bool:
    """An AP whose first step is Join sources: it takes the query the strategy writes and
    moma's column labels, matches the values and rewrites the query itself, so only this
    strategy can fill it (the matchmaker never offers it)."""
    try:
        entry, terminal = find_entry_operator(ap), find_terminal_operator(ap)
    except (ValueError, IndexError):  # a fan-out, or no operator: not this AP
        return False
    inputs = entry.properties.get("inputs", [])
    return (entry is not terminal and _runs_query(entry)
            and any(i.get("name") == SCHEMA_INPUT for i in inputs))


def builds_source_table(ap: AnalyticalPattern) -> bool:
    """An AP of one operator that builds a table no dataset has from the `values` it is
    given (Ask model knowledge or Ask the web): only this strategy knows the values, so
    the matchmaker never offers it either."""
    operators = list(iter_operators(ap))
    return (len(operators) == 1
            and SOURCE_INPUTS <= {i.get("name") for i in operators[0].properties.get("inputs", [])})


def _source_ap_name(ap: AnalyticalPattern) -> Optional[str]:
    """The name of the single operator of a source-table AP, or None."""
    operators = list(iter_operators(ap))
    if len(operators) == 1:
        return operators[0].properties.get("name")
    return None


def add_sources(ap: AnalyticalPattern, plan: QueryPlan) -> tuple[AnalyticalPattern, Dict[str, Dict[str, Any]]]:
    """The matching AP with one branch per source table of `plan` in front of its first
    operator (Join sources): Execute SQL runs the table's values query, the source AP
    builds the table from them, and Join sources takes it in ``tables['<table>']``. Also
    the input values each new operator, and Join sources, starts with, by operator id: the
    executor writes each table into the ``tables`` object Join sources starts with.
    """
    graph = ap.model_dump(mode="json", by_alias=True)
    root, join = str(ap.root.id), str(find_entry_operator(ap).id)
    inputs: Dict[str, Dict[str, Any]] = {join: {TABLES_INPUT: {}}}
    # moma checks that a mapped input is declared. Declared here, not in the catalogue:
    # there, an input nothing feeds would get a suggested value on every plan.
    node = next(n for n in graph["nodes"] if n["id"] == join)
    ports = node["properties"].setdefault("inputs", [])
    if TABLES_INPUT not in {p.get("name") for p in ports}:
        ports.append({"name": TABLES_INPUT, "type": "object", "required": False,
                      "description": "The tables source operators built, by name."})
    for table, source in plan.memory.items():
        run, ask, values, built = (str(uuid.uuid4()) for _ in range(4))
        source_operator = source.get("source_operator") or plan.source_operator
        prefix = _dataset(table)
        source_desc = "the web" if prefix == WEB_PREFIX else "the model's knowledge"
        max_rows = MAX_WEB_ROWS if prefix == WEB_PREFIX else MAX_VALUES
        graph["nodes"] += [
            {**plan.query_operator, "id": run}, {**source_operator, "id": ask},
            # moma wants a ResultType named after the field mapped through it.
            {"id": values, "labels": ["ResultType"], "properties": {
                "name": "values", "description": f"The values {table} is asked for."}},
            {"id": built, "labels": ["ResultType"], "properties": {
                "name": "table", "description": f"{table}, built from {source_desc}."}},
        ]
        mapping = lambda to, from_: {"mapping": {to: from_}}
        graph["edges"] += [
            {"from": root, "to": run, "labels": ["consist_of"]},
            {"from": root, "to": ask, "labels": ["consist_of"]},
            {"from": run, "to": values, "labels": ["output"],
             "properties": mapping("to['values']", "from['outputs']['result']")},
            {"from": values, "to": ask, "labels": ["input"],
             "properties": mapping("to['inputs']['values']", "from['values']")},
            {"from": ask, "to": built, "labels": ["output"],
             "properties": mapping("to['table']", "from['outputs']['table']")},
            {"from": built, "to": join, "labels": ["input"],
             "properties": mapping(f"to['inputs']['{TABLES_INPUT}']['{table}']", "from['table']")},
            # A later operator follows the earlier one.
            {"from": ask, "to": run, "labels": ["follows"], "properties": {}},
            {"from": join, "to": ask, "labels": ["follows"], "properties": {}},
        ]
        inputs[run] = {SQL_INPUT: source["sql"], "max_rows": max_rows}
        inputs[ask] = {"table": {k: v for k, v in source["table"].items() if k != "key"}}
    return AnalyticalPattern.model_validate(graph), inputs


def values_query(sql: str, table: str) -> tuple[str, str]:
    """The query listing the values memory table `table` is asked for, and its join column:
    the distinct values of the dataset side of its join, named after that column, under the
    query's joins and conditions that read neither a memory table nor another dataset (a
    join between two datasets needs Join sources' matching: without it, the list could miss
    values). Grouping is left out, so the list may hold more values than the answer needs,
    never fewer. ValueError when the query has no such join.
    """
    tree = sqlglot.parse_one(sql, read="postgres")
    owner = {t.alias_or_name: t.name.lower() for t in tree.find_all(exp.Table)}
    reads = lambda node: {owner.get(c.table) for c in node.find_all(exp.Column)}
    joins = tree.args.get("joins") or []
    own = next((j for j in joins if j.this.name.lower() == table), None)
    if own is None:
        raise ValueError(f"{table} is not joined")
    side = mine = None
    for eq in own.find_all(exp.EQ):
        for a, b in ((eq.this, eq.expression), (eq.expression, eq.this)):
            sides = reads(b)
            # The query is written with CAST(... AS TEXT) on both sides of a memory join.
            while isinstance(a, exp.Cast):
                a = a.this
            # The memory side must be one column: the values are asked for under its name.
            if (isinstance(a, exp.Column) and reads(a) == {table} and len(sides) == 1
                    and _dataset(next(iter(sides)) or "") not in ({None} | SOURCE_PREFIXES)):
                side, mine = b, a
    if side is None:
        raise ValueError(f"no equality between {table} and a dataset table")
    dataset = _dataset(next(iter(reads(side))))
    same = lambda node: all(_dataset(t or "") == dataset for t in reads(node))
    column = mine.name
    # The query's own output columns of the side's table tell what each value is: a movie's
    # title next to its id, so that a source step searches for "Munich", not "Q152456".
    keys = {c.sql() for c in side.find_all(exp.Column)}
    context = [e for e in tree.expressions
               if not e.find(exp.AggFunc) and e.find(exp.Column) and reads(e) == reads(side)
               and {c.sql() for c in e.find_all(exp.Column)} != keys and e.alias_or_name != column]
    if (ranked := _ranked_values(tree, own, side, dataset, column, context)) is not None:
        return ranked, column
    first = tree.args["from_"].this
    query = exp.select(exp.alias_(side.copy(), column),
                       *(exp.alias_(e.unalias().copy(), e.alias_or_name) for e in context)).distinct()
    if _dataset(first.name.lower()) == dataset:
        query = query.from_(first.copy())
        for join in joins:
            if _dataset(join.this.name.lower()) == dataset and same(join):
                query = query.join(join.copy())
        where = tree.args.get("where")
        for condition in (where.this.flatten() if where and isinstance(where.this, exp.And)
                          else [where.this] if where else []):
            if same(condition) and reads(condition) <= {t.name.lower() for t in query.find_all(exp.Table)}:
                query = query.where(condition.copy())
    else:
        # The side's table is joined to another dataset's: its values alone.
        side_table = next(t for t in tree.find_all(exp.Table) if t.alias_or_name in
                          {c.table for c in side.find_all(exp.Column)})
        query = query.from_(side_table.copy())
    return query.sql(dialect="duckdb"), column


def _ranked_values(tree: exp.Select, own: exp.Join, side: exp.Expression, dataset: str,
                   column: str, context: List[exp.Expression]) -> Optional[str]:
    """For a query that keeps some groups only (LIMIT, HAVING): the query itself without the
    table `own` joins, listing the side's values of the rows it keeps (the circuit with the most
    races, not all 77). None when that table does more than add output columns (a condition,
    an order or a group reads it) or the query reads another dataset.
    shortcut: the inner join to the table is dropped too, so a kept row may be one the table has
    no row for, where the full query would have kept the next one.
    """
    if not (tree.args.get("limit") or tree.args.get("having")):
        return None
    alias = own.this.alias_or_name
    inner = tree.copy()
    inner.set("joins", [j for j in inner.args.get("joins") or [] if j.this.alias_or_name != alias])
    if any(_dataset(t.name.lower()) != dataset for t in inner.find_all(exp.Table)):
        return None
    uses = lambda node: any(c.table == alias for c in node.find_all(exp.Column))
    dropped = [e for e in inner.expressions if uses(e)]
    names = {e.alias_or_name for e in dropped}
    for key in ("where", "having", "order"):
        node = inner.args.get(key)
        if node is not None and (uses(node) or any(not c.table and c.name in names
                                                    for c in node.find_all(exp.Column))):
            return None
    if group := inner.args.get("group"):
        kept = [e for e in group.expressions if not uses(e)]
        if not {c.sql() for c in side.find_all(exp.Column)} <= {e.sql() for e in kept}:
            return None
        group.set("expressions", kept)
    inner.set("expressions", [e for e in inner.expressions if not uses(e)]
              + [exp.alias_(side.copy(), "__key")])
    return (exp.select(exp.alias_(exp.column("__key", table="q"), column),
                       *(exp.column(e.alias_or_name, table="q") for e in context)).distinct()
            .from_(inner.subquery("q")).sql(dialect="duckdb"))


def _runs_query(operator) -> bool:
    inputs = operator.properties.get("inputs", [])
    return (any(i.get("name") == SQL_INPUT for i in inputs)
            and any(i.get("type") == "array" and accepts(data_type(i) or "", TABULAR)
                    for i in inputs))


def joins_two_datasets(sql: str, schema: Dict[str, Dict[str, Any]]) -> bool:
    """Whether the query joins tables of two different datasets, which is what Join sources
    matches. A join inside one dataset goes on its own keys, exactly.

    Only the tables the query names are read (``<dataset>__<table>``): which join needs a
    mapping table, and how the query is rewritten to go through one, is Join sources' own
    (it reads the rows, the planner never does).
    """
    try:
        tree = sqlglot.parse_one(sql, read="postgres")
    except sqlglot.errors.ParseError:
        return False
    datasets = {_dataset(t.name) for t in tree.find_all(exp.Table) if t.name in schema}
    return len(datasets - {None}) > 1


def schema_info(sql: str, schema: Dict[str, Dict[str, Any]]) -> Dict[str, Dict[str, Any]]:
    """Alessandra's `schema_info` for the tables the query names: moma's column labels
    (`semantic_types`, `descriptions`), which let her matching word a join of two sides of
    one semantic type ("country name" with "country name") as an identity.

    Only labels travel, never samples or data: the operator reads the rows itself.
    """
    try:
        tables = {t.name for t in sqlglot.parse_one(sql, read="postgres").find_all(exp.Table)}
    except sqlglot.errors.ParseError:
        return {}
    return {name: {k: v for k, v in schema[name].items()
                   if k in ("columns", "semantic_types", "descriptions", "source", "description") and v}
            for name in sorted(tables & set(schema))}


def dataset_first(sql: str) -> str:
    """The query with a dataset table first, when it starts from an external source table
    inner-joined to one: ``FROM memory__l AS m JOIN relf1__circuits AS c ON c.name = m.name``
    reads the same rows as ``FROM relf1__circuits AS c JOIN memory__l AS m ON ...``, which
    `source_refusal` accepts. The model writes either, and the first was refused (every
    refusal of the 2026-12-20 benchmark). Unchanged when the swap is not that simple: an
    outer join, or an ON clause naming a third table."""
    tree = sqlglot.parse_one(sql, read="postgres")
    first, joins = tree.args.get("from_"), tree.args.get("joins") or []
    if first is None or not joins or not isinstance(first.this, exp.Table) \
            or _dataset(first.this.name) not in SOURCE_PREFIXES:
        return sql
    join, source = joins[0], first.this
    other, on = join.this, join.args.get("on")
    if (not isinstance(other, exp.Table) or _dataset(other.name) in SOURCE_PREFIXES
            or join.side or join.kind not in ("", "INNER") or on is None
            or {c.table for c in on.find_all(exp.Column)} - {source.alias_or_name, other.alias_or_name}):
        return sql
    first.set("this", other.copy())
    join.set("this", source.copy())
    return tree.sql(dialect="postgres")


def source_refusal(sql: str) -> Optional[str]:
    """Why a query must not run, as far as external source tables go, or None: it reads a
    dataset table first, and joins every source table to a dataset table (Join sources
    checks the join again), so that every answer row comes from a dataset row."""
    tree = sqlglot.parse_one(sql, read="postgres")
    sources = {t.alias_or_name for t in tree.find_all(exp.Table) if _dataset(t.name) in SOURCE_PREFIXES}
    if not sources:
        return None
    first = tree.args.get("from_")
    if first is None or first.this.alias_or_name in sources:
        return "the query reads a table from an external source first"
    for join in tree.args.get("joins") or []:
        if join.this.alias_or_name not in sources:
            continue
        if join.side in ("RIGHT", "FULL"):
            return "a table from an external source keeps rows no dataset has"
        tied = any({c.table for c in a.find_all(exp.Column)} == {join.this.alias_or_name}
                   and b.find(exp.Column) and not {c.table for c in b.find_all(exp.Column)} & sources
                   for eq in join.find_all(exp.EQ)
                   for a, b in ((eq.this, eq.expression), (eq.expression, eq.this)))
        if not tied:
            return "a table from an external source is not joined to a dataset table"
    return None


def _dataset(table: str) -> Optional[str]:
    return table.split("__", 1)[0] if "__" in table else None


def merged_schema(datasets: List[Dataset]) -> tuple[Dict[str, Dict[str, Any]], Dict[str, str]]:
    """One schema for every tabular dataset, in the shape `resolve_query` reads, and the
    dataset id of each of its tables.

    A table is ``<data node name>__<table>``: the data node's name is what the query
    operator prefixes its tables with (``relf1__circuits``, ``mathe__question``). Next
    to `columns`, the column types and the profiler's samples go into the prompt.
    """
    schema: Dict[str, Dict[str, Any]] = {}
    owners: Dict[str, str] = {}
    for dataset in datasets:
        data_nodes = [n for n in dataset.nodes if not set(TABULAR).isdisjoint(n.labels)]
        # shortcut: a dataset with several tabular data nodes would need each table
        # traced to its node; none has that yet.
        if len(data_nodes) != 1:
            continue
        prefix = str((data_nodes[0].properties or {}).get("name", "")).lower()
        if not prefix.isidentifier():
            continue
        root = next(n for n in dataset.nodes if ROOT_LABEL in n.labels)
        for table in _summarize_tables(dataset):
            name = f"{prefix}__{table_name(table.name)}"
            schema[name] = {
                "dataset": (root.properties or {}).get("name", ""),
                "columns": [c.name for c in table.columns],
                "types": {c.name: c.type for c in table.columns if c.type},
                "samples": {c.name: c.sample for c in table.columns if c.sample},
                "semantic_types": {c.name: c.semantic_type for c in table.columns if c.semantic_type},
                "descriptions": {c.name: c.description for c in table.columns if c.description},
            }
            owners[name] = str(root.id)
    return schema, owners


def table_name(name: str) -> str:
    """A table as the query operator names it: ``circuits.csv`` (a CSV file) and
    ``mathe.question`` (schema.table) are ``circuits`` and ``question``."""
    name = name.removesuffix(".csv")
    return name.rsplit(".", 1)[-1].lower()
