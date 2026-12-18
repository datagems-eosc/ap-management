## Changes
- A query that reads a model-memory table is used only when the catalogue can build that table as its own branch (Execute SQL → Ask model knowledge → Join sources). Join sources no longer fills such a table itself (operator-join-sources v0.11.0), so without the Ask model knowledge AP, or for a join that is not one plain column, the planner falls back to the other strategies.
- Each memory table now carries its own conditions (`predicates`, e.g. `length_km > 5`), taken from the library's `build_query_plan`; Ask model knowledge v0.2.0 words its question with them.
- Library pinned to v0.3.1: no debug prints from `build_query_plan` in the logs.

## Fixes
- The values query keeps a LEFT JOIN as written and leaves out a condition on a table it does not read (regression tests added).
