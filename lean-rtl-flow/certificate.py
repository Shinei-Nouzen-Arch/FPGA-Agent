"""Generate executable Lean machines and discharge their refinement obligations."""
import re
import shutil

from frontend import ROOT
from search import state_relations


def balanced(items, op, empty):
    items = list(items)
    if not items:
        return empty
    while len(items) > 1:
        pairs = [f"({a} {op} {b})" for a, b in zip(items[::2], items[1::2])]
        items = pairs + (items[-1:] if len(items) % 2 else [])
    return items[0]


def model(name, c, output_names):
    n, w = max(1, len(c.registers)), max(1, len(c.inputs))
    bus = [b for p in output_names for b in c.outputs[p]]
    lines = [f"def {name} (s : BitVec {n}) (x : BitVec {w}) : BitVec {n} × BitVec {len(bus)} :="]
    nodes = ["false", *(f"(x.getLsbD {i})" for i in range(len(c.inputs))),
             *(f"(s.getLsbD {i})" for i in range(len(c.registers)))]
    def lookup(lit):
        if lit < 2:
            return "true" if lit else "false"
        symbol = nodes[lit // 2]
        return f"(!{symbol})" if lit % 2 else symbol

    for i, (a, b) in enumerate(c.gates):
        lines.append(f"  let g{i} := {lookup(a)} && {lookup(b)}")
        nodes.append(f"g{i}")
    def vector(values):
        return balanced([f"(BitVec.ofBool {lookup(v)})" for v in reversed(values)], "++", "(0 : BitVec 1)")
    lines.append(f"  ({vector(c.next_bits)}, {vector(bus)})")
    return "\n".join(lines)


def emit_models(tools, dut, spec, masks, reset_bit, lean_contract=None):
    ports = list(dut.outputs)
    src = ["import Refinement"]
    if lean_contract:
        src += ["import LeanContract"]
    src += ["namespace Extracted", "set_option linter.unusedVariables false",
            "set_option maxRecDepth 65536", model("impl", dut, ports)]
    if lean_contract:
        src += [lean_contract.definition(dut.inputs), model("tableRef", spec, ports)]
    else:
        src += [model("refModel", spec, [*ports, *masks.values()])]
    w = max(1, len(dut.inputs))
    reset_expr = "x"
    if reset_bit:
        i, value = reset_bit
        reset_expr = f"x ||| {1 << i}" if value else f"x &&& {(1 << w)-1-(1 << i)}"
    src.append(f"def resetInput (x : BitVec {w}) := {reset_expr}")
    for label, c in [("impl", dut), ("refModel", spec)]:
        n = max(1, len(c.registers))
        known = sum(1 << j for j in c.init)
        init = sum(v << j for j, v in c.init.items())
        q = f"((s &&& {((1 << n)-1) ^ known}) ||| {init})" if known else "s"
        boot = f"({label} {q} (resetInput x)).1" if reset_bit else q
        src.append(f"def boot_{label} (s : BitVec {n}) (x : BitVec {w}) : BitVec {n} := {boot}")
    a, b = max(1, len(dut.registers)), max(1, len(spec.registers))
    src += [f"abbrev PairState := BitVec {a} × BitVec {b}",
            f"def step (p : PairState) (x : BitVec {w}) : PairState := ((impl p.1 x).1, (refModel p.2 x).1)"]
    total = sum(len(dut.outputs[p]) for p in ports)
    offset, conditions = 0, []
    for p in ports:
        size = len(dut.outputs[p])
        same = f"(l.extractLsb' {offset} {size} = r.extractLsb' {offset} {size})"
        if p in masks:
            j = total + list(masks).index(p)
            same = f"(r.getLsbD {j} = true → {same})"
        conditions.append(same)
        offset += size
    src.append(f"def agrees (p : PairState) (x : BitVec {w}) : Prop :=\n"
               f"  let l := (impl p.1 x).2\n  let r := (refModel p.2 x).2\n  {balanced(conditions, '∧', 'True')}")
    (tools.work / "Extracted.lean").write_text("\n\n".join(src) + "\n\nend Extracted\n")
    for source in ["Refinement.lean", "ProofAudit.lean"]:
        shutil.copyfile(ROOT / source, tools.work / source)


def check_models(tools):
    for mod in ["Refinement", "ProofAudit", "Extracted"]:
        if mod in tools.checked_models:
            continue
        tools.run(["lean", "-DwarningAsError=true", "-o", f"{mod}.olean", f"{mod}.lean"], log=f"{mod}.log")
        tools.run(["leanchecker", mod], log=f"{mod}-recheck.log")
        tools.checked_models.add(mod)


def native_defs(tools):
    return ", Contract.step, Contract.stateBits" if (tools.work / "LeanContract.lean").is_file() else ""


def certify_bridge(tools, dut, spec):
    check_models(tools)
    w, n = max(1, len(dut.inputs)), max(1, len(spec.registers))
    code = f"""import Extracted
import Std.Tactic.BVDecide
import ProofAudit
open Extracted
set_option maxRecDepth 65536
set_option maxHeartbeats 4000000
set_option linter.unusedSimpArgs false
namespace NativeBridge
theorem step_eq (s : BitVec {n}) (x : BitVec {w}) : tableRef s x = refModel s x := by
  first
  | simp only [tableRef, refModel, Contract.step, Contract.stateBits] <;> bv_decide
  | decide +revert
#print axioms step_eq
#audit_rtl_proof step_eq
end NativeBridge
"""
    (tools.work / "NativeBridge.lean").write_text(code)
    tools.run(["lean", "-DwarningAsError=true", "-o", "NativeBridge.olean", "NativeBridge.lean"], log="lean-bridge.log")
    tools.run(["leanchecker", "NativeBridge"], log="lean-bridge-recheck.log")
    return "NativeBridge.step_eq"


def certify_witness(tools, trace, starts, reset_bit, index):
    check_models(tools)
    begin = int(reset_bit is not None)
    boot = trace[0] if reset_bit else 0
    prefix = ", ".join(map(str, trace[begin:index]))
    a, b = starts
    code = f"""import Extracted
import ProofAudit
open Extracted
set_option maxRecDepth 65536
set_option maxHeartbeats 4000000
namespace Witness
theorem mismatch :
    ¬ agrees ([{prefix}].foldl step (boot_impl {a} {boot}, boot_refModel {b} {boot})) {trace[index]} := by
  unfold agrees
  decide
#print axioms mismatch
#audit_rtl_proof mismatch
end Witness
"""
    (tools.work / "Witness.lean").write_text(code)
    tools.run(["lean", "-DwarningAsError=true", "-o", "Witness.olean", "Witness.lean"], log="witness-lean.log")
    tools.run(["leanchecker", "Witness"], log="witness-recheck.log")
    return "Witness.mismatch"


def certify_bound(tools, dut, spec, depth):
    a, b, w = max(1, len(dut.registers)), max(1, len(spec.registers)), max(1, len(dut.inputs))
    names = [f"x{i}" for i in range(depth)]
    source = f"""import Extracted
import ProofAudit
import Std.Tactic.BVDecide
open Extracted RTLFlow
set_option maxRecDepth 65536
set_option maxHeartbeats 4000000
namespace Bounded
theorem horizon (a : BitVec {a}) (b : BitVec {b}) (boot {' '.join(names)} : BitVec {w}) :
    safeTrace step agrees (boot_impl a boot, boot_refModel b boot) [{', '.join(names)}] := by
  simp only [safeTrace, step, agrees, boot_impl, boot_refModel, resetInput, impl, refModel{native_defs(tools)},
    Prod.fst, Prod.snd, and_true] <;> bv_decide
#print axioms horizon
#audit_rtl_proof horizon
end Bounded
"""
    (tools.work / "Bounded.lean").write_text(source)
    tools.run(["lean", "-o", "Bounded.olean", "Bounded.lean"], log="bounded-lean.log")
    tools.run(["leanchecker", "Bounded"], log="bounded-recheck.log")
    return "Bounded.horizon"


def certify(tools, dut, spec, reset_bit):
    check_models(tools)
    a, b, w = max(1, len(dut.registers)), max(1, len(spec.registers)), max(1, len(dut.inputs))
    checked = []
    for attempt, (strategy, pairs) in enumerate(state_relations(dut, spec, reset_bit)):
        if strategy == "reachable_pairs":
            condition = balanced([f"(p.1 = {l} ∧ p.2 = {r})" for l, r in pairs], "∨", "False")
        elif a == b and pairs and pairs == [(i, i) for i in range(a)]:
            condition = "p.1 = p.2"
        else:
            condition = balanced([f"(p.1.getLsbD {l} = p.2.getLsbD {r})" for l, r in pairs], "∧", "True")
        # Evaluate small universal goals directly in the kernel. Bit-blast wide goals.
        logic = "first | rfl | trivial | "
        if a + b + w <= 9:
            logic += "(simp only [inv, agrees] at * <;> decide +revert) | "
        logic += (f"(simp only [inv, step, agrees, boot_impl, boot_refModel, resetInput, impl, refModel{native_defs(tools)}, "
                  "Prod.fst, Prod.snd] at * <;> bv_decide)")
        code = f"""import Extracted
import ProofAudit
import Std.Tactic.BVDecide
open Extracted RTLFlow
set_option linter.unusedVariables false
set_option linter.unusedSimpArgs false
set_option maxRecDepth 65536
set_option maxHeartbeats 4000000
namespace Certificate
def inv (p : PairState) : Prop := {condition}
theorem initial (a : BitVec {a}) (b : BitVec {b}) (x : BitVec {w}) :
    inv (boot_impl a x, boot_refModel b x) := by
  {logic}
theorem advance (a : BitVec {a}) (b : BitVec {b}) (x : BitVec {w}) (h : inv (a,b)) :
    inv (step (a,b) x) := by
  {logic}
theorem observe (a : BitVec {a}) (b : BitVec {b}) (x : BitVec {w}) (h : inv (a,b)) :
    agrees (a,b) x := by
  {logic}
theorem all_traces (a : BitVec {a}) (b : BitVec {b}) (boot : BitVec {w}) (inputs : List (BitVec {w})) :
    safeTrace step agrees (boot_impl a boot, boot_refModel b boot) inputs :=
  invariant_trace step agrees inv (fun p x => advance p.1 p.2 x)
    (fun p x => observe p.1 p.2 x) _ inputs (initial a b boot)
#print axioms all_traces
#audit_rtl_proof all_traces
end Certificate
"""
        (tools.work / "Certificate.lean").write_text(code)
        log = f"certificate-{attempt}.log"
        checked.append({"strategy": strategy, "log": log})
        try:
            report = tools.run(["lean", "-DwarningAsError=true", "-o", "Certificate.olean", "Certificate.lean"], log=log)
        except (RuntimeError, TimeoutError):
            continue
        audit = re.search(r"audited native LRAT evaluations: (\d+)", report.stdout)
        if not audit:
            raise RuntimeError("the final theorem has no axiom audit")
        tools.run(["leanchecker", "Certificate"], log="kernel-recheck.log")
        return {"theorem": "Certificate.all_traces", "strategy": strategy, "native_lrat_evaluations": int(audit[1]),
                "attempts": checked}
    return {"attempts": checked}
