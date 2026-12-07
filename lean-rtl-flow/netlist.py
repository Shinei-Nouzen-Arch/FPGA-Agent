"""Import Yosys' two-state gates and edge-triggered storage into a Boolean DAG."""
from dataclasses import dataclass
from graphlib import TopologicalSorter
import re


def width(port):
    return len(port["bits"])


def pack(bits):
    return sum(int(value) << i for i, value in enumerate(bits))


def bits(value, size):
    return [bool((value >> i) & 1) for i in range(size)]


class Aig:
    """Literal 0 is false. Odd literals complement the preceding even literal."""
    def __init__(self, primary_count):
        self.first = primary_count + 1
        self.gates = []
        self.cache = {}

    def land(self, a, b):
        if a == 0 or b == 0 or a == b ^ 1:
            return 0
        if a == 1 or a == b:
            return b
        if b == 1:
            return a
        key = tuple(sorted((a, b)))
        if key not in self.cache:
            self.cache[key] = 2 * (self.first + len(self.gates))
            self.gates.append(key)
        return self.cache[key]

    def mux(self, sel, a, b):
        return self.land(self.land(sel, a) ^ 1, self.land(sel ^ 1, b) ^ 1) ^ 1


@dataclass
class Circuit:
    ports: dict
    inputs: list
    registers: list
    qpins: list
    init: dict
    gates: list
    next_bits: list
    outputs: dict

    def evaluate(self, state, inputs, zero, invert, land):
        values = [zero, *inputs, *state]

        def value(lit):
            v = values[lit // 2]
            return invert(v) if lit % 2 else v

        for a, b in self.gates:
            values.append(land(value(a), value(b)))
        return ([value(v) for v in self.next_bits],
                {p: [value(v) for v in bus] for p, bus in self.outputs.items()})

    def step(self, state, inputs):
        ns, out = self.evaluate(bits(state, len(self.registers)), bits(inputs, len(self.inputs)),
                                False, lambda x: not x, lambda x, y: x and y)
        return pack(ns), {p: pack(v) for p, v in out.items()}

    def powerup(self, seed=0):
        for index, value in self.init.items():
            seed = (seed & ~(1 << index)) | (value << index)
        return seed


FF = re.compile(r"\$_DFF_([PN])(?:([PN])([01]))?_")


def clock_of(module):
    clocks = set()
    for cell in module["cells"].values():
        match = FF.fullmatch(cell["type"])
        if match:
            pin = cell["connections"]["C"]
            names = [p for p, port in module["ports"].items() if port["direction"] == "input" and port["bits"] == pin]
            if len(names) != 1:
                raise ValueError("a register clock is gated, internal, or not a scalar input")
            clocks.add((names[0], "posedge" if match[1] == "P" else "negedge"))
        elif cell["type"] not in {"$_NOT_", "$_AND_", "$scopeinfo"}:
            raise ValueError(f"unsupported cell {cell['type']} in {cell.get('attributes', {}).get('src', 'netlist')}")
    if len(clocks) > 1:
        raise ValueError(f"multiple clock domains or active edges: {sorted(clocks)}")
    return next(iter(clocks), None)


def asynchronous_reset(module):
    candidates = set()
    for cell in module["cells"].values():
        ff = FF.fullmatch(cell["type"])
        if ff and ff[2]:
            pin = cell["connections"]["R"]
            names = [p for p, port in module["ports"].items() if port["direction"] == "input" and port["bits"] == pin]
            if len(names) != 1:
                raise ValueError("asynchronous reset must be a scalar top-level input")
            candidates.add(f"{names[0]}={int(ff[2] == 'P')}")
    if len(candidates) > 1:
        raise ValueError(f"multiple asynchronous resets: {sorted(candidates)}")
    return next(iter(candidates), None)


def import_circuit(module, interface, observed, clock, reset):
    ports = module["ports"]
    if module.get("memories") or any(p["direction"] not in {"input", "output"} for p in ports.values()):
        raise ValueError("unmapped memory or bidirectional port")
    inputs = [(p, i) for p in sorted(interface) if interface[p]["direction"] == "input" and p != clock
              for i in range(width(interface[p]))]
    # validate_import frees each original X pin symbolically before accepting this choice.
    leaves = {"0": 0, "1": 1, "x": 0}
    for j, (name, bit) in enumerate(inputs):
        if name in ports:
            leaves[ports[name]["bits"][bit]] = 2 * (j + 1)
    aliases, initial = {}, {}
    for name, wire in module["netnames"].items():
        attr = wire.get("attributes", {}).get("init", "")
        for i, bit in enumerate(wire["bits"]):
            if not wire["hide_name"]:
                aliases.setdefault(bit, []).append((name, i))
            if attr and i < len(attr) and attr[-1-i] in "01":
                initial[bit] = int(attr[-1-i])

    drivers, flops = {}, {}
    for cell in module["cells"].values():
        pins, kind = cell["connections"], cell["type"]
        if kind == "$scopeinfo":
            continue
        ff = FF.fullmatch(kind)
        if ff:
            q, d = pins["Q"][0], pins["D"][0]
            ar = None
            if ff[2]:
                if not reset or ports.get(reset[0], {}).get("bits") != pins["R"] or reset[1] != int(ff[2] == "P"):
                    raise ValueError("asynchronous reset must match the declared scalar reset and polarity")
                ar = (pins["R"][0], int(ff[2] == "P"), int(ff[3]))
            flops[q] = (d, ar)
        else:
            drivers[pins["Y"][0]] = tuple(pins[p][0] for p in (("A", "B") if kind == "$_AND_" else ("A",)))

    # Follow the observed fan-in through register D pins as well as combinational wires.
    needed, pending = set(), [b for p in observed for b in ports[p]["bits"]]
    while pending:
        bit = pending.pop()
        if bit in needed or bit in leaves:
            continue
        needed.add(bit)
        if bit in flops:
            d, ar = flops[bit]
            pending.append(d)
            if ar:
                pending.append(ar[0])
        elif bit in drivers:
            pending.extend(drivers[bit])
        else:
            raise ValueError(f"undriven, X/Z, or clock-as-data bit {bit} in observed logic")
    qs = sorted(needed & flops.keys(), key=lambda q: (sorted(aliases.get(q, [])), q))
    regs = [sorted(aliases.get(q, [])) for q in qs]
    aig = Aig(len(inputs) + len(qs))

    def async_value(ar, data):
        if ar is None:
            return data
        pin, active, value = ar
        return aig.mux(leaves[pin] ^ (1 - active), value, data)

    for i, q in enumerate(qs):
        leaves[q] = async_value(flops[q][1], 2 * (1 + len(inputs) + i))
    order = TopologicalSorter({b: drivers[b] for b in needed & drivers.keys()}).static_order()
    for b in order:
        if b not in leaves:
            args = [leaves[p] for p in drivers[b]]
            leaves[b] = args[0] ^ 1 if len(args) == 1 else aig.land(*args)
    ns = [async_value(flops[q][1], leaves[flops[q][0]]) for q in qs]
    out = {p: [leaves[b] for b in ports[p]["bits"]] for p in observed}
    return Circuit(ports, inputs, regs, qs, {i: initial[q] for i, q in enumerate(qs) if q in initial},
                   aig.gates, ns, out)
