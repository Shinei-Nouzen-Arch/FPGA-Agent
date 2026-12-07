# Verify a counter and read its first failing frame

The counter has one output, the two-bit `count`. On each rising edge, reset clears it to zero. Otherwise, it holds while disabled and increments while enabled until it reaches three. Further enabled edges must hold it at three. The TOML contract expresses this with its own register, `value`. [Counter RTL](../example/counter.sv) · [Counter contract](../example/counter.toml)

Run the blocks in order in one shell, starting at the FPGA-Agent repository root or the directory containing the extracted `lean-rtl-flow` folder. Each verification run prints an `Evidence:` path. [Tool requirements](../README.md#quick-start)

## Prove saturation

```sh
cd lean-rtl-flow
runs=$(mktemp -d)
python3 verify.py example/counter.sv example/counter.toml --out "$runs/proof"
```

The default design returns `PROVED` (exit 0). In its evidence directory, `result.json` names `count` under `observed_ports` and `Certificate.all_traces` under `proof.theorem`. The theorem covers every finite input trace after the modeled reset, including later resets and cycles with `en = 0`. `Certificate.lean` contains the proof. `kernel-recheck.log` captures the checker's output and can be empty on success.

## Find the wraparound

`WRAP=1` changes the RTL so that a fourth enabled increment wraps to zero. Keep the saturation contract for both runs. Each command below intentionally returns a nonzero exit code.

```sh
python3 verify.py example/counter.sv example/counter.toml --param WRAP=1 --depth 2 --out "$runs/shallow"
python3 verify.py example/counter.sv example/counter.toml --param WRAP=1 --depth 8 --out "$runs/bug"
```

At depth two the result is `BOUNDED` (exit 2). Every input sequence agrees for those two post-reset observations. At depth eight the result is `BUG` (exit 1). The verifier shortens the failing trace and replays it on the source RTL. Inspect the first difference and the inputs that lead to it.

```sh
python3 -m json.tool "$runs"/bug/rtl-proof-*/witness.json
```

Frame 0 applies synchronous reset. In the following frames the simulator samples `count` **before** the rising edge. Each row therefore shows the effect of the preceding edge.

| Sampled frame | Preceding rising edge | RTL `count` | Expected `count` |
| --- | --- | --- | --- |
| 1 | Reset | `00` | `00` |
| 2 | First enabled increment | `01` | `01` |
| 3 | Second enabled increment | `10` | `10` |
| 4 | Third enabled increment | `11` | `11` |
| **5** | **Fourth enabled increment** | **`00`** | **`11`** |

Frame 4 is the last matching sample. The edge in that frame causes the failure reported at frame 5. The `first_difference` object records the frame, port, actual value and expected value.

Open `dut-witness.vcd` and `reference-witness.vcd` from the same directory. In this example, look in `flow_tb` at `cycle = 5` and compare `observed_3`, the two-bit `count` output. `clock_pin` drives `clk`, and `stimulus[1]` and `stimulus[0]` drive `rst` and `en` respectively. The generated `dut-witness-tb.sv` gives the port mapping for each design.

## See what an unreachable guard reports

A `when` clause limits when an output must agree. To see the effect of disabling every comparison, give a temporary copy of the contract an always-false guard for `count`.

```sh
cp example/counter.toml "$runs/never.toml"
cat >> "$runs/never.toml" <<'TOML'

[when]
count = "1'b0"
TOML
python3 verify.py example/counter.sv "$runs/never.toml" --out "$runs/guard"
```

The result is `OPEN` (exit 3). In `result.json`, `reason` explains that the observation guard never became reachable within the search depth, and `guard_reachable_within_depth.count` is `false`. In a valid/data interface, use the reference's valid condition to guard the payload and check valid itself on every observation. [Specification formats](../README.md#specification-formats) · [Run on your own RTL](../README.md#project-commands-and-evidence)
