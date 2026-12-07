"""Extract the two counter configurations, check the Lean proofs, and replay in Icarus."""
import hashlib
import json
import re
import shutil
import sys
import tempfile
from itertools import product
from pathlib import Path


HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
sys.dont_write_bytecode = True
from frontend import Tools
from netlist import import_circuit
from validation import validate_import

KEYS = list(product(range(4), range(2), range(2)))  # count, reset, enable


def run(work, *cmd):
    return Tools(work, 60).run(cmd).stdout


def extract(work, wrap):
    # This teaching example enumerates external observations of the general importer.
    tools = Tools(work, 60)
    side = f"counter_{wrap}"
    tools.preprocess([work / "counter.sv"], side, [], [])
    _, raw = tools.elaborate(side, "counter", {"WRAP": wrap})
    c = import_circuit(raw, raw["ports"], ["count"], "clk", ("rst", 1))
    validate_import(tools, raw, c, side, "clk")
    def inputs(reset, enable):
        return (reset << c.inputs.index(("rst", 0))) | (enable << c.inputs.index(("en", 0)))
    rows = {}
    for count, rst, en in KEYS:
        state = c.step(c.powerup(), inputs(1, 0))[0]
        for _ in range(count):
            state = c.step(state, inputs(0, 1))[0]
        state = c.step(state, inputs(rst, en))[0]
        rows[count, rst, en] = c.step(state, 0)[1]["count"]
    return rows


def lean_table(name, rows):
    lines = [f"def {name} (q : Fin 4) (rst en : Bool) : Fin 4 :=", "  match rst, en with"]
    booleans = ("false", "true")
    for rst, en in product(range(2), repeat=2):
        values = ", ".join(str(rows[q, rst, en]) for q in range(4))
        lines.append(f"  | {booleans[rst]}, {booleans[en]} => (#v[{values}] : Vector (Fin 4) 4).get q")
    return "\n".join(lines)


def audit(output):
    for theorem in ["Counter.after_reset", "Counter.wrapping_disagrees"]:
        match = re.search(rf"'{re.escape(theorem)}' (?:does not depend on any axioms|depends on axioms: \[([^\]]*)\])", output)
        if not match:
            raise ValueError(f"missing axiom report for {theorem}")
        used = {a.strip() for a in (match[1] or "").split(",") if a.strip()}
        if used - {"propext", "Quot.sound", "Classical.choice"}:
            raise ValueError(f"unexpected axioms for {theorem}: {used}")


def verify(work):
    for src in [HERE.parent / "lean-toolchain", HERE.parent / "Refinement.lean",
                HERE / "counter.sv", HERE / "Counter.lean", HERE / "replay_tb.sv"]:
        shutil.copyfile(src, work / src.name)
    good, bad = extract(work, 0), extract(work, 1)
    (work / "Imported.lean").write_text("namespace Imported\n\n" + lean_table("saturating", good)
                                        + "\n\n" + lean_table("wrapping", bad) + "\n\nend Imported\n")
    (work / "rows.txt").write_text("".join(f"{q} {r} {e} {good[q,r,e]} {bad[q,r,e]}\n" for q, r, e in KEYS))

    for module in ["Refinement", "Imported", "Counter"]:
        output = run(work, "lean", "-DwarningAsError=true", "-o", f"{module}.olean", f"{module}.lean")
        if module == "Counter":
            audit(output)
            (work / "axioms.log").write_text(output)
        run(work, "leanchecker", module)
    output = run(work, "lean", "--run", "Counter.lean")
    witness = re.findall(r"^WITNESS ([01] [01] [0-3] [0-3])$", output, re.M)
    if not witness:
        raise ValueError("no checked counterexample available for replay")
    (work / "witness.txt").write_text("\n".join(witness) + "\n")
    base_flags = Tools(work, 60).ivflags
    run(work, "iverilog", *base_flags, "-g2012", "-s", "replay_tb", "-o", "replay.vvp", "counter.sv", "replay_tb.sv")
    replay = run(work, "vvp", "replay.vvp")
    (work / "replay.log").write_text(replay)
    return {
        "rtl_sha256": hashlib.sha256((work / "counter.sv").read_bytes()).hexdigest(),
        "contract_and_proof_sha256": hashlib.sha256((work / "Counter.lean").read_bytes()).hexdigest(),
        "tools": [run(work, "lean", "--version").strip(), run(work, "yosys", "-V").strip(),
                  run(work, "iverilog", *base_flags, "-V").splitlines()[0]],
        "scope": "2-bit count, two-state inputs, one rising-edge clock, synchronous reset",
        "transition_rows_replayed_per_configuration": len(KEYS),
        "results": [
            {"WRAP": 0, "status": "PROVED", "theorem": "Counter.after_reset"},
            {"WRAP": 1, "status": "BUG", "theorem": "Counter.wrapping_disagrees",
             "witness": "witness.txt", "rtl_replay": "replay.log"},
        ],
    }


def main():
    work = Path(tempfile.mkdtemp(prefix="lean-counter-"))
    print(f"Evidence: {work}", flush=True)
    try:
        result = verify(work)
    except (OSError, RuntimeError, ValueError, KeyError) as error:
        (work / "result.json").write_text(json.dumps({"status": "OPEN", "reason": str(error)}, indent=2) + "\n")
        print(f"OPEN  {error}", file=sys.stderr)
        return 1
    (work / "result.json").write_text(json.dumps(result, indent=2) + "\n")
    replay = (work / "replay.log").read_text()
    print(replay.rstrip())
    print("PROVED  WRAP=0  post-reset count agrees on all finite input traces")
    print("BUG     WRAP=1  saturation violation confirmed on the original RTL")
    return 0


if __name__ == "__main__":
    sys.exit(main())
