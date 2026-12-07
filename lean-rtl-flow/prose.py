"""Read simple textual contracts; optionally formalize free prose with local Ollama."""
import json
import re
import urllib.error
import urllib.request

from frontend import decl


def controlled(text):
    result = {"state": {}, "next": {}, "outputs": {}, "when": {}}
    patterns = [
        ("outputs", r"(?:输出\s*|output\s+)([\w$]+)\s*(?:等于|为|=|equals\b|is\b)\s*(.+)"),
        ("next", r"(?:下一拍\s*|next\s+)([\w$]+)\s*(?:等于|为|=|equals\b|is\b)\s*(.+)"),
        ("state", r"(?:状态\s*|state\s+)([\w$]+)\s*(?:是|为|=|is\b)?\s*(\d+)\s*(?:位|bits?)"),
        ("when", r"(?:检查条件\s*|observe\s+)([\w$]+)\s*(?:为|=|when\b)\s*(.+)"),
    ]
    for raw in text.splitlines():
        line = raw.strip().lstrip("-• ").strip().rstrip("。.")
        if not line:
            continue
        for key, pattern in patterns:
            if m := re.fullmatch(pattern, line, re.I):
                name, val = m.groups()
                if name in result[key]:
                    raise ValueError(f"duplicate {key} declaration for {name}")
                result[key][name] = int(val) if key == "state" else val.strip()
                break
        else:
            if m := re.fullmatch(r"(?:时钟\s*|clock\s+)([\w$]+)\s*(上升沿|下降沿|posedge|negedge)", line, re.I):
                if "clock" in result:
                    raise ValueError("more than one clock declaration")
                result.update(clock=m[1], edge="posedge" if m[2].lower() in {"posedge", "上升沿"} else "negedge")
            elif m := re.fullmatch(r"(?:复位\s*|reset\s+)([\w$]+)\s*(高有效|低有效|active.high|active.low)", line, re.I):
                if "reset" in result:
                    raise ValueError("more than one reset declaration")
                result["reset"] = f"{m[1]}={int(m[2] == '高有效' or 'high' in m[2].lower())}"
            else:
                return None
    return result if result["outputs"] else None


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


def formalize(text, ports, model, timeout):
    parsed = controlled(text)
    if parsed is not None:
        return parsed, "controlled text"
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect())
    if not model:
        try:
            with opener.open("http://127.0.0.1:11434/api/tags", timeout=min(timeout, 2)) as res:
                installed = [m["name"] for m in json.load(res)["models"]]
        except (OSError, ValueError, KeyError, TypeError):
            installed = []
        if len(installed) != 1:
            raise ValueError("free prose needs one local Ollama model or --nl-model NAME; executable Markdown/TOML, HDL and textual equations also run offline")
        model = installed[0]
    interface = [f"{port['direction']} {decl(port)}{name}" for name, port in ports.items()]
    prompt = ("Formalize the user's hardware specification, using only the public interface. "
              "Return JSON with keys ambiguities (array of questions), assumptions (array) and contract. "
              "If required behavior is unspecified, ask a concrete question; do not guess or drop requirements. "
              "contract fields: optional clock, edge (posedge or negedge), reset ('name=0' or 'name=1'), "
              "state (map fresh state names to positive integer bit widths), next (every state name to a "
              "single synthesizable SystemVerilog RHS including reset), outputs (specified output names to RHS), "
              "optional when (output name to 1-bit observation guard). "
              "Use empty objects for combinational state and next. No HDL modules, procedures or arbitrary code.\n"
              f"Interface: {json.dumps(interface)}\nUser specification:\n{text}")
    body = json.dumps({"model": model, "stream": False, "format": "json", "options": {"temperature": 0},
                       "messages": [{"role": "user", "content": prompt}]}).encode()
    req = urllib.request.Request("http://127.0.0.1:11434/api/chat", body, {"Content-Type": "application/json"})
    with opener.open(req, timeout=timeout) as response:
        draft = json.loads(json.load(response)["message"]["content"])
    if (not isinstance(draft, dict) or not isinstance(draft.get("ambiguities"), list)
            or not isinstance(draft.get("assumptions"), list)):
        raise ValueError("local model did not return the clarification fields")
    if questions := draft["ambiguities"] + draft["assumptions"]:
        raise ValueError(f"specification needs clarification: {questions}")
    contract = draft["contract"]
    if not isinstance(contract, dict) or not set(contract) <= {"clock", "edge", "reset", "state", "next", "outputs", "when"}:
        raise ValueError("invalid local-model contract")
    return contract, f"draft from local Ollama {model}; results refer to the saved executable interpretation"
