## Features
- A table from the model's memory (`allow_model_knowledge`) gets its own branch in the plan when the catalogue has an AP that builds one (Ask model knowledge, an operator taking `table` and `values`): Execute SQL lists the values of the dataset side of the table's join (`values_query`: the query's joins and conditions within that dataset, without grouping, so the list may hold more values than needed but never fewer), Ask model knowledge builds one rated row per value, and Join sources takes the table in its `tables` input. The plan's graph then shows where the model's knowledge comes in, and each source is a step of its own. Without that AP, Join sources builds the table itself, as before.
- The matchmaker never offers the Ask model knowledge AP: its values come from the query strategy, and on its own it would answer from the model's memory alone.

## Changes
- Match values is renamed Join sources (operator repo LIG-DAISY-MoMa/operator-join-sources); the catalogue AP is found by its inputs, not its name, so either name works.
