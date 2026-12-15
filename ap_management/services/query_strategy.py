"""The query strategy: one SQL query over the caller's tabular datasets.

Used when no catalogued AP answers the question (see `Planner._resolve_steps`). The
query is written by Alessandra Cicciarelli's NL-to-SQL (`resolve_query`, from
LIG-DAISY-MoMa/ap-management-strategy-query-source-decomposition) over one schema that
merges every dataset, each table named ``<dataset>__<table>`` (her NL-to-SQL refuses
``dataset.table``). It runs in a catalogued AP whose operator takes a `sql_query` and
several datasets: Execute SQL on GRICAD. Without such an AP in the catalogue (DataGEMS),
the strategy does not apply.

Datasets share no keys, so a join between two of them goes through a mapping table when
the catalogue has an AP that makes one: Match values → Execute SQL. Match values pairs
the values at run time ("USA" with the row "United States"); `match_joins` rewrites the
query to join through its tables. Without that AP, the join stays exact.

The planner only reads metadata: names, types and the profiler's samples, never the data.
"""
import asyncio
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional

import sqlglot
import structlog
from gateway_provenance.matching.semantic_join_pipeline import join_match_definition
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
# The input Match values takes its pairs on.
PAIRS_INPUT = "pairs"
# What the catalogue is searched with to find the query AP.
QUERY_AP_SEARCH = "Run a SQL query over tabular datasets"


@dataclass
class QueryPlan:
    ap_id: str
    sql: str
    # The ids of the datasets the query reads.
    dataset_ids: List[str]
    reasoning: str
    # What Match values pairs, one per join between two datasets (`match_joins`).
    pairs: List[Dict[str, Any]] = field(default_factory=list)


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
        matched, pairs = match_joins(sql, schema) if matching else (sql, [])
        if pairs:
            ap, sql = matching, matched
        elif plain:
            ap = plain
        else:
            logger.info("Query strategy skipped: the query joins no two datasets", sql=sql)
            return None
        used = {t.name for t in sqlglot.parse_one(sql, read="postgres").find_all(exp.Table)}
        dataset_ids = list(dict.fromkeys(owners[t] for t in used if t in owners))
        names = {t: schema[t]["dataset"] for t in used if t in schema}
        return QueryPlan(
            ap_id=str(ap.root.id), sql=sql, dataset_ids=dataset_ids, pairs=pairs,
            reasoning="No catalogued pattern answers the question; one SQL query over "
                      + ", ".join(sorted(set(names.values())))
                      + (" does, its values matched first." if pairs else " does."))

    async def _query_aps(self) -> tuple[Optional[AnalyticalPattern], Optional[AnalyticalPattern]]:
        """The catalogued APs running a query: one operator taking a `sql_query` and several
        tabular datasets (Execute SQL), and the same after one taking `pairs` (Match values)."""
        plain = matching = None
        # shortcut: moma's search returns its 10 best matches; once 10 saved compositions
        # rank above these, the strategy no longer finds them (7 APs on GRICAD today).
        for ap in await self.catalog.search(QUERY_AP_SEARCH):
            operators = list(iter_operators(ap))
            if len(operators) == 1 and _runs_query(operators[0]):
                plain = plain or ap
            elif len(operators) == 2 and takes_pairs(ap):
                matching = matching or ap
        return plain, matching


def takes_pairs(ap: AnalyticalPattern) -> bool:
    """Match values → a query: an AP only this strategy can fill (its `pairs`)."""
    try:
        entry, terminal = find_entry_operator(ap), find_terminal_operator(ap)
    except (ValueError, IndexError):  # a fan-out, or no operator: not this AP
        return False
    return _runs_query(terminal) and any(
        i.get("name") == PAIRS_INPUT for i in entry.properties.get("inputs", []))


def _runs_query(operator) -> bool:
    inputs = operator.properties.get("inputs", [])
    return (any(i.get("name") == SQL_INPUT for i in inputs)
            and any(i.get("type") == "array" and accepts(data_type(i) or "", TABULAR)
                    for i in inputs))


