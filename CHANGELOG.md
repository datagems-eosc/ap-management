## Features
- Saved compositions: with `SAVE_GENERATED_APS_IN_MOMA=true`, `/plan` saves a new composition of two or more catalogued APs in moma-management, under a fixed id derived from its steps and their operator versions, named after its steps (`Text to SQL → Execute SQL`) and with new ids for its operators. The same chain planned again reuses it. Plans with a magic step and `/compose` results are not saved; a failed save is logged and the plan is returned anyway. Off by default: ap-management then never writes to moma. See the README's "Saved compositions".

## Fix
- The local AP catalog hands out copies: the composer edits the AP it is given, which changed the catalog's own copy for the next plan.
