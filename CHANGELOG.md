## Changes
- Web tables (`web__<name>`) behind `allow_web_search`, with the same rules as model-memory tables (dataset table first, joined to a dataset table, no RIGHT/FULL join). Each gets its own branch: Execute SQL (at most 10 values) → Ask the web (operator-ask-the-web v0.1.1, one web search per value, each row citing its page in `__source`) → Join sources (v0.11.1). With both flags the planner chooses per table: stable facts from memory, facts that change or need a citation from the web. Without the Ask the web AP the query is not used.
- With `allow_web_search`, a catalogue plan with a Web Search step no longer wins outright: the query strategy is asked too, and its plan wins when its query reads a web table. A catalogued AP that covers only part of a one-dataset question no longer skips the query strategy (as with `allow_model_knowledge`).
- The values a memory or web table is asked for carry the query's own columns of their table as context (a movie's title next to its Wikidata id).

## Fixes
- For a query that keeps some groups only (LIMIT, HAVING), the values a memory or web table is asked for are those of the rows the query keeps (the circuit with the most races, not all 77), when the table only adds output columns.
