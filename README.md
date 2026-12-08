# MiniVM optimizer and evaluator

An optimizer that rewrites MiniVM programs so they return the same results in
fewer cycles, and an evaluator that checks whether an optimizer is correct.

**Current result:** 13.2% fewer cycles across the 8 example programs
(60,363 → 52,410), all with identical results. So far this comes from
dead-code elimination alone.

## Structure

```
optimize        ./optimize PROGRAM.mini SCHEMA.json → prints the optimized program
evaluate        ./evaluate OPTIMIZER → exit 0 if no defects found, non-zero otherwise
core.py         all logic: parser, optimizer passes, VM runner, result comparison
main.py         local dev harness: checks and benchmarks every example (table output)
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
```

`main.py` prints, for each example:

- **Cycles before and after.**
- **`roundtrip_ok`:** parsing and re-printing the program yields identical result. If it fails, the parser or printer is broken, and any rewrite built on them can't be trusted.
- **`same`:** the optimized program gives the same results under the task's
  rules. Row order is ignored unless the program uses `SORT` or `TOPK`, and
  numbers may differ by up to 1e-6 relative.

It exits non-zero if any check fails.

## Next steps

- Would be always good to have more test data to cover potentially more cases, but in the abscence of it I intend to see what more can be optimized.