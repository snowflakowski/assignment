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
   Current chain: dead_code_elim -> ssa_rename -> common_subexpr -> compose_gathers
   -> filter_before_sort -> filter_before_join -> compute_after_filter ->
   dead_code_elim. Helpers: _row_info (provable row counts), _safe_types (which
   instructions can't error), _estimate_rows / _selectivity (cost decisions from
   the schema stats). New rewrites go here.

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


def _row_info(prog: list[Instr]) -> tuple[dict[str, str], dict[str, str]]:
    """Static row-count facts, used to prove that rewrites line up rows correctly.

    rows[r]  a class name: two registers with the same class provably have the same
             number of rows (e.g. two LOADs of one table, or a column and its
             row-by-row result). Different classes prove nothing.
    into[r]  for position columns: the class of the rows they point into. A position
             column made by IDX/SORT/TOPK/joins/IOTA is always in range for any
             column of that class.
    """
    rows: dict[str, str] = {}
    into: dict[str, str] = {}
    n = 0
    for ins in prog:
        op, a = ins.op, ins.args
        c = pos = None
        if op == "LOAD" and len(a) == 2 and "." in a[1]:
            c = "table:" + a[1].split(".")[0].lower()
        elif op == "GATHER" and len(a) == 3:
            c, pos = rows.get(a[2]), into.get(a[1])
        elif op == "IDX" and len(a) == 2:
            pos = rows.get(a[1])
        elif op == "SORT" and len(a) >= 2:
            c = pos = rows.get(a[1].split()[0])
        elif op == "TOPK" and len(a) >= 3:
            pos = rows.get(a[2].split()[0])
        elif op == "IOTA" and len(a) == 2:
            c = pos = rows.get(a[1])
        elif op == "SLICE" and len(a) == 3:
            pos = into.get(a[1])
        elif op == "FILL" and len(a) == 3:
            c = rows.get(a[2])
        elif op in ("GROUP", "GALL", "GID") and len(a) >= 2:
            c = rows.get(a[1].split()[0])
        elif op in ELEMENTWISE:
            regs = [x for x in a[1:] if _is_reg(x)]
            c = rows.get(regs[0]) if regs else None
        if c is None:
            n += 1
            c = f"#{n}"
        for d in ins.defs:
            rows[d] = c
        if op in ("HJOIN", "NLJOIN") and len(a) >= 4:
            li, ri, lk, rk = a[:4]
            into[li] = rows.get(lk, "?")
            into[ri] = rows.get(rk, "?")  # if li == ri, it holds positions into rk
        elif pos is not None:
            into[a[0]] = pos
    return rows, into


NUMERIC = {"INT", "NUM"}
COMPARISONS = {"EQ", "NE", "LT", "LE", "GT", "GE", "IS"}


def _literal_type(a: str) -> str | None:
    u = a.upper()
    if u == "NULL":
        return "NULL"
    if u in ("TRUE", "FALSE"):
        return "BOOL"
    if a.startswith("'"):
        return "STR"
    if a.startswith("#"):
        return "DATE"
    if re.fullmatch(r"-?\d+", a):
        return "INT"
    if re.fullmatch(r"-?\d*\.\d+|-?\d+\.\d*", a):
        return "NUM"
    return None


def _safe_types(prog: list[Instr], schema: dict) -> dict[str, str | None]:
    """Type of each register, but only where the instruction provably can't error.

    Uses the column types from the schema and the literal syntax. A register maps to
    None when its instruction could fail on some row: arithmetic (overflow, division
    by zero), DATEADD (out of range), CAT (very long strings), comparisons of types
    that don't mix, or anything not listed below. Used where a rewrite would evaluate
    a condition on rows the original program never evaluated it on.
    """
    cols = {(t.lower(), c["name"].lower()): c["type"]
            for t, v in schema.items() for c in v.get("columns", [])}
    ty: dict[str, str | None] = {}

    def t(x: str) -> str | None:
        return ty.get(x.split()[0]) if _is_reg(x) else _literal_type(x)

    for ins in prog:
        op, a = ins.op, ins.args
        ops = [t(x) for x in a[1:]]
        r = None
        if op == "LOAD" and len(a) == 2 and "." in a[1]:
            tab, col = a[1].split(".", 1)
            r = cols.get((tab.lower(), col.lower()))
        elif op == "GATHER" and len(a) == 3:
            r = ty.get(a[1])
        elif op in COMPARISONS and len(ops) == 2:
            x, y = ops
            if x and y and ("NULL" in (x, y) or (x in NUMERIC and y in NUMERIC)
                            or (x == y and x in ("STR", "DATE", "BOOL"))):
                r = "BOOL"
        elif op in ("AND", "OR") and len(ops) == 2 and all(x in ("BOOL", "NULL") for x in ops):
            r = "BOOL"
        elif op == "NOT" and len(ops) == 1 and ops[0] in ("BOOL", "NULL"):
            r = "BOOL"
        elif op == "ISNULL" and len(ops) == 1 and ops[0]:
            r = "BOOL"
        elif op in ("YEAR", "MONTH", "DAY", "DOW") and len(ops) == 1 and ops[0] in ("DATE", "NULL"):
            r = "INT"
        elif op in ("UPPER", "RTRIM", "TRIM", "NULLIFE") and len(ops) == 1 and ops[0] in ("STR", "NULL"):
            r = "STR"
        elif op == "LEN" and len(ops) == 1 and ops[0] in ("STR", "NULL"):
            r = "INT"
        elif op in ("LEFT", "SUBSTR") and ops and ops[0] in ("STR", "NULL"):
            r = "STR"
        elif op == "NVL" and len(ops) == 2 and ops[0] and ops[1]:
            x, y = ops
            if x == y or "NULL" in (x, y):
                r = y if x == "NULL" else x
        for d in ins.defs:
            ty[d] = r
    return ty


