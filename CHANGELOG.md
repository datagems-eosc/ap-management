## Features
- The query strategy matches values across datasets. Datasets share no keys, and they write the same thing differently ("USA" and "United States"; F1's "China" is not Wikidata's historical "China" but "People's Republic of China"). When the catalogue holds a Match values → Execute SQL AP, each join between two datasets in the query is rewritten to go through a mapping table, and the plan is that AP: Match values (an LLM step at run time) makes the tables from the `pairs` the planner writes, and Execute SQL joins through them. The right side of a join is matched by row (its `*_rownum` column), so two people with the same name stay apart. Without that AP in the catalogue, the join stays exact as before.
- The matchmaker no longer shows APs that take `pairs`: only the query strategy can fill them.

## Fixes
- The query strategy skips an AP that is not one chain (a fan-out saved in moma) instead of failing the plan.
- A task the catalogue covers in part on one dataset ("generate multiple-choice questions and explain them") goes to a magic step for the rest, as before the query strategy, instead of to a query that returns rows and drops the explanation.
