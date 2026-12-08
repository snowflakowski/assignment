# MiniVM optimizer and evaluator

An optimizer that rewrites MiniVM programs so they return the same results in
fewer cycles, and an evaluator that checks whether an optimizer is correct.

**Current result:** 20.4% fewer cycles across the 8 example programs
(60,363 → 48,039), all with identical results. The optimizer runs, in order:
dead-code removal → unique register names → merging `GATHER` chains → filtering
before `SORT` → dead-code removal again.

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

## Profiling findings

`report.py` measures each instruction's cost by running the program cut off
after that instruction and taking the difference in cycles from the previous
cut. The per-instruction costs add up exactly to each program's reported total,
so the breakdown is accurate. The numbers are for `examples/data.json`.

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
5. **Dead code is already removed:** that is the 13.2% saved so far.

## Next steps

- Would be always good to have more test data to cover potentially more cases, but in the abscence of it I intend to see what more can be optimized.