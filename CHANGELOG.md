## Features
- The planner tries strategies in order and keeps the first that covers the whole task: catalogued APs alone, then, only if that leaves part of the task uncovered and `allow_magic_operator` is set, the same with the magic operator. Answers read from data now come before steps the LLM performs (before, magic was offered in the single pass). A question that needs magic costs one more matchmaker call.
- `verbose_plan.strategy` says which pass produced the plan: `catalogue` or `catalogue_with_magic`. The strategy is chosen by the planner, never by the caller.
