## Fixes
- A model-memory table gets its own branch (Execute SQL → Ask model knowledge → Join sources) when its join casts both sides, `CAST(c.name AS TEXT) = CAST(m.name AS TEXT)`, which is how the query strategy writes every such join. In v1.25.0 the cast hid the join, so plans always fell back to Join sources building the table itself.
