"""Symbolic bounded search and small reachable-state invariants for equivalence."""
from collections import deque
from itertools import product
import random
import re

from netlist import pack


class Formula:
    """Signed DIMACS literals. Variable 1 is fixed true."""
    def __init__(self, tools):
        self.tools = tools
        self.count = 1
        self.clauses = [(1,)]
        self.cache = {}

    def fresh(self):
        self.count += 1
        return self.count

    def land(self, a, b):
        if a == -1 or b == -1 or a == -b:
            return -1
        if a == 1 or a == b:
            return b
        if b == 1:
            return a
        key = tuple(sorted((a, b)))
        if key not in self.cache:
            z = self.fresh()
            self.cache[key] = z
            self.clauses.extend([(-z, a), (-z, b), (z, -a, -b)])
        return self.cache[key]

    def either(self, a, b):
        return -self.land(-a, -b)

    def different(self, a, b):
        return self.either(self.land(a, -b), self.land(-a, b))

    def any(self, literals):
        result = -1
        for lit in literals:
            result = self.either(result, lit)
        return result

    def solve(self, condition, label):
        path = self.tools.work / f"{label}.cnf"
        with path.open("w") as output:
            output.write(f"p cnf {self.count} {len(self.clauses)+1}\n")
            for clause in self.clauses:
                output.write(" ".join(map(str, clause)) + " 0\n")
            output.write(f"{condition} 0\n")
        result = self.tools.run(["cadical", "-q", path.name], accepted=(10, 20), log=f"{label}.sat")
        if result.returncode == 20 and "s UNSATISFIABLE" in result.stdout:
            return None
        if result.returncode != 10 or "s SATISFIABLE" not in result.stdout:
            raise RuntimeError("solver did not report a definite result")
        values = {abs(int(v)): int(v) > 0 for line in re.findall(r"^v (.*)$", result.stdout, re.M)
                  for v in line.split() if v != "0"}
        if not all(any(values.get(abs(l)) == (l > 0) for l in c) for c in [*self.clauses, (condition,)]):
            raise RuntimeError("SAT assignment does not satisfy the submitted clauses")
        return values


def bounded_search(tools, dut, spec, masks, reset_bit, depth):
    f = Formula(tools)
    def free(size):
        return [f.fresh() for _ in range(size)]

    def initial(c):
        return [(1 if c.init[i] else -1) if i in c.init else f.fresh() for i in range(len(c.registers))]

    def tick(c, s, x):
        return c.evaluate(s, x, -1, int.__neg__, f.land)

    initial_a, initial_b = initial(dut), initial(spec)
    a, b = initial_a, initial_b
    frames, mismatches = [], []
    guards = {p: [] for p in masks}
    if reset_bit:
        x = free(len(dut.inputs))
        x[reset_bit[0]] = 1 if reset_bit[1] else -1
        frames.append(x)
        a, _ = tick(dut, a, x)
        b, _ = tick(spec, b, x)
    for _ in range(depth):
        x = free(len(dut.inputs))
        frames.append(x)
        a, left = tick(dut, a, x)
        b, right = tick(spec, b, x)
        mismatch = []
        for p in dut.outputs:
            diff = f.any(f.different(m, n) for m, n in zip(left[p], right[p], strict=True))
            if p in masks:
                guard = right[masks[p]][0]
                guards[p].append(guard)
                diff = f.land(guard, diff)
            mismatch.append(diff)
        mismatches.append(f.any(mismatch))
    query = f.any(mismatches)
    model = f.solve(query, "bounded")
    if model is None:
        covered = {p: f.solve(f.any(seq), f"cover-{j}") is not None for j, (p, seq) in enumerate(guards.items())}
        return None, covered

    def true_in(m, lit):
        return m.get(abs(lit), False) == (lit > 0)

    # Find the shortest violating prefix under the same reset and input assumptions.
    lo = 0
    first = next(i for i, lit in enumerate(mismatches) if true_in(model, lit))
    while lo < first:
        mid = (lo + first) // 2
        shorter = f.solve(f.any(mismatches[:mid+1]), f"prefix-{mid+1}")
        if shorter is None:
            lo = mid + 1
        else:
            model = shorter
            first = next(i for i, lit in enumerate(mismatches) if true_in(model, lit))
    def val(lit):
        return true_in(model, lit)
    trace = [pack(map(val, x)) for x in frames[:first + 1 + int(reset_bit is not None)]]
    return (trace, pack(map(val, initial_a)), pack(map(val, initial_b))), {}


def state_relations(dut, spec, reset_bit):
    left, right = dut.registers, spec.registers
    index = {name: n for n, aliases in enumerate(right) for name in aliases}
    matched = sorted({(n, index[name]) for n, aliases in enumerate(left) for name in aliases if name in index})
    identity = list(zip(range(len(left)), range(len(right)))) if len(left) == len(right) else []
    # Simulation suggests correspondences even after registers are renamed/reordered.
    # The proof independently checks each suggestion for all states and inputs.
    rng = random.Random(19)
    a, b = dut.powerup(), spec.powerup()
    if reset_bit:
        x = reset_bit[1] << reset_bit[0]
        a, b = dut.step(a, x)[0], spec.step(b, x)[0]
    sig_a, sig_b = [0] * len(left), [0] * len(right)
    for _ in range(72):
        x = rng.getrandbits(len(dut.inputs))
        if reset_bit and rng.randrange(10) != 0:
            j, level = reset_bit
            x = (x & ~(1 << j)) | ((1 - level) << j)
        a, b = dut.step(a, x)[0], spec.step(b, x)[0]
        for sig, v in ((sig_a, a), (sig_b, b)):
            for i in range(len(sig)):
                sig[i] = sig[i] * 2 + ((v >> i) & 1)
    def unique(values):
        lookup = {}
        for i, value in enumerate(values):
            lookup[value] = i if value not in lookup else None
        return lookup
    aa, bb = unique(sig_a), unique(sig_b)
    inferred = sorted((i, bb[v]) for v, i in aa.items() if i is not None and bb.get(v) is not None)
    candidates = [("simulation_matched_bits", inferred), ("aligned_bits", matched), ("aligned_bits", identity)]
    yielded = []
    for kind, mapping in [*((kind, m) for kind, m in candidates if m), ("observable_only", [])]:
        if mapping not in yielded:
            yielded.append(mapping)
            yield kind, mapping

    # This proposes an invariant for small, differently encoded machines. Lean checks
    # initialization and closure independently of the enumeration.
    free_initial = len(left) + len(right) - len(dut.init) - len(spec.init)
    if free_initial + len(dut.inputs) > 14:
        return
    def starts(c):
        return {c.powerup(pack_at) for pack_at in _initial_values(c)}

    vectors = range(1 << len(dut.inputs))
    pairs = set(product(starts(dut), starts(spec)))
    if reset_bit:
        idx, value = reset_bit
        pairs = {(dut.step(a, x)[0], spec.step(b, x)[0]) for a, b in pairs for x in vectors if x >> idx & 1 == value}
    pending = deque(pairs)
    while pending:
        if len(pairs) > 256 or len(pairs) * len(vectors) > 32768:
            return
        a, b = pending.popleft()
        for x in vectors:
            pair = dut.step(a, x)[0], spec.step(b, x)[0]
            if pair not in pairs:
                pairs.add(pair)
                pending.append(pair)
    yield "reachable_pairs", sorted(pairs)


def _initial_values(circuit):
    free = [i for i in range(len(circuit.registers)) if i not in circuit.init]
    for n in range(1 << len(free)):
        yield sum(((n >> j) & 1) << i for j, i in enumerate(free))
