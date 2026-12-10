## Features
- Data inputs: an operator input typed with a Data label (e.g. `db: RelationalDatabase`) is bound to the matching node of the requested datasets. `/plan` adds that node, with its tables, to the AP and links it to the operator with an `input` edge without a mapping, which the AP Executor (v1.9.0) passes whole. Such inputs get no value in `state`, are not wired from a previous step, and decide dataset compatibility instead of the label guess. No matching node (no dataset given, for instance), or several, is a `422` that says so.
- A magic step takes the type of the upstream output it consumes, so it can follow an operator that returns an `object` (e.g. the MathE MCQ batch). It was always `string`, and the composer refused to chain anything else into it.
- The value suggester sees each parameter's `description`, so it picks from the values an operator lists (e.g. the MathE topics) instead of guessing from the parameter's name.
- `/plan` returns only the plan, `{ap, state}`, by default. With `verbose: true` it adds `verbose_plan`: the matchmaker's reasoning and steps (new), plus `datasets`, `used_magic_operator` and `instantiation_parameters`, which moved there from the top level. **Breaking** for callers reading those three fields.
- Add health check 
- `/plan` returns `state`, the suggested input values keyed by operator, in the shape the DMM executes: `{operator_id: {"inputs": {name: value}}}`.
## Fix
- Dataset summaries no longer read the deprecated `connectionString`.
- The `search_aps` tool takes `query`, the argument name the matchmaker prompt documents. It took `task`, so a model following the prompt had its searches rejected, and after 3 rejections the plan fell back to a single magic step.
- When the matchmaker answers without calling `search_aps` even once (Qwen does this about 1 plan in 12), it is asked once to search. Such an answer had no steps, which gave the random 404 on /plan, or a single whole-task magic step when the magic operator is allowed. (v1.12.1 only caught the no-steps case.)
- When the matchmaker answers with an AP id that `search_aps` never returned (the model sometimes makes one up, e.g. `text-to-sql-conversion`), it is asked once to correct it. This was the occasional "AP not found" on /plan.
- The matchmaker no longer sees datasets' `access_urls` (connection strings, which can hold credentials). Its reasoning is returned to the caller, in 404 messages and in `verbose_plan`.
- Calls to moma-management carry the caller's bearer token. They were anonymous, so against an authenticated moma every AP search and fetch failed with 401 and `/plan` and `/compose` could not work.
- Dataset summaries list the columns of real datasets. Columns were read from `Table -containedIn-> Column` edges, which no stored dataset has: moma links a column to its table (`Column -source/fileObject-> Table`, and `containedIn` from the column, as of moma 2.18.0). Both directions are read now.
- AP search asks moma-management for the best APs whatever their score (`search.threshold=0`). Its default cut-off of 0.75 left most real questions with no AP at all.

## Chores
- Clean up 