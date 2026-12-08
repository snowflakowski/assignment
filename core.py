"""MiniVM optimizer + evaluator. Standard library only, so ./optimize and ./evaluate
run anywhere with python3.

    python3 core.py optimize PROGRAM.mini SCHEMA.json   (what ./optimize runs)
    python3 core.py evaluate OPTIMIZER                  (what ./evaluate runs)

The file has four sections:

1. IR: turns program text into a list of Instr and back.
   parse(text)      -> list[Instr]   comments kept, blank lines dropped, opcode upper-cased
   to_text(prog)    -> str           prints a program bin/minivm accepts
   _split_unquoted  helper: splits on ';' or ',' but not inside 'string' literals

2. Passes: the optimizer. A pass is a pure function (prog, schema) -> prog;
   PIPELINE lists them in order. optimize() runs the pipeline repeatedly until
   nothing changes, stopping early at a 0.8s budget (the hard limit is 1s).
   Current chain: dead_code_elim -> ssa_rename -> compose_gathers ->
   filter_before_sort -> dead_code_elim. New rewrites go here.

3. VM + compare: running programs and judging results.
   run(program, data)     runs bin/minivm (or $MINIVM); result dict, or None on error
   equivalent(a, b, ord)  the task's "same results" rule: original errored -> True;
                          else same ncols and rows, order ignored unless ord,
                          numbers within 1e-6 relative (_cell_eq, _num)
   is_ordered(program)    whether order matters: the program uses SORT or TOPK
   datasets()             table sets to test on (only the sample one for now)

4. Commands: cmd_optimize (falls back to the input program on any exception, so
   it never prints a broken program) and cmd_evaluate (runs the optimizer on each
   program, runs both versions on each data set, and reports DEFECT lines).

Instr (dataclass): one instruction, i.e. one line of a program.
    op       opcode, upper-cased: "LOAD", "GT", "HJOIN", ...
    args     operands as raw text, in order, e.g. ["m", "a", "100.00"]. Can be
             registers, literals ('x', 12.5, #2024-01-31#, NULL), table.column,
             or sort keys ("amt DESC NL")
    comment  text after ';' on that line, kept so the output stays readable
    defs     (property) registers written: the first N_DEFS[op] args (2 for
             HJOIN/NLJOIN, 0 for OUT, 1 otherwise)
    uses     (property) registers read: the remaining args that are identifiers,
             not keywords, literals, table.column or integer operands. A sort
             key contributes its register.
    str(i)   prints the instruction back as a program line
defs and uses are what dataflow passes (liveness, CSE, ...) are built on.
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from pathlib import Path

ROOT = Path(__file__).resolve().parent
MINIVM = os.environ.get("MINIVM", str(ROOT / "bin" / "minivm"))
EXAMPLES = ROOT / "examples"

# --------------------------------------------------------------------------- IR

KEYWORDS = {"NULL", "TRUE", "FALSE", "ASC", "DESC", "NF", "NL", "NULLEQ"}
IDENT = re.compile(r"[A-Za-z_][A-Za-z0-9_]*$")
# Destination registers per opcode; every other opcode writes exactly one.
N_DEFS = {"HJOIN": 2, "NLJOIN": 2, "OUT": 0}


@dataclass
class Instr:
    op: str          # upper-cased opcode
    args: list[str]  # raw operand text: registers, literals, table.column, sort keys
    comment: str = ""

    @property
    def defs(self) -> list[str]:
        return self.args[: N_DEFS.get(self.op, 1)]

    @property
    def uses(self) -> list[str]:
        """Registers read. Skips literals, keywords, table.column and integer operands."""
        regs = []
        for a in self.args[N_DEFS.get(self.op, 1):]:
            head = a.split()[0]  # sort key "amt DESC NL" -> "amt"
            if IDENT.match(head) and head.upper() not in KEYWORDS:
                regs.append(head)
        return regs

    def __str__(self) -> str:
        s = f"{self.op} {', '.join(self.args)}".rstrip()
        return f"{s}  ; {self.comment}" if self.comment else s


def _split_unquoted(s: str, sep: str) -> list[str]:
    """Split on sep outside '...' literals ('' inside a literal toggles twice, so it's safe)."""
    parts, cur, quoted = [], [], False
    for ch in s:
        if ch == "'":
            quoted = not quoted
        if ch == sep and not quoted:
            parts.append("".join(cur))
            cur = []
        else:
            cur.append(ch)
    parts.append("".join(cur))
    return parts


def parse(text: str) -> list[Instr]:
    prog = []
    for line in text.splitlines():
        code, *comment = _split_unquoted(line, ";")
        code = code.strip()
        if not code:
            continue
        op, *rest = code.split(None, 1)  # spaces or tabs separate the opcode
        args = [a.strip() for a in _split_unquoted(rest[0] if rest else "", ",") if a.strip()]
        prog.append(Instr(op.upper(), args, ";".join(comment).strip()))
    return prog


def to_text(prog: list[Instr]) -> str:
    return "\n".join(map(str, prog)) + "\n"


# ----------------------------------------------------------------------- passes
# Each pass is a pure function (prog, schema) -> prog. Add new ones to PIPELINE.


def dead_code_elim(prog: list[Instr], schema: dict) -> list[Instr]:
    """Drop instructions whose results never reach OUT (backward liveness).

    Safe even if a dropped instruction would have errored: when the input
    program errors, any output is acceptable.
    """
    live: set[str] = set()
    kept: list[Instr] = []
    for ins in reversed(prog):
        if ins.op == "OUT" or live.intersection(ins.defs):
            live.difference_update(ins.defs)
            live.update(ins.uses)
            kept.append(ins)
    return kept[::-1]


ELEMENTWISE = {
    "ADD", "SUB", "MUL", "DIV", "IDIV", "MOD", "NEG", "WRAP", "TRUNC",
    "EQ", "NE", "LT", "LE", "GT", "GE", "IS", "AND", "OR", "NOT",
    "ISNULL", "NVL", "IF", "NULLIF", "NULLIFE",
    "UPPER", "RTRIM", "TRIM", "LEFT", "SUBSTR", "LEN", "CAT",
    "YEAR", "MONTH", "DAY", "DOW", "DATEADD", "DATEDIFF",
}


def _is_reg(arg: str) -> bool:
    head = arg.split()[0]
    return bool(IDENT.match(head)) and head.upper() not in KEYWORDS


def _rename_use(arg: str, mapping: dict[str, str]) -> str:
    """Rename the register in a use operand (plain register or sort key 'reg ASC NL')."""
    head = arg.split()[0]
    if _is_reg(arg) and head in mapping:
        return mapping[head] + arg[len(head):]
    return arg


def _fresh_names(prog: list[Instr]):
    """Generator of register names that don't occur anywhere in prog."""
    taken = {r for ins in prog for r in ins.defs + ins.uses}
    n = 0
    while True:
        n += 1
        name = f"_t{n}"
        if name not in taken:
            taken.add(name)
            yield name


def ssa_rename(prog: list[Instr], schema: dict) -> list[Instr]:
    """Give every write its own register name, so each register is assigned once.

    Programs reuse registers (e.g. 'GATHER x, x, i'). With unique names, other passes
    can move and share instructions without picking up the wrong version of a
    register. Changes no results: only names change, and OUT prints values, not names.
    """
    fresh = _fresh_names(prog)
    current: dict[str, str] = {}  # original name -> name of its latest version
    written: set[str] = set()
    out = []
    for ins in prog:
        nd = N_DEFS.get(ins.op, 1)
        args = ins.args[:nd] + [_rename_use(a, current) for a in ins.args[nd:]]
        renamed: dict[str, str] = {}  # keeps 'HJOIN li, li, ...' (same register twice) intact
        for k in range(nd):
            r = args[k]
            if r not in renamed:
                renamed[r] = next(fresh) if r in written else r
            args[k] = renamed[r]
        for r, new in renamed.items():
            written.add(r)
            current[r] = new
        out.append(Instr(ins.op, args, ins.comment))
    return out


def compose_gathers(prog: list[Instr], schema: dict) -> list[Instr]:
    """Turn GATHER-of-GATHER into one GATHER through combined positions.

        s = GATHER x, j          d[t] = s[i[t]] = x[j[i[t]]]
        d = GATHER s, i    ->    k = GATHER j, i ;  d = GATHER x, k

    k is built once per (j, i) and shared by every column copied that way, so copying
    each column through a chain of filters, sorts and joins happens once instead of
    once per step. The intermediate copies become dead and dead_code_elim drops them.

    Same values, so same results. Errors: an out-of-range i fails in k exactly as it
    did in d; an out-of-range j can only fail in fewer places, which is allowed because
    the original program would have failed. Needs ssa_rename first (x and j unchanged).

    Only done when every use of s is as the source of a GATHER: then s and the copy
    chain behind it become dead. If s is still needed (a join key, a filter input),
    composing would only add the GATHER for k.

    Cost: k costs |i| once; each composed column saves copying |j| values. That wins
    when i doesn't grow the rows (after IDX, SLICE, TOPK: |i| <= |j|), or when at
    least two columns share k. A lone column through a join, where i can be much
    longer than j, is left alone.
    """
    defs = {d: ins.op for ins in prog for d in ins.defs}
    other_use = {u for ins in prog for pos, u in enumerate(ins.args)
                 if _is_reg(u) and pos >= N_DEFS.get(ins.op, 1)
                 and not (ins.op == "GATHER" and pos == 1)}
    other_use = {a.split()[0] for a in other_use}

    def rewrite(shared: dict[tuple[str, str], int]) -> tuple[list[Instr], dict]:
        fresh = _fresh_names(prog)
        src: dict[str, tuple[str, str]] = {}  # d -> (x, k): d == GATHER x, k, x not a GATHER
        combined: dict[tuple[str, str], str] = {}
        counts: dict[tuple[str, str], int] = {}
        out = []
        for ins in prog:
            if ins.op == "GATHER" and len(ins.args) == 3:
                d, s, i = ins.args
                if s in src and s not in other_use:
                    x, j = src[s]
                    counts[(j, i)] = counts.get((j, i), 0) + 1
                    if defs.get(i) in ("IDX", "SLICE", "TOPK") or shared.get((j, i), 0) >= 2:
                        if (j, i) not in combined:
                            k = next(fresh)
                            combined[(j, i)] = k
                            out.append(Instr("GATHER", [k, j, i]))
                        out.append(Instr("GATHER", [d, x, combined[(j, i)]], ins.comment))
                        src[d] = (x, combined[(j, i)])
                        continue
                src[d] = (s, i)
            out.append(ins)
        return out, counts

    # Sharing depends on which chains get composed, so count, then apply with the
    # counts twice. Any choice here is correct; this only decides what is cheaper.
    _, counts = rewrite({})
    _, counts = rewrite(counts)
    return rewrite(counts)[0]


def filter_before_sort(prog: list[Instr], schema: dict) -> list[Instr]:
    """Filter rows before a SORT instead of after it, so the SORT works on fewer rows.

    Matches (after compose_gathers):
        p  = SORT keys...                 positions of all rows in sorted order
        c' = GATHER c, p                  sorted copies of the filter's input columns
        m  = <row-by-row ops on the c'>   the filter condition
        w  = IDX m                        positions (in sorted order) that pass
        k  = GATHER p, w                  original positions of the passing rows, sorted
    and rewrites k as
        m0 = <same ops on the c>          the condition on unsorted rows
        w0 = IDX m0                       passing rows, in their original order
        key' = GATHER key, w0  (per key)
        p0 = SORT key'...                 sort only the passing rows
        k  = GATHER w0, p0

    Same result: SORT is stable, so sorting the passing rows gives them in the same
    order as sorting everything and then filtering. Same errors: SORT returns a
    permutation, so the condition is computed on exactly the same rows, just in
    another order. Only SORT qualifies; TOPK drops rows, so its filter can't move.
    Rewrites one filter per call; optimize() repeats passes until nothing changes.
    """
    defs = {d: ins for ins in prog for d in ins.defs}
    for at, ins in enumerate(prog):
        if ins.op != "IDX" or not ins.uses:
            continue
        w, m = ins.args[0], ins.args[1]
        consumers = [c for c in prog if c.op == "GATHER" and len(c.args) == 3 and c.args[2] == w
                     and c.args[1] in defs and defs[c.args[1]].op == "SORT"]
        if not consumers:
            continue
        p = consumers[0].args[1]
        consumers = [c for c in consumers if c.args[1] == p]
        sort_ins = defs[p]

        fresh = _fresh_names(prog)
        new: list[Instr] = []
        memo: dict[str, str] = {}

        def unsorted(reg: str) -> str | None:
            """Name of reg computed on unsorted rows, adding instructions to `new`."""
            if reg in memo:
                return memo[reg]
            d = defs.get(reg)
            if d is None:
                return None
            if d.op == "GATHER" and len(d.args) == 3 and d.args[2] == p:
                memo[reg] = d.args[1]
                return d.args[1]
            if d.op not in ELEMENTWISE:
                return None
            args = []
            for a in d.args[1:]:
                if _is_reg(a):
                    r = unsorted(a)
                    if r is None:
                        return None
                    args.append(r)
                else:
                    args.append(a)
            name = next(fresh)
            new.append(Instr(d.op, [name] + args))
            memo[reg] = name
            return name

        m0 = unsorted(m)
        if m0 is None or m0 == m:  # condition doesn't depend on the sorted rows
            continue
        w0, p0 = next(fresh), next(fresh)
        new.append(Instr("IDX", [w0, m0]))
        keys = []
        for key in sort_ins.args[1:]:
            reg, rest = key.split(None, 1)
            g = next(fresh)
            new.append(Instr("GATHER", [g, reg, w0]))
            keys.append(f"{g} {rest}")
        new.append(Instr("SORT", [p0] + keys, "filtered before sorting"))

        replace = {id(c) for c in consumers}
        out = []
        for k, old in enumerate(prog):
            if k == at:
                out.extend(new)  # leaves and sort keys are all defined before the IDX
            if id(old) in replace:
                out.append(Instr("GATHER", [old.args[0], w0, p0], old.comment))
            else:
                out.append(old)
        return out
    return prog


# Order matters: remove dead code first, so the filter passes only see (and count)
# instructions that reach OUT; then rename, merge GATHER chains, move filters before
# SORT; then remove dead code again to drop the copies the rewrites left unused.
PIPELINE = [dead_code_elim, ssa_rename, compose_gathers, filter_before_sort, dead_code_elim]


def optimize(text: str, schema: dict, budget: float = 0.8) -> str:
    """Run PIPELINE to a fixed point within the time budget (hard limit is 1s)."""
    prog, t0 = parse(text), time.monotonic()
    for _ in range(10):
        before = to_text(prog)
        for p in PIPELINE:
            if time.monotonic() - t0 > budget:
                return to_text(prog)
            prog = p(prog, schema)
        if to_text(prog) == before:
            break
    return to_text(prog)


# --------------------------------------------------------------- VM + compare


def run(program: str, data: str | Path) -> dict | None:
    """Run a program on a table set. Returns the result dict, or None if it errors."""
    with tempfile.NamedTemporaryFile("w", suffix=".mini", delete=False) as f:
        f.write(program)
    try:
        r = subprocess.run([MINIVM, f.name, str(data)], capture_output=True, text=True, timeout=60)
        return json.loads(r.stdout) if r.returncode == 0 else None
    finally:
        os.unlink(f.name)


def _num(v) -> Decimal | None:
    """Numeric value of an output cell: INT is a JSON int (or digit string), NUM a string."""
    if isinstance(v, bool):
        return None
    if isinstance(v, int):
        return Decimal(v)
    if isinstance(v, str):
        try:
            d = Decimal(v)
            return d if d.is_finite() else None
        except InvalidOperation:
            return None
    return None


def _cell_eq(a, b, rel: Decimal = Decimal("1e-6")) -> bool:
    if isinstance(a, bool) or isinstance(b, bool) or a is None or b is None:
        return a is b or (type(a) is type(b) and a == b)
    x, y = _num(a), _num(b)
    if x is None or y is None:
        return a == b
    # Output carries no types, so a STR like "12" also reads as a number here.
    return abs(x - y) <= rel * max(abs(x), abs(y))


def _sort_key(row) -> str:
    return repr([(type(v).__name__, n if (n := _num(v)) is not None else v) for v in row])


def is_ordered(program: str) -> bool:
    """Whether the program specifies row order. Conservative: any SORT/TOPK counts.

    Everything else in MiniVM is order-deterministic (joins by (i, j), groups by
    first appearance), but the task says order only matters if the program asks.
    """
    return any(i.op in ("SORT", "TOPK") for i in parse(program))


def equivalent(orig: dict | None, opt: dict | None, ordered: bool) -> bool:
    if orig is None:  # original errors -> anything goes
        return True
    if opt is None or orig["ncols"] != opt["ncols"] or len(orig["rows"]) != len(opt["rows"]):
        return False
    a, b = orig["rows"], opt["rows"]
    if not ordered:
        a, b = sorted(a, key=_sort_key), sorted(b, key=_sort_key)
    return all(len(r) == len(s) and all(map(_cell_eq, r, s)) for r, s in zip(a, b))


def datasets(n: int = 0):
    """Table sets to test on. TODO: add n random sets that satisfy the schema constraints."""
    yield EXAMPLES / "data.json"


# ------------------------------------------------------------------ commands


def cmd_optimize(prog_path: str, schema_path: str) -> int:
    text = Path(prog_path).read_text()
    try:
        out = optimize(text, json.loads(Path(schema_path).read_text()))
    except Exception as e:  # never ship a broken rewrite: fall back to the input
        print(f"optimize: fallback ({e!r})", file=sys.stderr)
        out = text
    sys.stdout.write(out)
    return 0


def cmd_evaluate(optimizer: str, deadline: float = 110.0) -> int:
    t0 = time.monotonic()
    schema = EXAMPLES / "schema.json"
    defects = 0
    for p in sorted((EXAMPLES / "programs").glob("*.mini")):  # TODO: generated programs
        if time.monotonic() - t0 > deadline:
            break
        orig = p.read_text()
        try:
            r = subprocess.run([optimizer, str(p), str(schema)],
                               capture_output=True, text=True, timeout=10)
            opt = r.stdout
        except subprocess.TimeoutExpired:
            print(f"DEFECT {p.name}: optimizer timed out")
            defects += 1
            continue
        for data in datasets(n=20):
            if not equivalent(run(orig, data), run(opt, data), is_ordered(orig)):
                print(f"DEFECT {p.name} on {Path(data).name}")
                defects += 1
                break
    return 1 if defects else 0


if __name__ == "__main__":
    cmd, *args = sys.argv[1:] or ["help"]
    if cmd == "optimize" and len(args) == 2:
        sys.exit(cmd_optimize(*args))
    if cmd == "evaluate" and len(args) == 1:
        sys.exit(cmd_evaluate(*args))
    print(__doc__, file=sys.stderr)
    sys.exit(2)