def match_joins(sql: str, schema: Dict[str, Dict[str, Any]]) -> tuple[str, List[Dict[str, Any]]]:
    """The query with each join between two datasets routed through a mapping table, and
    the pairs Match values makes those tables from.

    ``a JOIN b ON a.x = b.y``, a and b of different datasets, becomes
    ``a JOIN match_1 ON CAST(a.x AS VARCHAR) = match_1."left"
    JOIN b ON CAST(b.<key> AS VARCHAR) = match_1."right_key"``, <key> being b's row number
    column (``*_rownum``): rows, not values, so that two people of the same name stay apart.
    Without one, ``CAST(b.y AS VARCHAR) = match_1."right"``. A side may be any expression
    over one table (``d.forename || ' ' || d.surname``). Other shapes (an equality in
    WHERE, unqualified columns, under an OR) keep their exact join.
    """
    tree = sqlglot.parse_one(sql, read="postgres")
    joins = tree.args.get("joins") or []
    source = tree.args.get("from_")
    if not isinstance(tree, exp.Select) or source is None or not isinstance(source.this, exp.Table):
        return sql, []
    tables = {t.alias_or_name: t for t in [source.this, *(j.this for j in joins)]
              if isinstance(t, exp.Table)}
    in_scope = {source.this.alias_or_name}
    rewritten, pairs = [], []
    for join in joins:
        right = join.this.alias_or_name if isinstance(join.this, exp.Table) else None
        for eq in list(join.args["on"].find_all(exp.EQ)) if join.args.get("on") else []:
            owners = [_owner(side) for side in (eq.this, eq.expression)]
            if right is None or right not in owners or eq.find_ancestor(exp.Or):
                continue
            r_side, l_side = (eq.this, eq.expression) if owners[0] == right else (eq.expression, eq.this)
            left = _owner(l_side)
            if left not in in_scope or left not in tables or _dataset(tables[left].name) in (
                    None, _dataset(tables[right].name)):
                continue
            name = f"match_{len(pairs) + 1}"
            info = identity_info(schema, tables[left].name, _unqualified(l_side),
                                 tables[right].name, _unqualified(r_side))
            keys = [c for c in schema.get(tables[right].name, {}).get("columns", [])
                    if c.lower().endswith("_rownum")]
            key = keys[0] if len(keys) == 1 else None
            pairs.append({
                "name": name,
                "left": {"table": tables[left].name, "value": _unqualified(l_side)},
                "right": {"table": tables[right].name, "value": _unqualified(r_side), "key": key},
                "definition": join_match_definition(tables[left], tables[right], exp.EQ(
                    this=exp.column(_unqualified(l_side), table=left),
                    expression=exp.column(_unqualified(r_side), table=right)), info),
                # Identity: a value naming several rows is ambiguous, reported rather than
                # joined. Two values may name one row (two spellings of a country).
                **({"cardinality": "many_to_one"} if info else {}),
            })
            rewritten.append(exp.Join(
                this=exp.to_table(name), side=join.args.get("side"),
                on=exp.EQ(this=exp.cast(l_side.copy(), "VARCHAR"),
                          expression=_column(name, "left"))))
            eq.replace(exp.EQ(
                this=exp.cast(_column(right, key) if key else r_side.copy(),
                              "VARCHAR"),
                expression=_column(name, "right_key" if key else "right")))
        rewritten.append(join)
        in_scope.add(right)
    if not pairs:
        return sql, []
    tree.set("joins", rewritten)
    return tree.sql(dialect="postgres"), pairs


def identity_info(schema: Dict[str, Dict[str, Any]], left: str, left_value: str,
                  right: str, right_value: str) -> Optional[Dict[str, Any]]:
    """Alessandra's `schema_info` for a join of two sides of the same semantic type
    ("country name" with "country name"): the edge is an identity, not an association.

    Only moma's labels decide it. Without them, or with two different types, or for an
    identifier (a number says nothing about what it names), the join keeps the generic
    association wording. A side made of several columns (`forename || ' ' || surname`) has
    a type when all its columns share one.
    """
    def label(table: str, value: str, kind: str) -> Optional[str]:
        columns = _column_names(value)
        found = {k.lower(): v for k, v in schema.get(table, {}).get(kind, {}).items()}
        labels = [found.get(c.lower()) for c in columns or []]
        if not labels or None in labels or (kind == "semantic_types" and len(set(labels)) > 1):
            return None
        return "; ".join(dict.fromkeys(labels)).rstrip(".")

    kind = label(left, left_value, "semantic_types")
    if not kind or kind != label(right, right_value, "semantic_types") or kind == "identifier":
        return None
    sides = [f"{table}.{' + '.join(_column_names(value))}" + (f" ({label(table, value, 'descriptions')})"
                                                              if label(table, value, "descriptions") else "")
             for table, value in ((left, left_value), (right, right_value))]
    return {left: {"relationship_descriptions": {left_value: {
        "target": f"{right}.{right_value}", "kind": "identity",
        "description": (
            f"Determine which {right} record names the same {kind} as each {left} record: "
            f"{sides[0]} against {sides[1]}. Every candidate carries a description. Reject a "
            f"candidate whose description shows it is a different thing with the same name (a "
            f"region, a historical state, a constituency, an event), and when several candidates "
            f"share the name select only the one that is a {kind}, using dates, places and "
            f"occupations to tell records apart. The same {kind} may be written as its official "
            "name or a common short name: accept that variant.")}}}}


def _column_names(value: str) -> Optional[List[str]]:
    """The columns a join side is made of, bare: moma knows `country`, the query writer
    writes `"country"`, `CAST(country AS TEXT)` or `forename || ' ' || surname`.
    None for anything else (a function of several columns, a subquery)."""
    try:
        node = sqlglot.parse_one(value, read="postgres")
    except sqlglot.errors.ParseError:
        return None
    while isinstance(node, (exp.Cast, exp.Lower, exp.Upper, exp.Trim, exp.Paren)):
        node = node.this
    if isinstance(node, exp.Column):
        return [node.name]
    if isinstance(node, (exp.DPipe, exp.Concat)):
        parts = list(node.find_all(exp.Column, bfs=False))
        others = [n for n in node.walk() if isinstance(n, (exp.Func, exp.Subquery, exp.Select)) and not isinstance(n, (exp.Concat, exp.Cast, exp.Lower, exp.Upper, exp.Trim))]
        return [c.name for c in parts] if parts and not others else None
    return None


def _column(table: str, column: str) -> exp.Column:
    """`match_1."left"`: quoted, `left` and `right` being keywords (and `Id` mixed case)."""
    return exp.Column(this=exp.to_identifier(column, quoted=True), table=exp.to_identifier(table))


def _owner(side: exp.Expression) -> Optional[str]:
    """The one table alias every column of `side` is qualified with, or None."""
    owners = {c.table for c in side.find_all(exp.Column)}
    return owners.pop() if len(owners) == 1 and "" not in owners else None


def _dataset(table: str) -> Optional[str]:
    return table.split("__", 1)[0] if "__" in table else None


def _unqualified(side: exp.Expression) -> str:
    side = side.copy()
    for column in side.find_all(exp.Column):
        column.set("table", None)
    return side.sql(dialect="postgres")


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
