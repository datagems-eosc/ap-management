from typing import Iterable, List, Protocol, Self

from moma_management.domain.dataset import Dataset
from moma_management.domain.generated.nodes.node_schema import Node
from pydantic import BaseModel, Field

# The root node label of a Dataset graph (moma_management.domain.dataset.Dataset._root_label).
ROOT_LABEL = "sc:Dataset"

# Labels of nodes that describe a tabular structure, and of their column children.
_TABULAR_LABELS = frozenset({"Table", "CSV"})
_COLUMN_LABELS = frozenset({"Column", "ColumnTable", "ColumnCSV"})

# A dataset subgraph can carry one node per column and several statistics nodes per
# column, which is far more than an LLM needs -- or than a prompt can afford -- to
# decide whether an operator applies. Project only the shape, and cap it.
MAX_TABLES = 10
MAX_COLUMNS_PER_TABLE = 25
# A few of the values the profiler sampled, so the LLM sees what a column holds: a
# `description` of "2017 Nigerian film" is not a plot.
MAX_SAMPLES = 3
MAX_SAMPLE_CHARS = 40


class ColumnSummary(BaseModel):
    name: str
    type: str | None = None
    sample: List[str] = []
    # What the values are ("country name") and a sentence on the column: kept out of the
    # planner's prompt (`exclude`), the query strategy reads them to word its joins.
    semantic_type: str | None = Field(default=None, exclude=True)
    description: str | None = Field(default=None, exclude=True)


class TableSummary(BaseModel):
    name: str
    columns: List[ColumnSummary]


class DatasetSummary(BaseModel):
    """
    The LLM-facing projection of a Dataset graph: enough to decide which operators can
    apply to it and to bind an operator's connection/table parameters, and no more.
    """

    id: str
    name: str
    description: str = ""
    # The data-node labels present in the graph, e.g. ["RelationalDatabase", "Table"].
    # This is what determines operator compatibility (see internal/dataset_compat.py).
    kinds: List[str] = []
    keywords: List[str] = []
    encoding_formats: List[str] = []
    # Where the data lives, when the graph says so: the contentUrl of a distribution.
    access_urls: List[str] = []
    # Empty for unstructured datasets (PDF/text/image/video sets).
    tables: List[TableSummary] = []

    @classmethod
    def from_dataset(cls, ds: Dataset) -> Self:
        root = next(n for n in ds.nodes if ROOT_LABEL in n.labels)
        props = root.properties or {}

        tables = _summarize_tables(ds)

        return cls(
            id=str(root.id),
            name=props.get("name", ""),
            description=props.get("description", ""),
            kinds=list(dict.fromkeys(
                label for node in ds.nodes for label in node.labels
                if label != ROOT_LABEL
            )),
            keywords=props.get("keywords") or [],
            encoding_formats=_distinct(
                node.properties.get("encodingFormat")
                for node in ds.nodes
                if node.properties
            ),
            access_urls=_distinct(
                (node.properties or {}).get("contentUrl")
                for node in ds.nodes
                if ROOT_LABEL not in node.labels
            ),
            tables=tables[:MAX_TABLES],
        )


def _summarize_tables(ds: Dataset) -> List[TableSummary]:
    """
    Build one TableSummary per tabular node, reading its columns from the edges
    between them. MoMa runs them from the column to its table: `source/fileObject`
    in stored datasets, `containedIn` (ColumnTable -> Table) by its schema. The
    other way round is read too, as older graphs have it.
    """
    by_id = {str(n.id): n for n in ds.nodes}
    columns_of: dict[str, List[Node]] = {}
    for edge in ds.edges or []:
        ends = (by_id.get(str(edge.from_)), by_id.get(str(edge.to)))
        for column, table in (ends, ends[::-1]):
            if (column and table and not _COLUMN_LABELS.isdisjoint(column.labels)
                    and not _TABULAR_LABELS.isdisjoint(table.labels)):
                columns_of.setdefault(str(table.id), []).append(column)

    summaries: List[TableSummary] = []
    for node in ds.nodes:
        if _TABULAR_LABELS.isdisjoint(node.labels):
            continue
        columns = columns_of.get(str(node.id), [])
        summaries.append(TableSummary(
            name=(node.properties or {}).get("name", ""),
            columns=[
                ColumnSummary(
                    name=(c.properties or {}).get("name", ""),
                    type=(c.properties or {}).get("dataType"),
                    sample=_sample(c),
                    semantic_type=(c.properties or {}).get("semanticType") or None,
                    description=(c.properties or {}).get("description") or None,
                )
                for c in columns[:MAX_COLUMNS_PER_TABLE]
            ],
        ))
    return summaries


def _sample(column: Node) -> List[str]:
    """The first distinct non-empty sampled values of a column, each cut short."""
    values = (column.properties or {}).get("sample") or []
    if not isinstance(values, list):
        return []
    cut = (str(v)[:MAX_SAMPLE_CHARS] for v in values if v not in (None, ""))
    return list(dict.fromkeys(cut))[:MAX_SAMPLES]


def _distinct(values: Iterable) -> List[str]:
    """Preserve order, drop empties and duplicates."""
    return list(dict.fromkeys(str(v) for v in values if v))


class DatasetCatalog(Protocol):

    async def get(self, id: str) -> Dataset:
        """Retrieve a Dataset by its ID."""
        ...
