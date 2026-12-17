"""The query strategy: one SQL query over the caller's tabular datasets.

Used when no catalogued AP answers the question (see `Planner._resolve_steps`). The
query is written by Alessandra Cicciarelli's NL-to-SQL (`resolve_query`, from
LIG-DAISY-MoMa/ap-management-strategy-query-source-decomposition) over one schema that
merges every dataset, each table named ``<dataset>__<table>`` (her NL-to-SQL refuses
``dataset.table``). It runs in a catalogued AP whose operator takes a `sql_query` and
several datasets: Execute SQL on GRICAD. Without such an AP in the catalogue (DataGEMS),
the strategy does not apply.

Datasets share no keys, so a join between two of them goes through a mapping table when
the catalogue has an AP that makes one: Match values → Execute SQL. Match values pairs the
values at run time ("USA" with the row "United States"), rewrites the query to join through
its mapping tables and hands the result on. The planner only decides that the query needs
it (`joins_two_datasets`) and passes moma's column labels (`schema_info`). Without that AP
in the catalogue, the join stays exact.

The planner only reads metadata: names, types and the profiler's samples, never the data.
"""
import asyncio
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional

import sqlglot
import structlog
from gateway_provenance.planning.nl_to_sql import resolve_query
from moma_management.domain.analytical_pattern import AnalyticalPattern
from moma_management.domain.dataset import Dataset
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
# The input Match values takes moma's column labels on.
SCHEMA_INPUT = "schema_info"
# What the catalogue is searched with to find the query AP.
QUERY_AP_SEARCH = "Run a SQL query over tabular datasets"


@dataclass
class QueryPlan:
    ap_id: str
    sql: str
    # The ids of the datasets the query reads.
    dataset_ids: List[str]
    reasoning: str
    # moma's column labels for the query's tables, for Match values (empty without it).
    schema_info: Dict[str, Dict[str, Any]] = field(default_factory=dict)
    # Whether the plan is the matching AP: the query joins two datasets.
    matching: bool = False


class QueryStrategy:
    def __init__(self, llm: LLM, catalog: APCatalog):
        self.llm = llm
        self.catalog = catalog

    async def plan(self, task: str, datasets: List[Dataset]) -> Optional[QueryPlan]:
        """The query answering the task and the AP to run it in, or None when the
        datasets have no tables, the catalogue has no such AP, or no query answers it."""
        schema, owners = merged_schema(datasets)
        if not schema:
            return None
        plain, matching = await self._query_aps()
        if plain is None and matching is None:
            logger.info("Query strategy skipped: no AP runs a SQL query over several datasets")
            return None
        try:
            sql = (await asyncio.to_thread(resolve_query, task, schema, self.llm.text))["sql"]
        except ValueError as e:
            logger.info("Query strategy found no query", reason=str(e))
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
        return QueryPlan(
            ap_id=str(ap.root.id), sql=sql, dataset_ids=dataset_ids, matching=matched,
            schema_info=schema_info(sql, schema) if matched else {},
            reasoning="No catalogued pattern answers the question; one SQL query over "
                      + ", ".join(sorted(set(names.values())))
                      + (" does, its values matched first." if matched else " does."))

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
    """An AP whose first step is Match values: it takes the query the strategy writes and
    moma's column labels, matches the values and rewrites the query itself, so only this
    strategy can fill it (the matchmaker never offers it)."""
    try:
        entry, terminal = find_entry_operator(ap), find_terminal_operator(ap)
    except (ValueError, IndexError):  # a fan-out, or no operator: not this AP
        return False
    inputs = entry.properties.get("inputs", [])
    return (entry is not terminal and _runs_query(entry)
            and any(i.get("name") == SCHEMA_INPUT for i in inputs))


def _runs_query(operator) -> bool:
    inputs = operator.properties.get("inputs", [])
    return (any(i.get("name") == SQL_INPUT for i in inputs)
            and any(i.get("type") == "array" and accepts(data_type(i) or "", TABULAR)
                    for i in inputs))


def joins_two_datasets(sql: str, schema: Dict[str, Dict[str, Any]]) -> bool:
    """Whether the query joins tables of two different datasets, which is what Match values
    matches. A join inside one dataset goes on its own keys, exactly.

    Only the tables the query names are read (``<dataset>__<table>``): which join needs a
    mapping table, and how the query is rewritten to go through one, is Match values' own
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
                   if k in ("columns", "semantic_types", "descriptions") and v}
            for name in sorted(tables & set(schema))}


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
