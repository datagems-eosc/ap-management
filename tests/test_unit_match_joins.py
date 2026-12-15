import pytest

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
