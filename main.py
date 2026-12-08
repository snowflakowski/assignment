"""Local development harness: check and benchmark the optimizer on every example.

Run:   .venv/bin/python main.py          (needs pandas; ./optimize and ./evaluate don't)

For each program in examples/programs/ it runs three versions on examples/data.json
through bin/minivm:

    original   the program as given
    roundtrip  the program after core.parse() then core.to_text(), with no passes.
               Must give exactly the same result (rows AND cycles) as the original.
               If not, the parser or printer is broken, and every pass built on it
               is suspect.
    optimized  the output of core.optimize()

and reports, per program:

    roundtrip_ok  roundtrip result == original result (exact match, cycles included)
    same          core.equivalent(original, optimized) under the task's rules:
                  same rows; order ignored unless the program uses SORT/TOPK;
                  numbers within 1e-6 relative. This is the correctness check.
    cycles_*      cycles before / after, and the % saved

The results are collected into a pandas DataFrame printed at the end, with a TOTAL
row. Exits non-zero if any program fails roundtrip_ok or same, so it can gate commits.

This checks only the one sample data set. ./evaluate is the stronger test once
core.datasets() generates random data.
"""
import json

import pandas as pd

import core

schema = json.loads((core.EXAMPLES / "schema.json").read_text())
data = core.EXAMPLES / "data.json"

rows = []
for p in sorted((core.EXAMPLES / "programs").glob("*.mini")):
    orig = p.read_text()
    a = core.run(orig, data)
    rt = core.run(core.to_text(core.parse(orig)), data)
    b = core.run(core.optimize(orig, schema), data)
    rows.append({
        "program": p.stem,
        "cycles_before": a["cycles"] if a else None,
        "cycles_after": b["cycles"] if b else None,
        "roundtrip_ok": rt == a,
        "same": core.equivalent(a, b, core.is_ordered(orig)),
    })

df = pd.DataFrame(rows).set_index("program")
df.loc["TOTAL"] = [df.cycles_before.sum(), df.cycles_after.sum(),
                   df.roundtrip_ok.all(), df.same.all()]
df["saved_%"] = (100 * (1 - df.cycles_after / df.cycles_before)).round(1)

print(df.to_string())
raise SystemExit(0 if df.loc["TOTAL", "roundtrip_ok"] and df.loc["TOTAL", "same"] else 1)
