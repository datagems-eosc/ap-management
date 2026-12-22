## Changes
- Planning is steadier: every LLM call asks for temperature 0, so the same question gets the same plan (measured on GRICAD: 47/51 benchmark answers right over 3 passes, against 41/51 on v1.27.0, with one plan shape per question). Qwen (`moma-default`) then repeats itself exactly; GPT-5.6 Luna ignores it, so its SQL text still varies. A model that refuses the parameter (gpt-5) gets none.
- With `allow_model_knowledge` or `allow_web_search`, a catalogue plan on one dataset no longer wins outright: the query strategy is asked too, and its plan wins when its query reads a memory or web table ("which team was founded earliest" answered from F1 alone, without the years).
- A plan that only searches the web, reading none of the selected datasets, is refused (404) instead of answering from web snippets ("Who won the 1998 World Cup?" on F1), also when the magic operator is allowed. Without selected datasets, Web Search alone still answers.

## Fixes
- A query starting from a memory or web table inner-joined to a dataset table is turned to start from the dataset table, which reads the same rows, instead of being refused (every refusal of the 2026-12-20 benchmark).