def _condition_on_base(m: str, positions: str, base: str, defs: dict, rows: dict, into: dict,
                       fresh, new: list[Instr], safe: dict | None = None) -> str | None:
    """Rebuild filter condition m, defined on rows picked by `positions`, on the base rows.

    The leaves of m must be copies of base-row columns through `positions`, either
    'GATHER x, positions' with x a base column, or 'GATHER x, k' with
    'k = GATHER j, positions' (as compose_gathers leaves them), rebuilt as
    'GATHER x, j' when j points into x's rows. Everything in between must be
    row-by-row (and, if `safe` is given, proven unable to error). Appends the new
    instructions to `new` and returns the condition's register, or None if m
    doesn't have that shape.
    """
    memo: dict[str, str | None] = {}

    def go(reg: str) -> str | None:
        if reg in memo:
            return memo[reg]
        d = defs.get(reg)
        res = None
        if d is None or (safe is not None and safe.get(reg) is None):
            res = None
        elif d.op == "GATHER" and len(d.args) == 3:
            x, i = d.args[1], d.args[2]
            di = defs.get(i)
            if i == positions and rows.get(x) == base:
                res = x
            elif (di is not None and di.op == "GATHER" and len(di.args) == 3
                  and di.args[2] == positions and rows.get(di.args[1]) == base
                  and into.get(di.args[1]) == rows.get(x)):
                res = next(fresh)
                new.append(Instr("GATHER", [res, x, di.args[1]]))
        elif d.op in ELEMENTWISE:
            args = []
            for a in d.args[1:]:
                if _is_reg(a):
                    r = go(a)
                    if r is None:
                        break
                    args.append(r)
                else:
                    args.append(a)
            else:
                res = next(fresh)
                new.append(Instr(d.op, [res] + args))
        memo[reg] = res
        return res

    return go(m)


