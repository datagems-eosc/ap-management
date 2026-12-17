"""What the query strategy decides about value matching: whether a query needs it, and the
column labels it hands Match values. The matching itself (which join goes through a mapping
table, how the query is rewritten) belongs to the operator, which reads the rows."""
import json
from pathlib import Path

import pytest

from ap_management.services.query_strategy import joins_two_datasets, schema_info

SCHEMA = {
    "relf1__circuits": {"columns": ["circuitId", "country", "circuits_rownum"],
                        "semantic_types": {"circuitId": "identifier", "country": "country name"},
                        "descriptions": {"country": "The country in which the circuit is located."},
                        "samples": {"country": ["UK", "Brazil"]},
                        "dataset": "F1"},
    "relf1__drivers": {"columns": ["driverId", "forename", "surname"], "dataset": "F1"},
    "movies__countries": {"columns": ["country_id", "name", "countries_rownum"],
                          "semantic_types": {"name": "country name"},
                          "dataset": "Wikidata movies"},
    "movies__movie_countries": {"columns": ["movie_id", "country_id"], "dataset": "Wikidata movies"},
}


@pytest.mark.parametrize("sql", [
    "SELECT w.name FROM relf1__circuits c JOIN movies__countries w ON c.country = w.name",
    # Through a third table of one of the two datasets.
    "SELECT 1 FROM relf1__circuits c JOIN movies__countries w ON c.country = w.name"
    " JOIN movies__movie_countries mc ON mc.country_id = w.country_id",
    # Not a join: the datasets still both have to be read, and matched.
    "SELECT 1 FROM relf1__circuits c, movies__countries w WHERE c.country = w.name",
])
def test_a_query_over_two_datasets_needs_the_values_matched(sql):
    assert joins_two_datasets(sql, SCHEMA)


@pytest.mark.parametrize("sql", [
    # One dataset: its own keys join it exactly.
    "SELECT * FROM movies__countries w JOIN movies__movie_countries mc ON mc.country_id = w.country_id",
    "SELECT * FROM relf1__circuits",
    # A table of no dataset (a mapping table, a CTE) is not a second one.
    "SELECT * FROM relf1__circuits c JOIN other t ON c.country = t.name",
])
def test_a_query_over_one_dataset_does_not(sql):
    assert not joins_two_datasets(sql, SCHEMA)


def test_unparsable_sql_is_not_matched():
    assert not joins_two_datasets("not sql at all FROM FROM", SCHEMA)


def test_the_operator_gets_momas_labels_for_the_tables_the_query_names():
    """Her `schema_info`: the labels that make a join of two sides of one semantic type an
    identity. Only labels, never the profiler's samples or any data."""
    info = schema_info(
        "SELECT w.name FROM relf1__circuits c JOIN movies__countries w ON c.country = w.name", SCHEMA)

    assert set(info) == {"relf1__circuits", "movies__countries"}
    assert info["relf1__circuits"]["semantic_types"]["country"] == "country name"
    assert info["relf1__circuits"]["descriptions"]["country"].startswith("The country")
    assert info["relf1__circuits"]["columns"] == ["circuitId", "country", "circuits_rownum"]
    assert "samples" not in info["relf1__circuits"] and "dataset" not in info["relf1__circuits"]
    # Nothing to say about a table without labels, beyond its columns.
    assert set(info["movies__countries"]) == {"columns", "semantic_types"}


def test_a_table_the_query_does_not_name_is_left_out():
    info = schema_info("SELECT * FROM relf1__circuits", SCHEMA)

    assert set(info) == {"relf1__circuits"}


# The SQL the real query writer gave (two models, six cross-dataset questions, four runs each)
# over the real labelled F1 + Wikidata schema: quoted identifiers, no aliases, casts, CONCAT.
WRITER_SQL = json.loads((Path(__file__).parent / "writer_sql" / "writer_sql.json").read_text())
REAL_SCHEMA = json.loads((Path(__file__).parent / "writer_sql" / "labelled_schema.json").read_text())


@pytest.mark.parametrize("sql", WRITER_SQL)
def test_every_recorded_cross_dataset_query_is_matched_and_labelled(sql):
    assert joins_two_datasets(sql, REAL_SCHEMA)
    info = schema_info(sql, REAL_SCHEMA)
    assert len({t.split("__", 1)[0] for t in info}) > 1
    # The labels that decide identity travel for the tables of both datasets.
    assert any(t["semantic_types"].get("country") or t["semantic_types"].get("name")
               for t in info.values() if t.get("semantic_types"))
