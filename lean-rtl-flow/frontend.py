"""Elaborate source snapshots and independent executable specifications."""
import json
import os
from pathlib import Path
import re
import shutil
import signal
import subprocess
import tomllib

from netlist import width


ROOT = Path(__file__).resolve().parent
ID = re.compile(r"[A-Za-z_][A-Za-z_0-9$]*")


def identifier(name):
    if not isinstance(name, str) or not ID.fullmatch(name):
        raise ValueError(f"expected a Verilog identifier, got {name!r}")
    return name


class Tools:
    def __init__(self, work, timeout):
        self.work, self.timeout = work, timeout
        self.checked_models = set()
        config = Path(os.environ.get("RTL_FLOW_TOOLS", ROOT / "tools.local.json"))
        settings = json.loads(config.read_text()) if config.exists() else {}
        previous = os.environ.get("PATH", "")
        extra = [p for p in settings.get("bin_dirs", []) if Path(p).is_dir()]
        lean_dirs = [str(work)]
        if os.environ.get("LEAN_PATH"):
            lean_dirs.append(os.environ["LEAN_PATH"])
        self.env = dict(os.environ, PATH=os.pathsep.join([previous, *extra]), LEAN_PATH=os.pathsep.join(lean_dirs))
        if not (work / "lean-toolchain").is_file():
            shutil.copyfile(ROOT / "lean-toolchain", work / "lean-toolchain")
        base = os.environ.get("IVERILOG_BASE")
        if not base and not shutil.which("iverilog", path=previous):
            base = settings.get("iverilog_base")
        self.ivflags = ["-B", base] if base else []

    def run(self, command, *, accepted=(0,), log=None, stdin=None):
        try:
            result = subprocess.run(command, cwd=self.work, env=self.env, input=stdin,
                                    stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                                    timeout=self.timeout)
        except subprocess.TimeoutExpired as e:
            raise TimeoutError(f"{command[0]} exceeded {self.timeout}s") from e
        if log:
            (self.work / log).write_text(result.stdout)
        # A signal has no proof verdict. Require a successful replay of the same
        # unchanged .olean by a new checker process and keep the original failure.
        if command[0] == "leanchecker" and result.returncode == -signal.SIGSEGV and "--verbose" not in command:
            with (self.work / "checker-retries.log").open("a") as audit:
                audit.write(f"{' '.join(command)} exited {result.returncode}\n{result.stdout}\n")
            return self.run(["leanchecker", "--verbose", *command[1:]], accepted=accepted, log=log)
        if result.returncode not in accepted:
            where = f" ({log})" if log else ""
            raise RuntimeError(f"{command[0]} exited {result.returncode}{where}: {result.stdout[-2200:]}")
        return result

    def preprocess(self, sources, side, includes, defines):
        target = self.work / f"{side}.sv"
        incs = list(dict.fromkeys([*includes, *(p.parent for p in sources)]))
        separator = self.work / "source-boundary.v"
        separator.write_text("\n\n")
        separated = [f for path in sources for f in (path, separator)]
        self.run(["iverilog", *self.ivflags, "-g2012", "-grelative-include", "-E", "-DSYNTHESIS",
                  *(f"-D{d}" for d in defines), *(f"-I{p}" for p in incs), "-o", target, *separated],
                 log=f"{side}-preprocess.log")
        return target

    def elaborate(self, side, top, parameters):
        if not top:
            # Deferred Yosys modules hide their children before elaboration. Inspect
            # the parsed hierarchy to avoid choosing the last of several root modules.
            self.run(["yosys", "-Q", "-T", "-p", f"read_verilog -sv {side}.sv; proc; write_json {side}-hierarchy.json"],
                     log=f"{side}-hierarchy.log")
            candidates = json.loads((self.work / f"{side}-hierarchy.json").read_text())["modules"]
            children = {c["type"] for m in candidates.values() for c in m["cells"].values()}
            roots = sorted(n for n, m in candidates.items() if n not in children and "blackbox" not in m["attributes"])
            if len(roots) != 1:
                raise ValueError(f"{side} has no unique top ({roots}); specify --top or --spec-top")
            top = roots[0]
        selection = f"-top {identifier(top)}"
        params = ""
        for key, val in parameters.items():
            if type(val) is not int:
                raise ValueError(f"parameter {key} must be an integer")
            params += f" -chparam {identifier(key)} {val}"
        script = (f"read_verilog -sv -defer {side}.sv; hierarchy -check {selection}{params}; "
                  "proc; flatten; check -assert; memory_map; opt -keepdc -nodffe -nosdff; "
                  "techmap; opt -keepdc -nodffe -nosdff; dffunmap; aigmap; opt_clean; check -assert; "
                  f"write_json {side}.json")
        self.run(["yosys", "-Q", "-T", "-p", script], log=f"{side}-yosys.log")
        modules = json.loads((self.work / f"{side}.json").read_text())["modules"]
        tops = [(n, m) for n, m in modules.items() if int(m["attributes"].get("top", "0"), 2)]
        if len(tops) != 1 or any(k in tops[0][1]["attributes"] for k in ("blackbox", "whitebox")):
            raise ValueError(f"{side}: expected an implemented top module")
        name, module = tops[0]
        for p in module["ports"]:
            identifier(p)
        return identifier(name), module


