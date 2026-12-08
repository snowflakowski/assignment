"""Human-readable cost report: where do a program's cycles go, and what could be optimized next?

Run:   python3 report.py                 all example programs
       python3 report.py q0001 q0004     only these
       python3 report.py --top 15        show more lines per program

How it measures: minivm only reports a total, so for each instruction k the program is
cut after k and ended with OUT of the register k just wrote. The cycles of that run
minus the previous one are instruction k's cost, and its row count is how many rows k
produced. Programs are run on examples/data.json, so the numbers describe that data only.

Per program it prints:
  - the most expensive instructions, with rows produced, cycles, share and a bar;
    lines the current optimizer removes are marked "removed"
  - where the cycles go, by plain-language category (sorting, joining, copying, ...)
  - hints: patterns worth a look, e.g. a filter that keeps every row, or a filter
    that runs after an expensive sort or join
Ends with a summary over all programs. Standard library only.
"""
from __future__ import annotations

import json
import sys
from concurrent.futures import ThreadPoolExecutor

import core

GROUP_SET_OPS = {"GROUP", "GALL"}  # their result is a group set, which OUT can't print
FILTER_INPUT_OPS = {"EQ", "NE", "LT", "LE", "GT", "GE", "IS", "AND", "OR", "NOT", "ISNULL"}
CATEGORY = {
    "LOAD": "reading tables",
    "GATHER": "copying rows", "SLICE": "copying rows", "FILL": "copying rows", "IOTA": "copying rows",
    "SORT": "sorting", "TOPK": "sorting",
    "HJOIN": "joining", "NLJOIN": "joining",
    "IDX": "filtering", **{op: "filtering" for op in FILTER_INPUT_OPS},
    "UPPER": "text", "RTRIM": "text", "TRIM": "text", "LEFT": "text", "SUBSTR": "text",
    "LEN": "text", "CAT": "text", "NVL": "text", "NULLIF": "text", "NULLIFE": "text", "IF": "text",
    "YEAR": "dates", "MONTH": "dates", "DAY": "dates", "DOW": "dates",
    "DATEADD": "dates", "DATEDIFF": "dates",
    "OUT": "output",
}


def category(op: str) -> str:
    if op.startswith("G") and op not in ("GT", "GE", "GATHER"):
        return "grouping"
    return CATEGORY.get(op, "arithmetic")


def profile(text: str, data) -> list[dict]:
    """Per-instruction rows and cycles, measured from runs of each program prefix."""
    prog = core.parse(text)
    body, out = prog[:-1], prog[-1]
    removed = {id(i) for i in body} - {id(i) for i in core.dead_code_elim(prog, {})}

    # Register to print after each prefix: what it just wrote, else the latest column.
    targets, last_col = [], None
    for ins in body:
        if ins.defs and ins.op not in GROUP_SET_OPS:
            last_col = ins.defs[0]
            targets.append((last_col, True))
        else:
            targets.append((last_col, False))

    def run_prefix(k: int):
        reg, own = targets[k]
        if reg is None:
            return None, None
        r = core.run(core.to_text(body[: k + 1] + [core.Instr("OUT", [reg])]), data)
        return (r["cycles"] - 4, len(r["rows"]) if own else None) if r else (None, None)

    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(run_prefix, range(len(body))))

    rows, prev = [], 0
    for k, (ins, (cum, nrows)) in enumerate(zip(body, results)):
        cost = None if cum is None else cum - prev
        prev = cum if cum is not None else prev
        rows.append({"n": k + 1, "ins": ins, "rows": nrows, "cycles": cost,
                     "removed": id(ins) in removed})
    rows.append({"n": len(prog), "ins": out, "rows": None, "cycles": 4, "removed": False})
    return rows


