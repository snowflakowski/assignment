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
   Only dead_code_elim for now; new rewrites go here.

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


PIPELINE = [dead_code_elim]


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
