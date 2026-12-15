"""The query strategy: one SQL query over the caller's tabular datasets.

Used when no catalogued AP answers the question (see `Planner._resolve_steps`). The
query is written by Alessandra Cicciarelli's NL-to-SQL (`resolve_query`, from
LIG-DAISY-MoMa/ap-management-strategy-query-source-decomposition) over one schema that
merges every dataset, each table named ``<dataset>__<table>`` (her NL-to-SQL refuses
``dataset.table``). It runs in a catalogued AP whose operator takes a `sql_query` and
several datasets: Execute SQL on GRICAD. Without such an AP in the catalogue (DataGEMS),
the strategy does not apply.

The planner only reads metadata: names, types and the profiler's samples, never the data.
"""
import asyncio
from dataclasses import dataclass
from typing import Any, Dict, List, Optional

import sqlglot
import structlog
from gateway_provenance.planning.nl_to_sql import resolve_query
from moma_management.domain.analytical_pattern import AnalyticalPattern
from moma_management.domain.dataset import Dataset
from sqlglot import exp

from ap_management.internal.data_types import accepts
from ap_management.internal.graph_utils import data_type, iter_operators
from ap_management.internal.llm import LLM
from ap_management.services.ap_catalog.catalog import APCatalog
from ap_management.services.dataset_catalog.catalog import ROOT_LABEL, _summarize_tables

logger = structlog.get_logger(__name__)

# The data nodes a SQL query can read, and the input the query operator takes them on.
TABULAR = ("CsvSet", "RelationalDatabase")
SQL_INPUT = "sql_query"
# What the catalogue is searched with to find the query AP.
QUERY_AP_SEARCH = "Run a SQL query over tabular datasets"


@dataclass
class QueryPlan:
    ap_id: str
    sql: str
    # The ids of the datasets the query reads.
    dataset_ids: List[str]
    reasoning: str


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
        ap = await self._query_ap()
        if ap is None:
            logger.info("Query strategy skipped: no AP runs a SQL query over several datasets")
            return None
        try:
            sql = (await asyncio.to_thread(resolve_query, task, schema, self.llm.text))["sql"]
        except ValueError as e:
            logger.info("Query strategy found no query", reason=str(e))
            return None
        used = {t.name for t in sqlglot.parse_one(sql, read="postgres").find_all(exp.Table)}
        dataset_ids = list(dict.fromkeys(owners[t] for t in used if t in owners))
        names = {t: schema[t]["dataset"] for t in used if t in schema}
        return QueryPlan(
            ap_id=str(ap.root.id), sql=sql, dataset_ids=dataset_ids,
            reasoning="No catalogued pattern answers the question; one SQL query over "
                      + ", ".join(sorted(set(names.values()))) + " does.")

    async def _query_ap(self) -> Optional[AnalyticalPattern]:
        """The catalogued AP of one operator taking a `sql_query` and several tabular datasets."""
        # shortcut: moma's search returns its 10 best matches; once 10 saved compositions
        # rank above Execute SQL, the strategy no longer finds it (6 APs on GRICAD today).
        for ap in await self.catalog.search(QUERY_AP_SEARCH):
            operators = list(iter_operators(ap))
            inputs = operators[0].properties.get("inputs", []) if len(operators) == 1 else []
            if (any(i.get("name") == SQL_INPUT for i in inputs)
                    and any(i.get("type") == "array" and accepts(data_type(i) or "", TABULAR)
                            for i in inputs)):
                return ap
        return None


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
            }
            owners[name] = str(root.id)
    return schema, owners


def table_name(name: str) -> str:
    """A table as the query operator names it: ``circuits.csv`` (a CSV file) and
    ``mathe.question`` (schema.table) are ``circuits`` and ``question``."""
    name = name.removesuffix(".csv")
    return name.rsplit(".", 1)[-1].lower()