def hints(prof: list[dict], out_rows: int, total: int) -> list[str]:
    out = []
    rows_of = {}  # register -> rows of its latest value
    for p in prof:
        ins = p["ins"]
        if ins.op == "IDX" and ins.uses and p["rows"] is not None:
            n_in = rows_of.get(ins.uses[0])
            if n_in and p["rows"] == n_in:
                out.append(f"#{p['n']} filter kept all {n_in} rows here. Is it always true "
                           f"(e.g. implied by a schema constraint)? Then it can go.")
        if p["rows"] is not None:
            for d in ins.defs:
                rows_of[d] = p["rows"]

    # Work on rows that never reach the output: a rough upper bound on what moving
    # filters earlier could save (per-row work only; joins/sorts don't scale linearly).
    wasted = []
    for p in prof:
        n, c = p["rows"], p["cycles"] or 0
        if n and n > out_rows and not p["removed"] and c >= 0.03 * total:
            wasted.append((c * (1 - out_rows / n), p))
    for w, p in sorted(wasted, key=lambda t: -t[0])[:5]:
        out.append(f"#{p['n']} {p['ins'].op} works on {p['rows']} rows but only {out_rows} "
                   f"reach the output. Doing it after filtering could save ~{w:.0f} "
                   f"cycles ({w / total:.0%}).")
    dead = sum(p["cycles"] or 0 for p in prof if p["removed"])
    if dead:
        out.append(f"{dead} cycles are in instructions whose results are never used "
                   f"(already removed by the optimizer).")
    return out


def bar(share: float, width: int = 20) -> str:
    return "█" * max(1, round(share * width)) if share > 0 else ""


def report(name: str, text: str, schema: dict, data, top: int) -> dict:
    prof = profile(text, data)
    total = sum(p["cycles"] or 0 for p in prof)
    orig = core.run(text, data)
    out_rows = len(orig["rows"]) if orig else 0
    if orig and orig["cycles"] != total:
        print(f"  (warning: per-instruction costs sum to {total}, program reports {orig['cycles']})")
    opt = core.run(core.optimize(text, schema), data)
    saved = f"{100 * (1 - opt['cycles'] / total):.1f}%" if opt else "ERROR"
    print(f"\n{'=' * 78}\n{name}: {total} cycles  ->  optimized {opt['cycles'] if opt else '?'}"
          f"  (saved {saved})\n{'=' * 78}")

    print(f"\n  Most expensive instructions (top {top}):")
    print(f"  {'#':>4}  {'instruction':<44} {'rows':>6} {'cycles':>7} {'share':>6}")
    for p in sorted(prof, key=lambda p: -(p["cycles"] or 0))[:top]:
        c = p["cycles"] or 0
        ins = str(p["ins"]).split(";")[0].strip()
        ins = ins if len(ins) <= 44 else ins[:41] + "..."
        flag = "  removed" if p["removed"] else ""
        print(f"  {p['n']:>4}  {ins:<44} {p['rows'] if p['rows'] is not None else '':>6} "
              f"{c:>7} {c / total:6.1%} {bar(c / total)}{flag}")

    by_cat: dict[str, int] = {}
    for p in prof:
        by_cat[category(p["ins"].op)] = by_cat.get(category(p["ins"].op), 0) + (p["cycles"] or 0)
    print("\n  Where the cycles go:")
    for cat, c in sorted(by_cat.items(), key=lambda kv: -kv[1]):
        print(f"    {cat:<16} {c:>7}  {c / total:6.1%} {bar(c / total)}")

    print(f"\n  Output: {out_rows} rows.")
    hs = hints(prof, out_rows, total)
    if hs:
        print("\n  Hints:")
        for h in hs:
            print(f"    - {h}")
    return {"name": name, "total": total, "opt": opt["cycles"] if opt else None, "by_cat": by_cat}


def main(argv: list[str]) -> None:
    top = 10
    if "--top" in argv:
        i = argv.index("--top")
        top = int(argv[i + 1])
        argv = argv[:i] + argv[i + 2:]
    schema = json.loads((core.EXAMPLES / "schema.json").read_text())
    data = core.EXAMPLES / "data.json"
    progs = sorted((core.EXAMPLES / "programs").glob("*.mini"))
    if argv:
        progs = [p for p in progs if p.stem in argv]

    summary = [report(p.stem, p.read_text(), schema, data, top) for p in progs]

    total = sum(s["total"] for s in summary)
    opt = sum(s["opt"] or 0 for s in summary)
    cats: dict[str, int] = {}
    for s in summary:
        for k, v in s["by_cat"].items():
            cats[k] = cats.get(k, 0) + v
    print(f"\n{'=' * 78}\nALL PROGRAMS: {total} cycles  ->  optimized {opt}"
          f"  (saved {100 * (1 - opt / total):.1f}%)\n{'=' * 78}")
    print("\n  Where the cycles go, before optimization:")
    for cat, c in sorted(cats.items(), key=lambda kv: -kv[1]):
        print(f"    {cat:<16} {c:>7}  {c / total:6.1%} {bar(c / total)}")


if __name__ == "__main__":
    main(sys.argv[1:])
