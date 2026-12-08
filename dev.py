"""python3 dev.py  ->  round-trip, correctness and cycles for every example program."""
import json

import core

schema = json.loads((core.EXAMPLES / "schema.json").read_text())
data = core.EXAMPLES / "data.json"
total_a = total_b = 0
failed = False

for p in sorted((core.EXAMPLES / "programs").glob("*.mini")):
    orig = p.read_text()
    a = core.run(orig, data)
    rt = core.run(core.to_text(core.parse(orig)), data)
    b = core.run(core.optimize(orig, schema), data)
    ok_rt = rt == a
    ok = core.equivalent(a, b, core.is_ordered(orig))
    failed |= not (ok_rt and ok)
    total_a += a["cycles"]
    total_b += b["cycles"] if b else 0
    after = b["cycles"] if b else "ERR"
    saved = f"{100 * (1 - b['cycles'] / a['cycles']):5.1f}%" if b else "  -  "
    print(f"{p.stem}  {a['cycles']:>8} -> {after:>8}  {saved}  "
          f"roundtrip={'ok' if ok_rt else 'FAIL'}  same={'ok' if ok else 'FAIL'}")

print(f"TOTAL  {total_a:>8} -> {total_b:>8}")
raise SystemExit(1 if failed else 0)
