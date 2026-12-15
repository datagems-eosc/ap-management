import json
from pathlib import Path

import pytest
import sqlglot
from sqlglot import exp

from ap_management.services.query_strategy import match_joins

SCHEMA = {
    "relf1__circuits": {"columns": ["circuitId", "country", "circuits_rownum"]},
    "relf1__drivers": {"columns": ["driverId", "forename", "surname"]},
    "movies__countries": {"columns": ["country_id", "name", "countries_rownum"]},
    "movies__people": {"columns": ["person_id", "name"]},
    "movies__movie_countries": {"columns": ["movie_id", "country_id"]},
}


def test_a_join_between_two_datasets_goes_through_a_mapping_by_row():
    sql, pairs = match_joins(
        "SELECT w.name, COUNT(*) FROM relf1__circuits c LEFT JOIN movies__countries w ON c.country = w.name"
        " JOIN movies__movie_countries mc ON mc.country_id = w.country_id GROUP BY w.name", SCHEMA)

    assert sql == (
        "SELECT w.name, COUNT(*) FROM relf1__circuits AS c"
        ' LEFT JOIN match_1 ON CAST(c.country AS VARCHAR) = match_1."left"'
        ' LEFT JOIN movies__countries AS w ON CAST(w."countries_rownum" AS VARCHAR) = match_1."right_key"'
        " JOIN movies__movie_countries AS mc ON mc.country_id = w.country_id GROUP BY w.name")
    [pair] = pairs
    assert pair["left"] == {"table": "relf1__circuits", "value": "country"}
    assert pair["right"] == {"table": "movies__countries", "value": "name", "key": "countries_rownum"}
    assert "c.country = w.name" in pair["definition"]


def test_an_expression_side_without_a_row_key_is_matched_by_value():
    sql, pairs = match_joins(
        "SELECT p.name FROM movies__people p JOIN relf1__drivers d"
        " ON p.name = d.forename || ' ' || d.surname", SCHEMA)

    assert sql == ("SELECT p.name FROM movies__people AS p"
                   ' JOIN match_1 ON CAST(p.name AS VARCHAR) = match_1."left"'
                   " JOIN relf1__drivers AS d ON CAST(d.forename || ' ' || d.surname AS VARCHAR)"
                   ' = match_1."right"')
    assert pairs[0]["right"] == {"table": "relf1__drivers", "value": "forename || ' ' || surname", "key": None}


@pytest.mark.parametrize("sql", [
    # One dataset: its own keys.
    "SELECT * FROM movies__countries w JOIN movies__movie_countries mc ON mc.country_id = w.country_id",
    # An equality in WHERE, unqualified columns, under an OR: kept exact.
    "SELECT * FROM relf1__circuits c, movies__countries w WHERE c.country = w.name",
    "SELECT * FROM relf1__circuits c JOIN movies__countries w ON country = name",
    "SELECT * FROM relf1__circuits c JOIN movies__countries w ON c.country = w.name OR w.name = 'x'",
])
def test_other_joins_are_left_as_written(sql):
    assert match_joins(sql, SCHEMA) == (sql, [])


LABELLED = {
    "relf1__circuits": {"columns": ["circuitId", "country", "circuits_rownum"],
                        "semantic_types": {"circuitId": "identifier", "country": "country name"},
                        "descriptions": {"country": "The country in which the circuit is located."}},
    "relf1__drivers": {"columns": ["driverId", "nationality"],
                       "semantic_types": {"nationality": "nationality"}},
    "movies__countries": {"columns": ["country_id", "name", "countries_rownum"],
                          "semantic_types": {"name": "country name"},
                          "descriptions": {"name": "The official name of the country."}},
}


def test_two_columns_of_the_same_semantic_type_are_joined_as_an_identity():
    _, [pair] = match_joins(
        "SELECT w.name FROM relf1__circuits c JOIN movies__countries w ON c.country = w.name", LABELLED)

    assert "Relationship type: identity" in pair["definition"]
    assert "Assess entity identity only" in pair["definition"]
    assert "does not require a venue name" not in pair["definition"]  # the association wording
    assert "relf1__circuits.country (The country in which the circuit is located)" in pair["definition"]
    assert pair["cardinality"] == "many_to_one"
    # Candidates are judged by their description, not only their name.
    assert "Reject a candidate whose description shows it is a different thing that happens to share the name" in pair["definition"]
    assert "select only the one that is a country name" in pair["definition"]


@pytest.mark.parametrize("sql", [
    # A nationality is not a country name: loose association, as before.
    "SELECT 1 FROM relf1__drivers d JOIN movies__countries w ON d.nationality = w.name",
    # An identifier says nothing about what it names.
    "SELECT 1 FROM relf1__circuits c JOIN movies__countries w ON c.circuitId = w.country_id",
])
def test_without_a_shared_semantic_type_the_join_stays_an_association(sql):
    _, [pair] = match_joins(sql, LABELLED)

    assert "Relationship type: association" in pair["definition"]
    assert "cardinality" not in pair


def test_a_dataset_without_labels_is_joined_as_before():
    _, [pair] = match_joins(
        "SELECT 1 FROM relf1__circuits c JOIN movies__countries w ON c.country = w.name", SCHEMA)

    assert "Relationship type: association" in pair["definition"] and "cardinality" not in pair