def specification(path):
    ext = path.suffix.lower()
    text = path.read_text()
    if ext in {".sv", ".v"}:
        return "hdl", {}, text
    if ext == ".lean":
        return "lean", {}, text
    if ext == ".toml":
        return "contract", tomllib.loads(text), text
    if ext == ".json":
        return "contract", json.loads(text), text
    if ext not in {"", ".md", ".markdown", ".txt", ".rst"}:
        raise ValueError(f"unsupported specification format {ext}; use Lean, reference HDL, TOML/JSON, Markdown or text")
    # Markdown can carry human rationale and one explicitly executable block.
    matches = re.findall(r"^~~~(toml|systemverilog|verilog)\s*\n(.*?)^~~~\s*$", text, re.M | re.S)
    matches += re.findall(r"^\x60{3}(toml|systemverilog|verilog)\s*\n(.*?)^\x60{3}\s*$", text, re.M | re.S)
    if len(matches) == 1:
        lang, body = matches[0]
        return ("contract", tomllib.loads(body), body) if lang == "toml" else ("embedded", {}, body)
    if matches:
        raise ValueError("provide one executable specification block")
    return "prose", {}, text


def expression(text):
    if (not isinstance(text, str) or not text.strip()
            or not re.fullmatch(r"[\w\s'():{}\[\]+*/%&|^~!<>=?,.$-]+", text)
            or any(s in text for s in ("//", "/*", "*/", "\n"))
            or any(fn not in {"$signed", "$unsigned", "$clog2", "$bits"}
                   for fn in re.findall(r"(?<![\w$])\$[a-zA-Z_]\w*", text))):
        raise ValueError(f"expected one SystemVerilog expression, got {text!r}")
    return text


def decl(port):
    n = width(port)
    low = port.get("offset", 0)
    hi = low + n - 1
    left, right = (low, hi) if port.get("upto") else (hi, low)
    return ("signed " if port.get("signed") else "") + (f"[{left}:{right}] " if n != 1 or low else "")


def render_contract(contract, ports, clock, reset):
    known = {"top", "parameters", "clock", "edge", "reset", "state", "async_reset", "next", "outputs", "when"}
    if unknown := set(contract) - known:
        raise ValueError(f"unknown contract fields: {sorted(unknown)}")
    state, updates = contract.get("state", {}), contract.get("next", {})
    outputs, guards = contract.get("outputs", {}), contract.get("when", {})
    if not outputs or set(updates) != set(state) or not set(guards) <= set(outputs):
        raise ValueError("provide observed outputs, one next expression per state, and guards only for observed ports")
    if state and not clock:
        raise ValueError("a stateful specification needs a clock")
    if set(state) & set(ports):
        raise ValueError("reference state names must be distinct from interface ports")
    names = sorted(outputs)
    masks = {p: f"__lean_flow_guard_{i}" for i, p in enumerate(names) if p in guards}
    if set(masks.values()) & (set(ports) | set(state)):
        raise ValueError("guard output name conflicts with the interface")
    for p in names:
        if ports.get(p, {}).get("direction") != "output":
            raise ValueError(f"{p} is not a DUT output")
    pins = [f"input wire {decl(v)}{p}" for p, v in ports.items() if v["direction"] == "input"]
    pins += [f"output wire {decl(ports[p])}{p}" for p in names]
    pins += [f"output wire {m}" for m in masks.values()]
    lines = ["\x60default_nettype none", "module flow_reference(\n  " + ",\n  ".join(pins) + "\n);"]
    for s, n in state.items():
        identifier(s)
        if type(n) is not int or n < 1:
            raise ValueError(f"invalid state width for {s}")
        lines.append(f"reg [{n-1}:0] {s};")
    if state:
        sens = f"{clock[1]} {clock[0]}"
        if "async_reset" in contract:
            values = contract["async_reset"]
            if not reset or set(values) != set(state):
                raise ValueError("async_reset needs one reset value per state and an identified reset pin")
            sens += f" or {'posedge' if reset[1] else 'negedge'} {reset[0]}"
            lines += [f"always @({sens}) begin", f"  if ({'' if reset[1] else '!'}{reset[0]}) begin"]
            for s, n in state.items():
                if type(values[s]) is not int or not 0 <= values[s] < (1 << n):
                    raise ValueError(f"reset value outside the declared width for {s}")
                lines.append(f"    {s} <= {n}'d{values[s]};")
            lines.append("  end else begin")
        else:
            lines.append(f"always @({sens}) begin")
        lines += [f"    {s} <= {expression(updates[s])};" for s in state]
        if "async_reset" in contract:
            lines.append("  end")
        lines.append("end")
    elif "async_reset" in contract:
        raise ValueError("async_reset requires reference state")
    lines += [f"assign {p} = {expression(outputs[p])};" for p in names]
    lines += [f"assign {m} = |({expression(guards[p])});" for p, m in masks.items()]
    return "\n".join([*lines, "endmodule", "\x60default_nettype wire", ""]), names, masks


def get_reset(text, ports, sequential):
    if text is None and sequential:
        choices = [p for p, v in ports.items() if v["direction"] == "input" and width(v) == 1
                   and p.lower() in {"rst", "reset", "rst_n", "reset_n", "rstn", "resetn"}]
        if len(choices) > 1:
            raise ValueError("ambiguous reset; specify reset=PORT=0 or PORT=1")
        if choices:
            p = choices[0]
            text = f"{p}={int(not p.lower().endswith('n'))}"
    if text in (None, "none"):
        return None
    match = re.fullmatch(r"([A-Za-z_][\w$]*)=([01])", text)
    if not match or ports.get(match[1], {}).get("direction") != "input" or width(ports[match[1]]) != 1:
        raise ValueError(f"invalid scalar reset {text!r}; use port=0, port=1, or none")
    return match[1], int(match[2])