def _apply(prog: list[Instr], at: int, new: list[Instr], replace: dict[int, Instr | None],
           rename: dict[str, str]) -> list[Instr]:
    """Insert `new` before prog[at], swap/drop instructions in `replace` (by id), and
    rename uses per `rename` from there on."""
    out = []
    for k, old in enumerate(prog):
        if k == at:
            out.extend(new)
        if id(old) in replace:
            if replace[id(old)] is not None:
                out.append(replace[id(old)])
            continue
        nd = N_DEFS.get(old.op, 1)
        if rename and k >= at:
            old = Instr(old.op, old.args[:nd] + [_rename_use(a, rename) for a in old.args[nd:]],
                        old.comment)
        out.append(old)
    return out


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
    another order. Each c must provably have as many rows as the sort keys (_row_info);
    otherwise the condition would run on different rows. TOPK drops rows, so its
    filters don't move. One filter per call; optimize() repeats until nothing changes.
    """
    defs = {d: ins for ins in prog for d in ins.defs}
    rows, into = _row_info(prog)
    for at, ins in enumerate(prog):
        if ins.op != "IDX" or len(ins.args) != 2:
            continue
        w, m = ins.args
        consumers = [c for c in prog if c.op == "GATHER" and len(c.args) == 3 and c.args[2] == w
                     and c.args[1] in defs and defs[c.args[1]].op == "SORT"]
        if not consumers:
            continue
        p = consumers[0].args[1]
        consumers = [c for c in consumers if c.args[1] == p]
        sort_ins = defs[p]
        fresh = _fresh_names(prog)
        new: list[Instr] = []
        m0 = _condition_on_base(m, p, rows.get(p), defs, rows, into, fresh, new)
        if m0 is None or m0 == m:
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
        replace = {id(c): Instr("GATHER", [c.args[0], w0, p0], c.comment) for c in consumers}
        return _apply(prog, at, new, replace, {})
    return prog


def _column_stats(reg: str, defs: dict, schema: dict) -> dict | None:
    """Stats of the stored column reg is a copy of (following GATHERs back to a LOAD)."""
    seen = 0
    while reg in defs and seen < 100:
        d, seen = defs[reg], seen + 1
        if d.op == "GATHER" and len(d.args) == 3:
            reg = d.args[1]
        elif d.op == "LOAD" and len(d.args) == 2 and "." in d.args[1]:
            tab, col = (x.lower() for x in d.args[1].split(".", 1))
            for t, v in schema.items():
                if t.lower() == tab:
                    st = v.get("stats", {})
                    for c, cs in st.get("columns", {}).items():
                        if c.lower() == col:
                            return dict(cs, rows=st.get("rows", 0))
            return None
        else:
            return None
    return None


def _as_number(v) -> float | None:
    if isinstance(v, (int, float)) and not isinstance(v, bool):
        return float(v)
    if isinstance(v, str):
        s = v.strip("#")
        try:
            return float(s)
        except ValueError:
            try:
                y, m, d = map(int, s.split("-"))
                return float(y * 372 + m * 31 + d)  # order-preserving for dates
            except ValueError:
                return None
    return None


def _selectivity(m: str, defs: dict, schema: dict) -> float:
    """Estimated fraction of rows for which condition m is TRUE, from the schema stats.

    Handles 'column OP literal' comparisons, AND, OR, NOT; anything else counts as 0.5.
    Only used to decide whether moving a filter is worth it, never for correctness.
    """
    d = defs.get(m)
    if d is None:
        return 0.5
    a = d.args[1:]
    if d.op == "AND" and len(a) == 2:
        return _selectivity(a[0], defs, schema) * _selectivity(a[1], defs, schema)
    if d.op == "OR" and len(a) == 2:
        x, y = _selectivity(a[0], defs, schema), _selectivity(a[1], defs, schema)
        return x + y - x * y
    if d.op == "NOT" and len(a) == 1:
        return 1 - _selectivity(a[0], defs, schema)
    if d.op in COMPARISONS and len(a) == 2:
        reg, lit, op = a[0], a[1], d.op
        if not _is_reg(reg) and _is_reg(lit):
            reg, lit = lit, reg
            op = {"LT": "GT", "LE": "GE", "GT": "LT", "GE": "LE"}.get(op, op)
        if not _is_reg(reg) or _is_reg(lit):
            return 0.5
        st = _column_stats(reg, defs, schema)
        if not st or not st.get("rows"):
            return 0.5
        present = 1 - st.get("nulls", 0) / st["rows"]
        if op == "EQ":
            return present / max(st.get("distinct", 1), 1)
        if op == "NE":
            return present * (1 - 1 / max(st.get("distinct", 1), 1))
        lo, hi, v = _as_number(st.get("min")), _as_number(st.get("max")), _as_number(lit)
        if lo is None or hi is None or v is None:
            return 0.5
        below = 1.0 if hi <= lo else min(max((v - lo) / (hi - lo), 0.0), 1.0)
        if op in ("LT", "LE"):
            return present * below
        if op in ("GT", "GE"):
            return present * (1 - below)
    return 0.5


def filter_before_join(prog: list[Instr], schema: dict) -> list[Instr]:
    """Filter one side of a join before joining, so the join and everything after it
    work on fewer rows.

    Matches (after compose_gathers), for the left side (the right side is symmetric):
        li, ri = HJOIN lk, rk             pairs of matching rows
        m  = <row-by-row ops on copies of left columns through li>
        w  = IDX m
        GATHER a, li, w  /  GATHER b, ri, w   positions of the passing pairs
    and rewrites to
        m0 = <same ops on the left rows>  w0 = IDX m0  lk' = GATHER lk, w0
        li', ri' = HJOIN lk', rk          (same flags)
        a = GATHER w0, li'   and b is ri'

    Same result: joins list pairs ordered by left row, then right row. Dropping
    left rows that fail the condition keeps the remaining pairs in the same order,
    and the condition only depends on the left row, so the same pairs survive.

    Errors are the catch: the original computes the condition only on left rows that
    have a match; the rewrite computes it on all left rows. So every instruction in
    the condition must be proven unable to error (_safe_types), e.g. comparisons of
    compatible types, AND/OR/NOT, date parts, trimming. Arithmetic is never moved.
    Conditions using both sides of the join aren't moved either.

    Cost: the condition now runs on every row of that side instead of on the joined
    pairs, so it's only moved when the stats say it removes rows (estimated to keep
    at most 70%). A filter that keeps everything would just add work.
    """
    defs = {d: ins for ins in prog for d in ins.defs}
    rows, into = _row_info(prog)
    safe = _safe_types(prog, schema)
    joins = [j for j in prog if j.op in ("HJOIN", "NLJOIN") and len(j.args) >= 4
             and j.args[0] != j.args[1]]
    for at, ins in enumerate(prog):
        if ins.op != "IDX" or len(ins.args) != 2 or safe.get(ins.args[1]) != "BOOL":
            continue
        if _selectivity(ins.args[1], defs, schema) > 0.7:
            continue
        w, m = ins.args
        for j in joins:
            li, ri, lk, rk = j.args[:4]
            flags = j.args[4:]
            for side_pos, other_pos, key in ((li, ri, lk), (ri, li, rk)):
                users = [c for c in prog if c.op == "GATHER" and len(c.args) == 3
                         and c.args[2] == w and c.args[1] in (li, ri)]
                if not any(c.args[1] == side_pos for c in users):
                    continue
                fresh = _fresh_names(prog)
                new: list[Instr] = []
                m0 = _condition_on_base(m, side_pos, rows.get(key), defs, rows, into,
                                        fresh, new, safe)
                if m0 is None or m0 == m:
                    continue
                w0, k0, s0, o0 = next(fresh), next(fresh), next(fresh), next(fresh)
                new.append(Instr("IDX", [w0, m0]))
                new.append(Instr("GATHER", [k0, key, w0]))
                keys = [k0, rk] if side_pos == li else [lk, k0]
                outs = [s0, o0] if side_pos == li else [o0, s0]
                new.append(Instr(j.op, outs + keys + flags, "filtered before joining"))
                replace: dict[int, Instr | None] = {}
                rename: dict[str, str] = {}
                for c in users:
                    if c.args[1] == side_pos:
                        replace[id(c)] = Instr("GATHER", [c.args[0], w0, s0], c.comment)
                    else:
                        replace[id(c)] = None
                        rename[c.args[0]] = o0
                return _apply(prog, at, new, replace, rename)
    return prog


ROW_COST = {"DIV": 6, "IDIV": 6, "MOD": 6, "TRUNC": 2, "YEAR": 2, "MONTH": 2, "DAY": 2,
            "DOW": 2, "DATEADD": 2, "DATEDIFF": 2}
TEXT_OPS = {"UPPER", "RTRIM", "TRIM", "LEFT", "SUBSTR", "LEN", "CAT", "NVL", "NULLIF",
            "NULLIFE", "IF"}


def _estimate_rows(prog: list[Instr], schema: dict) -> dict[str, float]:
    """Rough row counts per register from the schema stats. Only used to decide whether
    a rewrite is cheaper; never for correctness."""
    table_rows = {t.lower(): v.get("stats", {}).get("rows", 1000) for t, v in schema.items()}
    est: dict[str, float] = {}

    def e(x: str) -> float:
        return est.get(x.split()[0], 1000.0)

    for ins in prog:
        op, a = ins.op, ins.args
        if op == "LOAD" and len(a) == 2 and "." in a[1]:
            r = float(table_rows.get(a[1].split(".")[0].lower(), 1000))
        elif op == "GATHER" and len(a) == 3:
            r = e(a[2])
        elif op == "IDX":
            r = e(a[1]) * 0.3
        elif op == "SLICE" and len(a) == 3 and a[2].isdigit():
            r = min(float(a[2]), e(a[1]))
        elif op == "TOPK" and len(a) >= 3 and a[1].isdigit():
            r = min(float(a[1]), e(a[2]))
        elif op in ("HJOIN", "NLJOIN") and len(a) >= 4:
            r = e(a[2])  # assumes about one match per left row (lookup joins)
        elif op in ("SORT", "IOTA", "GROUP", "GALL", "GID") and len(a) >= 2:
            r = e(a[1])
        elif op == "FILL" and len(a) == 3:
            r = e(a[2])
        elif op in ELEMENTWISE:
            regs = [x for x in a[1:] if _is_reg(x)]
            r = e(regs[0]) if regs else 1000.0
        elif op.startswith("G") and len(a) >= 2:  # aggregates: one value per group
            r = e(a[1]) * 0.3
        else:
            r = 1000.0
        for d in ins.defs:
            est[d] = r
    return est


def compute_after_filter(prog: list[Instr], schema: dict) -> list[Instr]:
    """Do row-by-row work (text, dates, arithmetic) on the rows that survive, not all rows.

        y = OP a, b, ...                 a_i = GATHER a, i
        d = GATHER y, i         ->       b_i = GATHER b, i
                                         d   = OP a_i, b_i, ...

    Same values: a row-by-row result at row i[t] only depends on the inputs at row
    i[t]. No new errors: OP now runs on a subset of the rows it ran on before (a
    failure on a dropped row was already a failing program, where anything goes),
    and the inputs have as many rows as y, so i is in range for them.

    Only done when every use of y is the source of a GATHER (so y becomes dead), and
    when the row estimates say it's cheaper: the rewrite copies each input once but
    runs OP on |i| rows instead of |y|. Repeating the pass walks a chain of row-by-row
    ops (e.g. NVL -> CAT -> CAT -> LEFT) down to after the last filter, one op per round.
    """
    est = _estimate_rows(prog, schema)
    uses: dict[str, list[tuple[Instr, int]]] = {}
    for ins in prog:
        for pos, a in enumerate(ins.args[N_DEFS.get(ins.op, 1):], N_DEFS.get(ins.op, 1)):
            if _is_reg(a):
                uses.setdefault(a.split()[0], []).append((ins, pos))
    sink: dict[str, Instr] = {}
    for ins in prog:
        if ins.op not in ELEMENTWISE or len(ins.defs) != 1:
            continue
        y = ins.defs[0]
        ulist = uses.get(y, [])
        if not ulist or any(u.op != "GATHER" or pos != 1 or len(u.args) != 3 for u, pos in ulist):
            continue
        n_inputs = sum(1 for a in ins.args[1:] if _is_reg(a))
        per_row = ROW_COST.get(ins.op, 1) + (8 if ins.op in TEXT_OPS else 0)
        picked = sum(est.get(u.args[2], 1000.0) for u, _ in ulist)
        before = per_row * est.get(y, 1000.0) + picked
        after = (n_inputs + per_row) * picked
        if after < before:
            sink[y] = ins
    if not sink:
        return prog

    fresh = _fresh_names(prog)
    copies: dict[tuple[str, str], str] = {}
    out = []
    for ins in prog:
        if ins.op == "GATHER" and len(ins.args) == 3 and ins.args[1] in sink:
            d, y, i = ins.args
            op_ins = sink[y]
            args = []
            for a in op_ins.args[1:]:
                if _is_reg(a):
                    if (a, i) not in copies:
                        copies[(a, i)] = next(fresh)
                        out.append(Instr("GATHER", [copies[(a, i)], a, i]))
                    args.append(copies[(a, i)])
                else:
                    args.append(a)
            out.append(Instr(op_ins.op, [d] + args, op_ins.comment or ins.comment))
            continue
        out.append(ins)
    return out


def common_subexpr(prog: list[Instr], schema: dict) -> list[Instr]:
    """Compute identical instructions once (same opcode and same operands).

    Needs ssa_rename first: when every register is written once, two instructions
    with the same operands give the same values. Catches e.g. a column LOADed twice,
    or the same RTRIM/UPPER pair written out twice.
    """
    seen: dict[tuple, list[str]] = {}
    rename: dict[str, str] = {}
    out = []
    for ins in prog:
        nd = N_DEFS.get(ins.op, 1)
        args = ins.args[:nd] + [_rename_use(a, rename) for a in ins.args[nd:]]
        if ins.op != "OUT":
            key = (ins.op, tuple(args[nd:]), nd == 2 and args[0] == args[1])
            if key in seen:
                for d, first in zip(args[:nd], seen[key]):
                    rename[d] = first
                continue
            seen[key] = args[:nd]
        out.append(Instr(ins.op, args, ins.comment))
    return out


# Order matters: remove dead code first, so the passes only see (and count)
# instructions that reach OUT; then rename, share duplicates, merge GATHER chains,
# move filters before SORTs and joins, move row-by-row work after the filters; then
# remove dead code again to drop what the rewrites left unused.
PIPELINE = [dead_code_elim, ssa_rename, common_subexpr, compose_gathers,
            filter_before_sort, filter_before_join, compute_after_filter, dead_code_elim]


def optimize(text: str, schema: dict, budget: float = 0.8) -> str:
    """Run PIPELINE to a fixed point within the time budget (hard limit is 1s)."""
    prog, t0 = parse(text), time.monotonic()
    for _ in range(40):  # chains of rewrites (e.g. moving a text chain) take several rounds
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