def test_a_quoted_identifier_is_found_in_moma_labels():
    """The query writer quotes every identifier (`c."country"`); moma knows `country`."""
    _, [pair] = match_joins(
        'SELECT 1 FROM relf1__circuits AS c LEFT JOIN movies__countries AS w ON c."country" = w."name"', LABELLED)

    assert "Relationship type: identity" in pair["definition"] and pair["cardinality"] == "many_to_one"
    assert "relf1__circuits.country (The country in which the circuit is located)" in pair["definition"]


@pytest.mark.parametrize("left, right", [
    ("CAST(c.country AS TEXT)", "CAST(w.name AS TEXT)"),
    ("LOWER(TRIM(c.country))", "LOWER(w.name)"),
])
def test_a_column_inside_casts_is_still_that_column(left, right):
    _, [pair] = match_joins(
        f"SELECT 1 FROM relf1__circuits AS c LEFT JOIN movies__countries AS w ON {left} = {right}", LABELLED)

    assert "Relationship type: identity" in pair["definition"]


PEOPLE = {
    **SCHEMA,
    "movies__people": {"columns": ["name"], "semantic_types": {"name": "person name"}},
    "relf1__drivers": {"columns": ["forename", "surname", "dob"],
                       "semantic_types": {"forename": "person name", "surname": "person name", "dob": "date"}},
}
PERSON_JOIN = "SELECT 1 FROM movies__people AS p JOIN relf1__drivers AS d ON p.name = {}"


@pytest.mark.parametrize("side", [
    "d.forename || ' ' || d.surname",
    "CONCAT(d.forename, ' ', d.surname)",
    "CAST((d.\"forename\" || ' ' || d.\"surname\") AS TEXT)",
])
def test_a_concatenation_of_columns_of_one_type_has_that_type(side):
    _, [pair] = match_joins(PERSON_JOIN.format(side), PEOPLE)

    assert "Relationship type: identity" in pair["definition"]
    assert "relf1__drivers.forename + surname" in pair["definition"]
    assert pair["cardinality"] == "many_to_one"


@pytest.mark.parametrize("side, schema", [
    # No labels at all.
    ("d.forename || ' ' || d.surname", SCHEMA),
    # Two columns of different types make no single type.
    ("d.forename || ' ' || d.dob", PEOPLE),
    # A function of the columns is not a name any more.
    ("COALESCE(d.forename, d.surname)", PEOPLE),
])
def test_a_concatenation_without_one_shared_type_stays_an_association(side, schema):
    _, [pair] = match_joins(PERSON_JOIN.format(side), schema)

    assert "Relationship type: association" in pair["definition"] and "cardinality" not in pair


# SQL the real query writer gave (two models, six cross-dataset questions, four runs each; the
# last two are the shapes seen on the GRICAD cluster) over the real labelled F1 + Wikidata schema.
# The hand-written SQL above is one tidy shape; this is what comes out in practice: quoted
# identifiers, no aliases, casts, CONCAT, `||`.
WRITER_SQL = json.loads((Path(__file__).parent / "writer_sql" / "writer_sql.json").read_text())
REAL_SCHEMA = json.loads((Path(__file__).parent / "writer_sql" / "labelled_schema.json").read_text())


def _columns(value: str) -> set[str]:
    return {c.name for c in sqlglot.parse_one(value, read="postgres").find_all(exp.Column)}


def _is_person_join(pair) -> bool:
    """drivers' forename and surname (together) against people's name."""
    sides = {(pair[k]["table"], frozenset(_columns(pair[k]["value"]))) for k in ("left", "right")}
    return sides == {("relf1__drivers", frozenset({"forename", "surname"})),
                     ("wikidata_movies__people", frozenset({"name"}))}


def _is_country_join(pair) -> bool:
    return (pair["left"]["table"], _columns(pair["left"]["value"])) in (
        ("relf1__circuits", {"country"}), ("wikidata_movies__countries", {"name"})) and (
        pair["right"]["table"], _columns(pair["right"]["value"])) in (
        ("relf1__circuits", {"country"}), ("wikidata_movies__countries", {"name"}))


@pytest.mark.parametrize("sql", WRITER_SQL)
def test_a_country_or_person_join_is_an_identity_whatever_shape_the_writer_gives_it(sql):
    _, pairs = match_joins(sql, REAL_SCHEMA)

    for pair in pairs:
        if _is_country_join(pair) or _is_person_join(pair):
            assert "Relationship type: identity" in pair["definition"], pair
            assert pair["cardinality"] == "many_to_one"
        else:
            # A nationality is not a country name.
            assert "Relationship type: association" in pair["definition"], pair
            assert "cardinality" not in pair


def test_the_recorded_sql_covers_the_joins_that_matter():
    """Not vacuous: country joins, nationality joins and concatenations are all in the list."""
    pairs = [p for sql in WRITER_SQL for p in match_joins(sql, REAL_SCHEMA)[1]]

    assert sum(_is_country_join(p) for p in pairs) >= 10
    assert sum(_is_person_join(p) for p in pairs) >= 4
    assert any("nationality" in p["left"]["value"] + p["right"]["value"] for p in pairs)
