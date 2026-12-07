---
name: lean-rtl-flow
description: Verify synthesizable combinational or single-clock Verilog/SystemVerilog RTL against an independent specification with Lean 4. Use for cycle-by-cycle functional checks, equivalence proofs, bounded bug searches, and replaying counterexamples on the source RTL.
---

# Lean RTL verification

Run the bundled `verify.py` from the user's project directory. Locate the script relative to the loaded `SKILL.md` so that RTL, specification, and include paths resolve against the project. [Verifier](verify.py)

## Choose the behavior to check

- Obtain expected behavior from the user's specification or an independent reference model. Read the top module, source order, parameters, clock, and reset from the build configuration. Identify the outputs the claim covers.
- For a valid/data interface, use the reference model's `valid` to guard the data comparison when the protocol requires it. Include `valid` itself as an observed output.
- Use an existing executable specification directly. If the requirements are in prose, capture the unambiguous clauses in TOML and retain the exact version used for verification. If two interpretations yield different outputs for the same input, show that input and ask which output the design should produce.
- The runner accepts reference HDL, TOML, JSON, executable Markdown blocks, textual equations, and native Lean contracts. The native Lean bridge enumerates up to 10 bits of selected input and reference state combined. TOML and reference RTL also handle wider datapaths. [Specification formats](README.md#specification-formats) · [Native Lean example](example/CounterSpec.lean)

## Run the verifier

For a default personal installation, run the following command from the design project directory. Set `skill_dir` to the loaded skill path if the skill is installed elsewhere.

```sh
skill_dir="${CODEX_HOME:-$HOME/.codex}/skills/lean-rtl-flow"
python3 "$skill_dir/verify.py" rtl/core.sv spec/core.toml
```

Pass implementation files in compilation order, followed by the specification as the last positional argument. Use `--top` when the top module is ambiguous, `-I` and `-D` for preprocessing, and `--param NAME=integer` for DUT parameters. For reference HDL, use `--ref-file` to add a reference source file and `--spec-top` to select its top module. Pass `--out DIR` to write evidence into a fresh subdirectory of `DIR`. [Tool requirements and quick start](README.md#quick-start)

## Report the result

Open `result.json` in the directory printed after `Evidence:`. Report the verified top module, parameter configuration, reset, and observed outputs. Interpret the exit code together with the report.

| Status | Evidence to report |
| --- | --- |
| `PROVED` · 0 | The theorem covers every finite input trace under the recorded configuration and observation conditions. Link `Certificate.lean` and `kernel-recheck.log`. |
| `BUG` · 1 | Use `first_difference` and `witness.json` to report the first failing frame, inputs, expected output, and actual RTL output. Link the waveform in `dut-witness.vcd`. |
| `BOUNDED` · 2 | Report the checked property and the exhaustive search depth from `depth`, and note that an unbounded proof remains open. |
| `OPEN` · 3 | Quote `reason`. Fix any source, build, or tool-path issue and rerun when possible. Identify any specification ambiguity, unreachable observation guard, observable X/Z, or unsupported clock domain that prevents a verdict. |

For an example of reporting the first failing edge, follow the counter from reset through its fourth enabled increment. [Counter walkthrough](references/counter-walkthrough.md)

For extraction checks, proof assumptions, and related work, consult the [verification workflow](README.md#verification-workflow) and [research notes](RESEARCH.md).
