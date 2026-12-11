## Features
- Data inputs accept moma's parent data types: an operator input typed `StructuredData` is wired to the dataset's `RelationalDatabase`, `CsvSet`, `JSONSet` or `XMLSet` node, and `UnstructuredData` to a `TextSet`, `PDFSet`, `ImageSet` or `VideoSet` node; dataset compatibility follows the same rule. One input can then serve a database or a set of CSV files. See `docs/docs/architecture.md#data-inputs`.

## Fix
- A composition that fans out (one step feeding two others, e.g. Text to SQL → Execute SQL and → Recommend next queries) is no longer saved in moma: the catalogue only describes single chains, and once saved it made every `search_aps` call, and so every plan, fail.
- `search_aps` leaves out an AP it cannot describe (not a single chain), with a warning, instead of failing the whole search.
