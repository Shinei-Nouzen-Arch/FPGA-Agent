"""A finite, executable Lean reference ABI with a checked bridge to symbolic search."""
from dataclasses import dataclass
import json
import shutil

from frontend import decl, width
from netlist import Aig, Circuit


MAX_ADDRESS_BITS = 10


@dataclass
class LeanSpec:
    inputs: list
    outputs: list
    state_bits: int
    pins: list
    output_bits: int
    nodes: list
    result: list

    @classmethod
    def read(cls, tools, source, ports, clock):
        work = tools.work
        shutil.copyfile(source, work / "LeanContract.lean")
        tools.run(["lean", "-DwarningAsError=true", "-o", "LeanContract.olean", "LeanContract.lean"],
                  log="lean-contract.log")
        tools.run(["leanchecker", "LeanContract"], log="lean-contract-recheck.log")
        info = ("import Lean\nimport LeanContract\ndef main : IO Unit := do\n"
                "  IO.println (Lean.toJson (Contract.inputs : List String)).compress\n"
                "  IO.println (Lean.toJson (Contract.outputs : List String)).compress\n"
                "  IO.println (Contract.stateBits : Nat)\n")
        (work / "ContractPorts.lean").write_text(info)
        lines = tools.run(["lean", "--run", "ContractPorts.lean"], log="lean-interface.log").stdout.splitlines()
        ins, outs, states = map(json.loads, lines)
        for names, direction in ((ins, "input"), (outs, "output")):
            if len(names) != len(set(names)) or any(ports.get(p, {}).get("direction") != direction for p in names):
                raise ValueError(f"Lean Contract.{direction}s contains a duplicate or mismatched port")
        if not outs or (states and not clock) or (clock and clock[0] in ins):
            raise ValueError("a Lean contract needs observable outputs, data inputs and a clock for state")
        pins = [(p, i) for p in ins for i in range(width(ports[p]))]
        ni, no = len(pins), sum(width(ports[p]) for p in outs)
        total = ni + states
        if total > MAX_ADDRESS_BITS:
            raise ValueError(f"Lean executable reference has {total} selected input + state bits; this bridge supports "
                             f"{MAX_ADDRESS_BITS}. Use a word-level TOML or reference HDL for larger contracts.")
        exporter = f"""import LeanContract
def transition : BitVec {states} → BitVec {ni} → BitVec {states} × BitVec {no} := Contract.step
def main : IO Unit := do
  for k in [:{1 << total}] do
    let (q, y) := transition (BitVec.ofNat _ (k / {1 << ni})) (BitVec.ofNat _ k)
    IO.println (q.toNat * {1 << no} + y.toNat)
"""
        (work / "ContractRows.lean").write_text(exporter)
        rows = list(map(int, tools.run(["lean", "--run", "ContractRows.lean"], log="lean-rows.log").stdout.splitlines()))
        if len(rows) != 1 << total or any(not 0 <= n < 1 << (states + no) for n in rows):
            raise ValueError("invalid Lean reference transition table")
        # Each node is a mux. IDs 0/1 are constants, and shared subfunctions have one node.
        nodes, cache, result = [], {}, []
        for bit in range(no + states):
            layer = [(row >> bit) & 1 for row in rows]
            for index in range(total):
                after = []
                for low, high in zip(layer[::2], layer[1::2]):
                    if low == high:
                        after.append(low)
                    else:
                        key = (index, low, high)
                        if key not in cache:
                            cache[key] = len(nodes) + 2
                            nodes.append(key)
                        after.append(cache[key])
                layer = after
            result.append(layer[0])
        return cls(ins, outs, states, pins, no, nodes, result)

    def hdl(self, ports, clock):
        prefix = "__flow_"
        while any(p.startswith(prefix) for p in ports):
            prefix += "_"
        q, address = prefix + "state", prefix + "address"
        pins = [f"input wire {decl(p)}{name}" for name, p in ports.items() if p["direction"] == "input"]
        pins += [f"output wire {decl(ports[p])}{p}" for p in self.outputs]
        lines = ["module flow_reference(" + ",\n  ".join(pins) + ");"]
        terms = list(reversed(self.inputs))
        if self.state_bits:
            lines.append(f"reg [{self.state_bits-1}:0] {q};")
            terms.insert(0, q)
        if terms:
            size = len(self.pins) + self.state_bits
            lines.append(f"wire [{size-1}:0] {address} = {{" + ", ".join(terms) + "};")
        symbols = ["1'b0", "1'b1"]
        for index, low, high in self.nodes:
            name = prefix + str(len(symbols))
            lines.append(f"wire {name} = {address}[{index}] ? {symbols[high]} : {symbols[low]};")
            symbols.append(name)
        def bus(ids):
            return "{" + ", ".join(symbols[i] for i in reversed(ids)) + "}"
        if self.state_bits:
            lines.append(f"always @({clock[1]} {clock[0]}) {q} <= {bus(self.result[self.output_bits:])};")
        offset = 0
        for p in self.outputs:
            n = width(ports[p])
            lines.append(f"assign {p} = {bus(self.result[offset:offset+n])};")
            offset += n
        return "\n".join([*lines, "endmodule", ""])

    def symbolic(self, ports, input_layout):
        aig = Aig(len(input_layout) + self.state_bits)
        selectors = [2 * (input_layout.index(p) + 1) for p in self.pins]
        selectors += [2 * (len(input_layout) + i + 1) for i in range(self.state_bits)]
        symbols = [0, 1]
        for index, low, high in self.nodes:
            symbols.append(aig.mux(selectors[index], symbols[high], symbols[low]))
        result = [symbols[i] for i in self.result]
        outputs, offset = {}, 0
        for p in self.outputs:
            n = width(ports[p])
            outputs[p] = result[offset:offset+n]
            offset += n
        registers = [[("Contract.state", i)] for i in range(self.state_bits)]
        return Circuit(ports, input_layout, registers, [], {}, aig.gates, result[self.output_bits:], outputs)

    def definition(self, input_layout):
        w, n = max(1, len(input_layout)), max(1, self.state_bits)
        selected = [f"(BitVec.ofBool (x.getLsbD {input_layout.index(p)}))" for p in reversed(self.pins)]
        data = " ++ ".join(selected) or "(0 : BitVec 0)"
        return (f"def refModel (s : BitVec {n}) (x : BitVec {w}) : BitVec {n} × BitVec {self.output_bits} :=\n"
                f"  let u : BitVec {len(self.pins)} := {data}\n"
                f"  let v := Contract.step (s.setWidth {self.state_bits}) u\n"
                f"  (v.1.setWidth {n}, v.2)")
