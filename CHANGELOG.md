## Changes
- Web tables (`web__<name>`) behind `allow_web_search`, with the same rules as model-memory tables (dataset table first, joined to a dataset table, no RIGHT/FULL join). Each gets its own branch: Execute SQL (at most 10 values) → Ask the web (operator-ask-the-web v0.1.0, one web search per value, each row citing its page in `__source`) → Join sources. With both flags the planner chooses per table: stable facts from memory, facts that change or need a citation from the web. Without the Ask the web AP the query is not used.
- With `allow_web_search`, a catalogued AP that covers only part of a one-dataset question no longer skips the query strategy (as with `allow_model_knowledge`), so the rest can come from the web.
- A query that reads a model-memory table is used only when the catalogue can build that table as its own branch (Execute SQL → Ask model knowledge → Join sources). Join sources no longer fills such a table itself (operator-join-sources v0.11.0), so without the Ask model knowledge AP, or for a join that is not one plain column, the planner falls back to the other strategies.
- Each memory table now carries its own conditions (`predicates`, e.g. `length_km > 5`), taken from the library's `build_query_plan`; Ask model knowledge v0.2.0 words its question with them.
- Library pinned to v0.3.1: no debug prints from `build_query_plan` in the logs.

## Fixes
- For a query that keeps some groups only (LIMIT, HAVING), the values a memory or web table is asked for are those of the rows the query keeps (the circuit with the most races, not all 77), when the table only adds output columns.
- The values query keeps a LEFT JOIN as written and leaves out a condition on a table it does not read (regression tests added).
