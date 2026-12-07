# Verify RTL against a specification with Lean

`lean-rtl-flow` verifies synthesizable combinational or single-clock Verilog/SystemVerilog against an independent executable specification using a two-state model. It extracts the state machine from the elaborated RTL, searches for an input trace that causes an output mismatch, and attempts to prove agreement for every finite input trace. Every reported bug includes a replay on the source RTL.

## Quick start

Install Python 3.11 or later, and put `lean`, `leanchecker`, `yosys`, `iverilog`, `vvp`, and `cadical` on `PATH`. The included `lean-toolchain` pins Lean 4.36.0. The regression suite has run with Python 3.14, Yosys 0.33, Icarus Verilog 12.0, and CaDiCaL 2.1.2.

From the FPGA-Agent repository root, or the directory where you extracted the ZIP, verify the bundled two-bit counter against its Lean specification.

```sh
cd lean-rtl-flow
python3 verify.py example/counter.sv example/CounterSpec.lean
python3 verify.py example/counter.sv example/CounterSpec.lean --param WRAP=1
```

The first run returns `PROVED`. The second enables an intentional wraparound bug. After reset and four enabled increments, `count` is `00` where the specification requires `11`. The walkthrough explains why the first difference appears at frame 5, how to inspect the waveforms, and what a shorter search reports. [Counter walkthrough](references/counter-walkthrough.md)

