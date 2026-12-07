"""Symbolically validate each imported step and replay port observations on source HDL."""
from itertools import count
import json
import random
import re

from frontend import width
from netlist import FF


def validate_import(tools, module, c, side, clock):
    cells, regs = {}, {}
    ids = [b for n in module["netnames"].values() for b in n["bits"] if isinstance(b, int)]
    ids.extend(b for cell in module["cells"].values() for bus in cell["connections"].values()
               for b in bus if isinstance(b, int))
    new = count(max(ids, default=1) + 1).__next__
    unknowns = []
    def arbitrary(bit):
        if bit != "x":
            return bit
        unknowns.append(new())
        return unknowns[-1]
    for name, cell in module["cells"].items():
        cell = {**cell, "connections": {p: [arbitrary(b) for b in bus] if cell["port_directions"][p] == "input" else bus
                                        for p, bus in cell["connections"].items()}}
        if ff := FF.fullmatch(cell["type"]):
            regs[cell["connections"]["Q"][0]] = (ff, cell["connections"])
        elif cell["type"] != "$scopeinfo":
            cells[name] = cell
    def gate(kind, args):
        n = new()
        args = {**args, "Y": [n]}
        cells[f"$flow_cut_{n}"] = {"type": kind, "parameters": {}, "attributes": {}, "hide_name": 1,
            "port_directions": {p: "output" if p == "Y" else "input" for p in args}, "connections": args}
        return n

    # Cut storage only. Leave every original combinational cell in the physical side.
    order = c.qpins + sorted(regs.keys() - set(c.qpins))
    raw = [new() for _ in order] or [new()]
    ds = {}
    for j, q in enumerate(order):
        ff, p = regs[q]
        d, drive = p["D"][0], raw[j]
        if ff[2]:
            def reset_mux(v):
                a, b = (v, ff[3]) if ff[2] == "P" else (ff[3], v)
                return gate("$_MUX_", {"S": p["R"], "A": [a], "B": [b]})
            drive, d = reset_mux(drive), reset_mux(d)
        cells[f"$flow_state_{j}"] = {"type": "$_BUF_", "hide_name": 1, "parameters": {}, "attributes": {},
            "port_directions": {"A": "input", "Y": "output"}, "connections": {"A": [drive], "Y": [q]}}
        ds[q] = d
    ports = module["ports"]
    primary = [ports[p]["bits"][i] if p in ports else new() for p, i in c.inputs] or [new()]
    observed = [arbitrary(bit) for p in c.outputs for bit in ports[p]["bits"]] + [ds[q] for q in c.qpins]
    clock_wire = ports[clock]["bits"] if clock in ports else [new()]
    buses = {"pins": primary, "state": raw, "clock_pin": clock_wire, "z": observed}
    if unknowns:
        buses["unknowns"] = unknowns
    physical = {"attributes": {}, "ports": {p: {"direction": "output" if p == "z" else "input", "bits": v}
                for p, v in buses.items()}, "netnames": {p: {"hide_name": 0, "attributes": {}, "bits": v}
                for p, v in buses.items()}, "cells": cells}
    (tools.work / f"{side}-cut.json").write_text(json.dumps({"modules": {"physical": physical}}))
    pins = [f"{'output' if p == 'z' else 'input'} [{len(v)-1}:0] {p}" for p, v in buses.items()]
    lines = ["module imported(" + ", ".join(pins) + ");"]
    names = ["1'b0", *(f"pins[{i}]" for i in range(len(c.inputs))), *(f"state[{i}]" for i in range(len(c.qpins)))]
    def expr(lit):
        return ("~" if lit % 2 else "") + names[lit // 2]
    for i, (a, b) in enumerate(c.gates):
        lines.append(f"wire g{i} = {expr(a)} & {expr(b)};")
        names.append(f"g{i}")
    outputs = [v for bus in c.outputs.values() for v in bus] + c.next_bits
    lines += ["assign z = {" + ", ".join(expr(v) for v in reversed(outputs)) + "};", "endmodule"]
    (tools.work / f"{side}-view.v").write_text("\n".join(lines) + "\n")
    script = (f"read_json {side}-cut.json; read_verilog {side}-view.v; "
              "miter -equiv -flatten physical imported check_step; hierarchy -top check_step; opt; "
              "sat -verify -prove trigger 0")
    try:
        result = tools.run(["yosys", "-Q", "-T", "-p", script], log=f"{side}-translation-proof.log")
    except RuntimeError as e:
        if unknowns and "proof did fail" in str(e):
            raise ValueError(f"{side}: one-step output or next state depends on an X/Z choice; see {side}-translation-proof.log") from e
        raise
    if "no model found: SUCCESS" not in result.stdout:
        raise RuntimeError(f"one-step import check did not finish for {side}")


def controls(c, reset_bit):
    n = len(c.inputs)
    rng = random.Random(123)
    items = list(range(1 << n)) if n <= 6 else [0, (1 << n)-1, *(rng.getrandbits(n) for _ in range(30))]
    if reset_bit:
        index, active = reset_bit
        items.insert(0, active << index)
    return items


def simulate(tools, side, top, c, params, clock, trace, kind):
    w = max(1, len(c.inputs))
    lines = ["module flow_tb;", "reg clock_pin;", f"reg [{w-1}:0] stimulus;"]
    indexes = {pair: i for i, pair in enumerate(c.inputs)}
    conns = []
    for name, port in c.ports.items():
        n = width(port)
        if name in c.outputs:
            sig = f"observed_{len(conns)}"
            lines.append(f"wire [{n-1}:0] {sig};")
        elif port["direction"] == "output":
            continue
        elif clock and name == clock[0]:
            sig = "clock_pin"
        else:
            sig = f"stimulus[{indexes[name, 0]} +: {n}]"
        conns.append((name, sig))
    overrides = (" #(" + ", ".join(f".{p}({v})" for p, v in params.items()) + ")") if params else ""
    lines.append(f"{top}{overrides} unit(" + ", ".join(f".{p}({s})" for p, s in conns) + ");")
    outs = [dict(conns)[p] for p in c.outputs]
    idle = int(bool(clock and clock[1] == "negedge"))
    lines += ["integer cycle;", "initial begin", f"  clock_pin = {idle};"]
    if kind == "witness":
        lines.append(f'  $dumpfile("{side}-witness.vcd"); $dumpvars(1,flow_tb);')
    lines += [f"  for (cycle=0; cycle<{len(trace)}; cycle=cycle+1) begin", "    case (cycle)"]
    lines += [f"      {j}: stimulus = {w}'h{x:x};" for j, x in enumerate(trace)]
    lines += ["    endcase", "    #2;", '    $display("FRAME %0d ' + " ".join("%b" for _ in outs)
              + '", cycle, ' + ", ".join(outs) + ");",
              f"    #1 clock_pin={1-idle}; #2 clock_pin={idle}; #1;", "  end", "  $finish;", "end", "endmodule"]
    tb = f"{side}-{kind}-tb.sv"
    (tools.work / tb).write_text("\n".join(lines) + "\n")
    binary = f"{side}-{kind}.vvp"
    tools.run(["iverilog", *tools.ivflags, "-g2012", "-s", "flow_tb", "-o", binary, f"{side}.sv", tb])
    log = tools.run(["vvp", binary], log=f"{side}-{kind}.log").stdout
    frames = []
    for row in re.findall(r"^FRAME (\d+(?: [01xzXZ]+)+)$", log, re.M):
        idx, *values = row.lower().split()
        if int(idx) != len(frames):
            raise ValueError(f"unexpected simulator frame {row}")
        frames.append(dict(zip(c.outputs, values, strict=True)))
    if len(frames) != len(trace):
        raise RuntimeError("original RTL simulation ended before all observations")
    return frames


def replay(tools, systems, masks, clock, reset_bit, trace, starts, kind):
    frames, theories = [], []
    for (side, name, c, params), initial in zip(systems, starts, strict=True):
        frames.append(simulate(tools, side, name, c, params, clock, trace, kind))
        expected, state = [], initial
        for x in trace:
            state, out = c.step(state, x)
            expected.append(out)
        theories.append(expected)
    observations, first = [], None
    for j, x in enumerate(trace):
        inputs = {}
        for i, (p, bit) in enumerate(systems[0][2].inputs):
            inputs[p] = inputs.get(p, 0) | (((x >> i) & 1) << bit)
        observations.append({"frame": j, "inputs": inputs, "actual": frames[0][j], "expected": frames[1][j]})
        if j == 0 and reset_bit:
            continue
        for side, predictions in zip(frames, theories, strict=True):
            for p, v in side[j].items():
                for bit, char in enumerate(reversed(v)):
                    if char in "01" and int(char) != (predictions[j][p] >> bit & 1):
                        raise RuntimeError(f"source/import disagreement on frame {j}, port {p}, bit {bit}")
        for p in systems[0][2].outputs:
            if p in masks and frames[1][j][masks[p]] != "1":
                continue
            a, b = frames[0][j][p], frames[1][j][p]
            if first is None and any(l in "01" and r in "01" and l != r for l, r in zip(a, b, strict=True)):
                first = {"frame": j, "port": p, "actual": a, "expected": b}
    (tools.work / f"{kind}.json").write_text(json.dumps({"first_difference": first, "trace": observations}, indent=2) + "\n")
    return first
