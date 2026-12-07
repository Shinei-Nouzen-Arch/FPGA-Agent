"""Verify an RTL design against an independent specification."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import tempfile
import sys
from graphlib import CycleError

sys.dont_write_bytecode = True
from certificate import certify, certify_bound, certify_bridge, certify_witness, emit_models
from frontend import Tools, get_reset, identifier, render_contract, specification, width
from lean_spec import LeanSpec
from netlist import asynchronous_reset, clock_of, import_circuit
from prose import formalize
from search import bounded_search
from validation import controls, replay, validate_import


def overrides(values):
    result = {}
    for item in values:
        name, sep, value = item.partition("=")
        if not sep:
            raise ValueError(f"expected NAME=integer: {item}")
        result[identifier(name)] = int(value, 0)
    return result


def sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def verify(args, tools, report):
    work = tools.work
    file = args.files[-1].resolve()
    rtl_files = [f.resolve() for f in args.files[:-1]]
    incs = [p.resolve() for p in args.include]
    ref_files = [p.resolve() for p in args.ref_file]
    report.update(rtl_sources=[{"path": str(p), "sha256": sha(p)} for p in rtl_files],
                  specification_file=str(file), specification_sha256=sha(file),
                  reference_sources=[{"path": str(p), "sha256": sha(p)} for p in ref_files],
                  include_dirs=list(map(str, incs)), defines=["SYNTHESIS", *args.define])
    kind, contract, text = specification(file)
    if not isinstance(contract, dict):
        raise ValueError("the specification must be a mapping")
    (work / ("input-spec" + file.suffix)).write_bytes(file.read_bytes())
    tools.preprocess(rtl_files, "dut", incs, args.define)
    params = {**contract.get("parameters", {}), **overrides(args.param)}
    dutname, raw = tools.elaborate("dut", args.top or contract.get("top"), params)
    ports = raw["ports"]
    clock = clock_of(raw)
    origin = kind
    if kind == "prose":
        contract, origin = formalize(text, ports, args.nl_model, tools.timeout)
        kind = "contract"
    reset_text = args.reset if args.reset is not None else contract.get("reset")
    if reset_text is None:
        reset_text = asynchronous_reset(raw)
    masks = {}
    lean_contract = None
    rparams = overrides(args.ref_param)
    if kind in {"contract", "lean"} and (rparams or args.spec_top or args.ref_file):
        raise ValueError("--ref-param, --ref-file and --spec-top apply to HDL reference modules")
    if kind == "lean":
        lean_contract = LeanSpec.read(tools, file, ports, clock)
        names = lean_contract.outputs
        (work / "reference.sv").write_text(lean_contract.hdl(ports, clock))
        reftop = "flow_reference"
    elif kind == "contract":
        declared = contract.get("clock")
        if declared:
            edge = contract.get("edge", clock[1] if clock else "posedge")
            if (edge not in {"posedge", "negedge"} or ports.get(declared, {}).get("direction") != "input"
                    or width(ports[declared]) != 1 or (clock and clock != (declared, edge))):
                raise ValueError("contract clock/edge does not match the RTL")
            clock = declared, edge
        elif "edge" in contract:
            raise ValueError("edge requires a clock declaration")
        ref, names, masks = render_contract(contract, ports, clock, get_reset(reset_text, ports, bool(clock)))
        (work / "executable-spec.json").write_text(json.dumps(contract, ensure_ascii=False, indent=2) + "\n")
        (work / "reference.sv").write_text(ref)
        reftop = "flow_reference"
    else:
        if kind == "embedded":
            file = work / "embedded-spec.sv"
            file.write_text(text)
        tools.preprocess([file, *ref_files], "reference", incs, args.define)
        reftop = args.spec_top
    refname, refraw = tools.elaborate("reference", reftop, rparams)
    refclock = clock_of(refraw)
    if clock and refclock and clock != refclock:
        raise ValueError(f"DUT and reference clock domains differ: {clock}, {refclock}")
    clock = clock or refclock
    if kind not in {"contract", "lean"}:
        names = sorted(p for p, port in refraw["ports"].items() if port["direction"] == "output")
    if not names:
        raise ValueError("reference specifies no observable output")
    for p, port in refraw["ports"].items():
        if p in masks.values():
            continue
        other = ports.get(p)
        if not other or other["direction"] != port["direction"] or width(other) != width(port):
            raise ValueError(f"reference port {p} does not match a DUT port of the same direction and width")
    reset = get_reset(reset_text if reset_text is not None else asynchronous_reset(refraw), ports, bool(clock))
    clk = clock[0] if clock else None
    if reset and (not clock or reset[0] == clk):
        raise ValueError("reset requires a clock and a distinct reset port")
    dut = import_circuit(raw, ports, names, clk, reset)
    ref_gate = import_circuit(refraw, ports, [*names, *masks.values()], clk, reset)
    spec = lean_contract.symbolic(refraw["ports"], dut.inputs) if lean_contract else ref_gate
    reset_bit = (dut.inputs.index((reset[0], 0)), reset[1]) if reset else None
    systems = [("dut", dutname, dut, params), ("reference", refname, spec, rparams)]
    layout = {side: {"registers_lsb_first": c.registers, "known_initial_bits": c.init,
                     "output_widths": {p: len(v) for p, v in c.outputs.items()}}
              for side, _, c, _ in systems}
    (work / "model-layout.json").write_text(json.dumps(layout, indent=2) + "\n")
    report.update(top=dutname, reference_top=refname, specification=origin, parameters=params,
                  reference_parameters=rparams, clock=clock, initial_reset=reset, observed_ports=names, masks=masks,
                  input_layout_lsb_first=dut.inputs, rtl_sha256=sha(work / "dut.sv"),
                  reference_sha256=sha(work / "reference.sv"),
                  state_bits=[len(c.registers) for c in (dut, spec)], gates=[len(c.gates) for c in (dut, spec)])
    report["versions"] = {
        "yosys": tools.run(["yosys", "-V"]).stdout.strip(),
        "cadical": tools.run(["cadical", "--version"]).stdout.strip(),
        "lean": tools.run(["lean", "--version"]).stdout.strip(),
        "iverilog": tools.run(["iverilog", *tools.ivflags, "-V"]).stdout.splitlines()[0],
    }
    emit_models(tools, dut, spec, masks, reset_bit, lean_contract)
    validate_import(tools, raw, dut, "dut", clk)
    validate_import(tools, refraw, ref_gate, "reference", clk)
    if lean_contract:
        report["lean_reference_bridge"] = certify_bridge(tools, dut, spec)
    report["translation_check"] = "both normalized netlists match every extracted next-state and observation bit for all binary state/input assignments"
    depth = args.depth if clock else 1
    witness, covers = bounded_search(tools, dut, spec, masks, reset_bit, depth)
    report.update(depth=depth, guard_reachable_within_depth=covers)
    if witness:
        trace, a, b = witness
        mismatch = replay(tools, systems, masks, clock, reset_bit, trace, (a, b), "witness")
        if not mismatch:
            raise ValueError("symbolic difference was not confirmed on known bits by original RTL replay; see witness.json")
        report.update(status="BUG", first_difference=mismatch, witness="witness.json")
        try:
            report["lean_witness"] = certify_witness(tools, trace, (a, b), reset_bit, mismatch["frame"])
        except (OSError, RuntimeError) as e:
            report["lean_witness_pending"] = str(e)
        return
    trace = controls(dut, reset_bit)
    diff = replay(tools, systems, masks, clock, reset_bit, trace, (dut.powerup(), spec.powerup()), "crosscheck")
    if diff:
        trace = trace[:diff["frame"] + 1]
        confirmed = replay(tools, systems, masks, clock, reset_bit, trace, (dut.powerup(), spec.powerup()), "witness")
        if confirmed != diff:
            raise ValueError("the original source mismatch did not repeat on the recorded prefix")
        report.update(status="BUG", first_difference=diff, witness="witness.json")
        try:
            report["lean_witness"] = certify_witness(tools, trace, (dut.powerup(), spec.powerup()), reset_bit, diff["frame"])
        except (OSError, RuntimeError) as e:
            report["lean_witness_pending"] = str(e)
        return
    if not all(covers.values()):
        raise ValueError("some requested observation guards were never reachable within the search depth")
    proof = certify(tools, dut, spec, reset_bit)
    report.update(proof=proof, status="PROVED" if "theorem" in proof else "BOUNDED")
    if report["status"] == "BOUNDED":
        try:
            report["lean_bound"] = certify_bound(tools, dut, spec, depth)
        except (OSError, RuntimeError) as e:
            report["lean_bound_pending"] = str(e)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("files", nargs="+", type=Path, metavar="FILE", help="RTL source(s), then the specification file")
    parser.add_argument("--top", help="DUT top (automatically elaborated by Yosys if omitted)")
    parser.add_argument("--spec-top", help="top of a reference HDL specification")
    parser.add_argument("--ref-file", type=Path, action="append", default=[], help="additional reference HDL source")
    parser.add_argument("--param", action="append", default=[], help="DUT parameter NAME=integer")
    parser.add_argument("--ref-param", action="append", default=[], help="reference parameter NAME=integer")
    parser.add_argument("-I", "--include", action="append", type=Path, default=[])
    parser.add_argument("-D", "--define", action="append", default=[])
    parser.add_argument("--reset", help="initial reset pulse PORT=0, PORT=1, or none")
    parser.add_argument("--depth", type=int, default=8, help="arbitrary-input observations after the initial reset")
    parser.add_argument("--timeout", type=int, default=60, help="seconds per external tool invocation")
    parser.add_argument("--out", type=Path, help="parent directory for a new independent evidence directory")
    parser.add_argument("--nl-model", default=os.environ.get("RTL_FLOW_NL_MODEL"), help="local Ollama model for free prose")
    args = parser.parse_args()
    if len(args.files) < 2 or min(args.depth, args.timeout) < 1:
        parser.error("supply RTL and specification files, positive depth and timeout")
    if args.out:
        args.out.mkdir(parents=True, exist_ok=True)
    work = Path(tempfile.mkdtemp(prefix="rtl-proof-", dir=args.out)).resolve()
    print(f"Evidence: {work}", flush=True)
    report = {"status": "OPEN"}
    try:
        tools = Tools(work, args.timeout)
        verify(args, tools, report)
    except (OSError, ValueError, KeyError, TypeError, RuntimeError, CycleError) as e:
        report.update(status="OPEN", reason=str(e))
    (work / "result.json").write_text(json.dumps(report, indent=2, ensure_ascii=False) + "\n")
    print(report["status"], report.get("first_difference", report.get("reason", report.get("observed_ports", ""))))
    return {"PROVED": 0, "BUG": 1, "BOUNDED": 2, "OPEN": 3}[report["status"]]


if __name__ == "__main__":
    raise SystemExit(main())
