## Features
- Add health check 
- `/plan` returns `state`, the suggested input values keyed by operator, in the shape the DMM executes: `{operator_id: {"inputs": {name: value}}}`. `instantiation_parameters` is unchanged.
## Fix
- Dataset summaries list the columns of real datasets. Columns were read from `Table -containedIn-> Column` edges, which no stored dataset has: moma links a column to its table (`Column -source/fileObject-> Table`, and `containedIn` from the column, as of moma 2.18.0). Both directions are read now.
- AP search asks moma-management for the best APs whatever their score (`search.threshold=0`). Its default cut-off of 0.75 left most real questions with no AP at all.

## Chores
- Clean up 