To use the skill in Codex, place the complete `lean-rtl-flow` directory under `$CODEX_HOME/skills`, or `~/.codex/skills` when `CODEX_HOME` is unset. In a design project, a request can be as short as “Use `$lean-rtl-flow` to check `rtl/core.sv` against `spec/core.toml` and show the proof or the first failing frame.” You can also provide the RTL files and describe the expected behavior in the conversation. [Download the portable ZIP](https://raw.githubusercontent.com/Shinei-Nouzen-Arch/FPGA-Agent/main/assets/lean-rtl-flow.zip) · [Skill instructions](SKILL.md)

For unpacked toolchains, an optional `tools.local.json` next to `verify.py` accepts a `bin_dirs` array and an `iverilog_base` directory, and `RTL_FLOW_TOOLS` can point to another copy of that configuration. The runner searches `PATH` first. `IVERILOG_BASE` can set the Icarus `ivl` directory independently.

## Specification formats

| Format | What to provide |
| --- | --- |
| Reference RTL (`.v`, `.sv`) | An independent module with input and observed output ports matching the DUT by name, direction, and width. It can expose a subset of the outputs and use a different internal state encoding. |
| TOML or JSON | Declare reference state widths in `state`, simultaneous updates in `next`, and expected DUT outputs in `outputs`. Optional `when` expressions guard individual observations. Expressions use SystemVerilog syntax. [Arbiter example](example/dram_grant.toml) |
| Native Lean (`.lean`) | Provide `inputs`, `outputs`, `stateBits`, and `step` in the `Contract` namespace. `step` takes the current state and packed inputs and returns the next state and current outputs. The first port in each list occupies the least significant bits. The bridge enumerates up to 10 selected input and reference state bits combined. Output widths do not count toward this limit. The final theorem uses the supplied `Contract.step`. [Complete contract](example/CounterSpec.lean) |
| Markdown or plain text | Markdown may contain one fenced `toml`, `verilog`, or `systemverilog` block. Plain text can list one equation per line, such as `output negative equals a[1]` or `next q equals rst ? 0 : d`. The equation parser accepts English and Chinese and runs offline. |

Below is the counter specification in TOML, where `count` is the DUT output and `value` is an independent reference register. Each step observes the current register and stable inputs before advancing the state.

```toml
clock = "clk"
reset = "rst=1"

[state]
value = 2

[next]
value = "rst ? 0 : (!en || value == 3 ? value : value + 1)"

[outputs]
count = "value"
```

For a valid/data interface, specify both outputs and guard `data` with a `when` clause when the interface defines `data` only while valid. The runner searches for a reachable frame that activates each guard. If a guard never fires within the chosen depth, the runner returns `OPEN` so you can examine the reset, protocol, and bound.

For free-form prose, the optional local Ollama backend sends the requirements and public port declarations to the loopback service. Select a model with `--nl-model NAME` or `RTL_FLOW_NL_MODEL`. If only one model is installed, the runner can select it automatically. Ambiguities and additional assumptions returned by the model produce `OPEN`. A successful run saves the executable interpretation in `executable-spec.json`. Regression tests cover the English and Chinese equation parser and use simulated responses for the Ollama protocol and clarification handling. The quality of free-form conversion with a live model remains unverified. [Ollama chat API](https://docs.ollama.com/api/chat)

## Verification workflow

1. **Extract the design.** Icarus preprocesses source and include files with `SYNTHESIS` defined. Yosys elaborates the selected hierarchy and parameters, then maps supported memories and registers. The extractor traces each observed output through its combinational logic and register feedback and writes the resulting state machine to `Extracted.lean`.
2. **Check the translation.** Yosys SAT compares observed outputs and next-state bits of the extracted logic against the normalized netlist, treating register outputs as arbitrary binary inputs. Each synthesized X choice remains unconstrained in this check. The extractor can resolve it only when all choices yield the same observations and next state. For a native Lean specification, the runner also checks a `NativeBridge.step_eq` theorem relating the symbolic reference to the original `Contract.step`.
3. **Find and replay a counterexample.** CaDiCaL searches input sequences from the modeled initial state. When it finds a bounded counterexample, the runner locates the shortest failing prefix and replays it on the source RTL and reference with Icarus. A `BUG` requires a difference between known output bits under the observation condition. Replay also cross-checks the extracted models against known source outputs.
4. **Prove the trace property.** Register names and simulation can suggest a correspondence between implementation and reference states. For small machines with different encodings, the runner can enumerate reachable state pairs. Lean checks initialization, preservation under every input, and output agreement. The shared induction theorem combines these obligations into `Certificate.all_traces`. The runner audits transitive axioms and rechecks the theorem with `leanchecker`. `native_lrat_evaluations` counts uses of Lean's native LRAT checker, which also trusts the compiler and runtime. Source parsing, elaboration, and synthesis remain in the toolchain trust boundary. [Trace induction](Refinement.lean) · [Lean proof validation](https://lean-lang.org/doc/reference/latest/ValidatingProofs/)

| Status | Exit code | Meaning |
| --- | --- | --- |
| `PROVED` | 0 | Every finite input trace satisfies the executable specification for the recorded parameters, reset model, observed ports, and guards. |
| `BUG` | 1 | Source simulation reproduces a difference on a known bit. See `witness.json` and `dut-witness.vcd`. When available, `Witness.mismatch` also certifies the extracted-model witness in Lean. |
| `BOUNDED` | 2 | SAT exhausted all inputs up to `depth`. The report includes the attempted unbounded proofs and records `Bounded.horizon` if the separate Lean proof for that depth succeeded. |
| `OPEN` | 3 | The run could not establish a verdict. `reason` identifies the unsupported feature, uncovered guard, tool failure, or candidate mismatch that source replay could not confirm. |

The default depth is eight observations after the initial reset. Combinational designs need one observation. With an initial reset pulse, frame 0 applies reset at an active clock edge. From frame 1 onward, outputs are sampled with stable inputs before the next active edge. Later inputs can reassert reset. Registers with unspecified initial values start at arbitrary binary values. The runner infers reset from supported asynchronous reset cells or common port names. Use `--reset clear_n=0` to specify a reset port and polarity, or `--reset none` to omit the initial pulse. In TOML, `async_reset = {q = 0}` sets asynchronous reset values. Express synchronous reset in `next`.

## Verified examples and scope

| Design | Checked behavior | Observed result |
| --- | --- | --- |
| Bundled `counter` | Reset and saturation at three, using separate TOML and Lean contracts. | `PROVED` for the default design. `WRAP=1` returns `BUG` at the default depth and `BOUNDED` at depth two. |
| `dram_burst_grant` integration fixture | An independent credit threshold specifies both grants under backpressure, single-sided traffic, and contention. | Both outputs were proved. Changing the threshold from “at least 16” to “greater than 16” in a test copy produces a wrong grant on the second contested cycle at a quota of eight. [Contract](example/dram_grant.toml) |
| `bf16_unpack32` integration fixture | `wr_valid` follows a four-stage valid pipeline for arbitrary issue and reset sequences. | `PROVED` for `wr_valid`. The tag and data outputs require separate properties. [Contract](example/unpack_valid.toml) |
| Portable regression fixtures | A three-state machine with two encodings, falling-edge logic with asynchronous reset, a 2 × 4-bit RAM, 32-bit hierarchical combinational logic, and guarded observations. | Equivalent designs pass. Observable X, multiple clocks, and an unreachable guard have dedicated `OPEN` cases. [Tests](tests/test_flow.py) |

The runner targets the synthesizable Verilog/SystemVerilog subset accepted by Yosys for two-state combinational logic and designs with one active clock edge. It supports hierarchy, concrete parameter values, memories that can be expanded, and one external asynchronous reset. The model assumes stable inputs within each step. Cross-clock sampling, pulses between edges, physical timing, analog behavior, liveness, and proofs over every parameter value require additional models. Whether the unbounded proof completes depends on design size and the required state invariants.

## Project commands and evidence

Run the verifier from your design repository so relative source and include paths match your build. Pass the RTL files in compilation order, followed by the independent specification. The following example assumes a personal skill installation and a project with the indicated paths.

```sh
skill_dir="${CODEX_HOME:-$HOME/.codex}/skills/lean-rtl-flow"
python3 "$skill_dir/verify.py" rtl/leaf.sv rtl/top.sv spec/top.toml \
  --top top -I rtl/include -D FEATURE=1 --param WIDTH=32 --out ./runs
```

With an HDL reference, put its top-level file last among the positional arguments. Each `--ref-file` adds a reference dependency.

```sh
python3 "$skill_dir/verify.py" rtl/impl.sv spec/reference.sv \
  --ref-file spec/ref_helper.sv --spec-top reference --out ./runs
```

Each run prints the path of a fresh evidence directory under `--out`, or in the system temporary directory when `--out` is omitted. `--timeout` limits each external tool invocation and defaults to 60 seconds.

| What to inspect | Where to find it |
| --- | --- |
| The claim that ran | Open `result.json`. Check `top`, `parameters` (explicit overrides), `initial_reset`, `observed_ports`, and `masks` against the interface contract. Runs that reach the search also record `depth`. The report includes source hashes and tool versions once elaboration completes. |
| A proof covering every finite trace | `Certificate.lean` contains the theorem. `PROVED` requires a successful recheck with `leanchecker`, whose output goes to `kernel-recheck.log`. If the checker retried after a segmentation fault, `checker-retries.log` records the earlier exit. |
| A replayed difference | Start with `first_difference` in `witness.json`. Its `frame` indexes the input and output samples in `trace`. Open `dut-witness.vcd` and `reference-witness.vcd` to compare the waveforms. |
| An unfinished check | For `BOUNDED`, inspect `depth` and `proof.attempts`. For `OPEN`, read `reason`. If a guard prevented a verdict, `guard_reachable_within_depth` identifies the uncovered output. |
| The extracted machines | `dut.json` and `reference.json` contain the normalized netlists. `model-layout.json` lists state aliases and known initial bits. The `*-translation-proof.log` files record the one-step equivalence checks. |

To run the regression suite from the skill directory, use `python3 -B -m unittest discover -s tests -v`.

The portable suite runs with the bundled RTL. Two optional integration tests use additional RTL under `edge/rtl` beside the skill directory. The teaching example, `python3 example/run.py`, uses the same extractor and checks all 16 transition rows for each counter configuration. [Research notes](RESEARCH.md)

## Distribution

The portable ZIP includes the skill source, examples, tests, and the repository license. To reproduce it from the published FPGA-Agent revision, run the following command from the repository root. [License](LICENSE)

```sh
git archive --format=zip --mtime=2000-01-01T00:00:00Z --prefix=lean-rtl-flow/ \
  --output=lean-rtl-flow.zip HEAD:lean-rtl-flow
```
