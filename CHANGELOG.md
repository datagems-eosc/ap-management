## Features
- The planner sees a few sampled values of each column (at most 3, cut to 40 characters) when the dataset was profiled. It can then tell what a column really holds: a `movies.description` of "2017 Nigerian film" is not a plot, so a plot summary is refused instead of being answered from the LLM's memory.

## Fixes
- A step that reads nothing from the steps before it is refused (`422`), even when the composer ordered it after them with a `follows` edge. The plan would otherwise end in two separate answers, one of which got lost (e.g. "make MCQs on derivatives, and find websites to study").
