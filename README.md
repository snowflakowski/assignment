# MiniVM optimizer and evaluator

An optimizer that rewrites MiniVM programs so they return the same results in
fewer cycles, and an evaluator that checks whether an optimizer is correct.

**Current result:** 35.0% fewer cycles across the 8 example programs
(60,363 → 39,254), all with identical results. It was also checked on 60 random
variants of the sample data (rows removed, NULLs added): 660 runs, no differences.
See [Optimizer passes](#optimizer-passes).

## Structure

```
optimize        ./optimize PROGRAM.mini SCHEMA.json → prints the optimized program
evaluate        ./evaluate OPTIMIZER → exit 0 if no defects found, non-zero otherwise
core.py         all logic: parser, optimizer passes, VM runner, result comparison
main.py         local dev harness: checks and benchmarks every example (table output)
report.py       readable cost report: where each program's cycles go, plus optimization hints
examples/       sample programs, data, schema and expected results
docs/           MiniVM language, instruction and cycle-cost reference
prompt_history/ AI session logs
bin/            MiniVM interpreter binaries (not in git, see below)
```

`optimize` and `evaluate` are shell wrappers around `core.py`. New rewrites are
added as functions in `core.py` and registered in `PIPELINE`.

## Dependencies

- **Python 3.9+.** `optimize` and `evaluate` use only the standard library.
- **The `bin/` folder with the MiniVM interpreter.** It isn't pushed to this
  repo, because binaries mustn't be submitted. Copy it from the take-home bundle
  into the repo root so that `bin/minivm` exists. To use an interpreter somewhere
  else, set `MINIVM=/path/to/minivm`.
- **pandas**, only for `main.py`:
  ```sh
  python3 -m venv .venv && .venv/bin/pip install pandas
  ```

## How to run

```sh
# Optimize one program
./optimize examples/programs/q0001.mini examples/schema.json

# Run a program (original or optimized) on the sample data
bin/minivm examples/programs/q0001.mini examples/data.json

# Check correctness and cycles on all examples
.venv/bin/python main.py

# Test an optimizer for defects (here: our own)
./evaluate ./optimize; echo $?

# See where each program's cycles go, with optimization hints
python3 report.py            # or: python3 report.py q0001 --top 15
```

`main.py` prints, for each example:

- **Cycles before and after.**
- **`roundtrip_ok`:** parsing and re-printing the program yields identical result. If it fails, the parser or printer is broken, and any rewrite built on them can't be trusted.
- **`same`:** the optimized program gives the same results under the task's
  rules. Row order is ignored unless the program uses `SORT` or `TOPK`, and
  numbers may differ by up to 1e-6 relative.

It exits non-zero if any check fails.

## Optimizer passes

Each pass is a function `(program, schema) -> program` in `core.py`, listed in
`PIPELINE`. `optimize()` runs the whole chain repeatedly until the program stops
changing, or for at most 0.8 s (the limit is 1 s). On any internal error
`./optimize` prints the original program unchanged, which is always correct.

| # | Pass | What it does | Why it's safe |
|---|---|---|---|
| 1 | `dead_code_elim` | Removes instructions whose results never reach `OUT`. Runs first, so later passes only see live code, and last, to drop what they leave unused. | Removed code can't affect the output. If it would have errored, the original program fails anyway, and then any output is allowed. |
| 2 | `ssa_rename` | Gives every write its own register name (programs reuse names, e.g. `GATHER x, x, i`). | Only names change. It lets later passes move instructions without picking up the wrong version of a register. |
| 3 | `common_subexpr` | Computes identical instructions once, e.g. a column loaded twice or the same `RTRIM`/`UPPER` written twice. | With unique names, the same opcode and operands give the same values. |
| 4 | `compose_gathers` | Combines filters: instead of copying every column after each filter, sort or join, builds the combined row positions once and copies each column once. | `GATHER(GATHER(x, j), i)` equals `GATHER(x, GATHER(j, i))`. Only done when it saves cycles. |
| 5 | `filter_before_sort` | Moves a filter ahead of a `SORT`, so only the passing rows are sorted. | `SORT` is stable, so sorting the passing rows gives the same order as sorting all and then filtering. The condition runs on exactly the same rows. |
| 6 | `filter_before_join` | Moves a filter on one side of a join ahead of the join. | The join keeps pairs in left-then-right order, so the same pairs come out in the same order. The condition now also runs on rows without a match, so it's only moved if every instruction in it provably can't fail (types from the schema; no arithmetic). It's also only moved when the stats say it removes rows. |
| 7 | `compute_after_filter` | Moves row-by-row work (text, dates, arithmetic) after the filters, so it runs only on rows that reach the output. For example, a label built with `NVL`/`CAT`/`LEFT` for 86 rows is now built for the 4 output rows. | Each row's result depends only on that row, so computing then copying equals copying then computing. It runs on fewer rows, so it can't add errors. Only done when the row estimates say it's cheaper. |

Cycles per example (`main.py`):

| Program | Before | After | Saved |
|---|---|---|---|
| q0001 | 13,766 | 5,003 | 63.7% |
| q0002 | 3,617 | 3,496 | 3.3% |
| q0003 | 8,562 | 7,842 | 8.4% |
| q0004 | 18,442 | 10,504 | 43.0% |
| q0005 | 5,518 | 4,363 | 20.9% |
| q0006 | 6,338 | 6,134 | 3.2% |
| q0007 | 2,596 | 663 | 74.5% |
| q0008 | 1,524 | 1,249 | 18.0% |
| **Total** | **60,363** | **39,254** | **35.0%** |

How the total got there: dead-code removal alone gave 13.2%. Adding
`compose_gathers` and `filter_before_sort` gave 20.4%, and
`compute_after_filter` gave 35.0%. `filter_before_join` doesn't fire on these
examples. Their filters either sit before the joins already, use both sides of
a join, or keep every row. It was tested on hand-written programs where it
moves a filter on the left and right sides, and where it must not move one
that divides.

## Profiling findings

`report.py` measures each instruction's cost by running the program cut off
after that instruction and taking the difference in cycles from the previous
cut. The per-instruction costs add up exactly to each program's reported total,
so the breakdown is accurate. The numbers are for `examples/data.json`. Example from an earlier run: 

![Where the cycles go across all example programs](images/profiling.png)

Across the 8 examples (60,363 cycles before optimization):

| Category | Cycles | Share |
|---|---|---|
| text (`CAT`, `LEFT`, `UPPER`, `RTRIM`, `NVL`, ...) | 17,496 | 29.0% |
| copying rows (`GATHER`, ...) | 14,318 | 23.7% |
| joining (`HJOIN`, `NLJOIN`) | 9,386 | 15.5% |
| grouping (`GROUP`, `GSUM`, ...) | 7,747 | 12.8% |
| filtering (comparisons, `IDX`) | 4,163 | 6.9% |
| reading tables (`LOAD`) | 3,579 | 5.9% |
| sorting (`SORT`, `TOPK`) | 3,020 | 5.0% |
| dates, arithmetic, output | 654 | 1.1% |

What this shows:

1. **Most work is done on rows that are later thrown away.** Expensive
   instructions often run on far more rows than reach the output. In `q0001`,
   two `CAT`s and a `LEFT` build a label on 86 rows and cost about half the
   program, but only 4 rows are output. The same happens with joins and sorts
   in `q0002`, `q0003`, `q0005` and `q0006`.
2. **Text is the most expensive category.** String instructions pay per byte
   as well as per row, so running them on fewer rows saves the most.
3. **Copying rows is the second biggest cost.** Programs `GATHER` every column
   after every filter, join and sort, including columns that are dropped later.
4. **Some filters keep every row,** for example `q0001` #74 (a "sanity check
   from the old loader") and `q0006` #7. If a schema constraint guarantees the
   condition, the filter and its copies can go. That needs a proof from the
   constraints, not just the sample data.
5. **Dead code removal alone saved 13.2%;** the passes above built on that.

## Final words

- Would be always good to have more test data to cover potentially more cases to test robustness of this solution and also potentially discovred more relationships that could be optimized. In the abscence of it and having optimized by 35% I will call it a day.