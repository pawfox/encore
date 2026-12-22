import json
import math
import re

from .permissions import words

FIND, CALL = "find_tools", "call_app_tool"
NAMES = {FIND, CALL}
DIRECT_CHARS = 10_000
INDEX_CHARS = 4_000
RESULT_CHARS = 9_000
MAX_FOUND = 6
FREE_FINDS = 4

LABEL = re.compile(r"^\[(.+?)\] ")


def _name(spec: dict) -> str:
    return spec["function"]["name"]


def _index(specs: list) -> str:
    groups: dict[str, tuple[str, list[str]]] = {}
    for spec in specs:
        prefix, _, short = _name(spec).partition("__")
        label = LABEL.match(spec["function"].get("description") or "")
        groups.setdefault(prefix, (label.group(1) if label else prefix, []))[1].append(short or prefix)
    room = INDEX_CHARS // max(1, len(groups))
    lines = []
    for prefix, (label, names) in groups.items():
        shown, used = [], 0
        for name in names:
            if used + len(name) + 2 > room:
                break
            shown.append(name)
            used += len(name) + 2
        more = f" and {len(names) - len(shown)} more" if len(shown) < len(names) else ""
        lines.append(f"- {prefix}__ ({label}): {', '.join(shown)}{more}")
    return "\n".join(lines)


def pack(specs: list) -> list:
    if len(json.dumps(specs)) <= DIRECT_CHARS:
        return specs
    return [
        {"type": "function", "function": {
            "name": FIND,
            "description": "Look up tools from the user's connected apps. Returns the best matches with their parameters; run one "
                           f"with {CALL}. Search before saying you can't do something. Available tools:\n" + _index(specs),
            "parameters": {"type": "object", "properties": {
                "query": {"type": "string", "description": "What you need to do, or exact tool names, e.g. 'read server logs'"}},
                "required": ["query"]}}},
        {"type": "function", "function": {
            "name": CALL,
            "description": f"Run a tool from a connected app. Look it up with {FIND} first to get its exact name and parameters.",
            "parameters": {"type": "object", "properties": {
                "name": {"type": "string", "description": f"The full tool name from {FIND}"},
                "arguments": {"type": "object", "description": "The tool's arguments, matching its parameters"}},
                "required": ["name", "arguments"]}}},
    ]


def _terms(text) -> set[str]:
    return {w[:-1] if len(w) > 3 and w.endswith("s") and not w.endswith("ss") else w for w in words(text)}


def search(specs: list, query: str) -> list:
    wanted, asked = _terms(query), set(re.findall(r"[\w-]+", str(query).lower()))
    entries = [(spec, _terms(_name(spec)), _terms(spec["function"].get("description") or "")) for spec in specs]
    weight = {t: math.log(1 + len(entries) / (1 + sum(t in name or t in about for _, name, about in entries))) for t in wanted}
    scored = []
    for position, (spec, name, about) in enumerate(entries):
        full = _name(spec).lower()
        score = 100 if full in asked or full.partition("__")[2] in asked else 0
        score += sum(weight[t] * (4 if t in name else 1) for t in wanted if t in name or t in about)
        if score > 0:
            scored.append((-score, position, spec))
    return [spec for _, _, spec in sorted(scored, key=lambda s: s[:2])]


def find(specs: list, query: str) -> str:
    matches = search(specs, query)
    if not matches:
        return "No tools match that. Try other words. Available tools:\n" + _index(specs)
    shown, used = [], 0
    for spec in matches[:MAX_FOUND]:
        text = json.dumps(spec["function"], ensure_ascii=False)
        if shown and used + len(text) > RESULT_CHARS:
            break
        shown.append(text)
        used += len(text)
    others = [_name(s) for s in matches[len(shown):len(shown) + 12]]
    return ("\n".join(shown) + (f"\n\nOther matches: {', '.join(others)}" if others else "")
            + f"\n\nRun one with {CALL}, using its full name.")


def unwrap(call: dict, specs: list) -> tuple[str, dict, str | None]:
    call = call if isinstance(call, dict) else {}
    asked = str(call.get("name") or "").strip()
    args = call["arguments"] if "arguments" in call else {k: v for k, v in call.items() if k != "name"}
    if isinstance(args, str):
        try:
            args = json.loads(args or "{}")
        except ValueError:
            args = None
    if args is None:
        args = {} if call.get("arguments") is None else args
    by_name = {_name(s): s for s in specs}
    spec = by_name.get(asked)
    if spec is None:
        same = [s for n, s in by_name.items() if n.partition("__")[2] == asked]
        spec = same[0] if len(same) == 1 else None
    if spec is None:
        return asked, {}, f"Error: there is no app tool named {asked or '(empty)'}. Look it up with {FIND}."
    if not isinstance(args, dict):
        return _name(spec), {}, "Error: arguments must be a JSON object."
    schema = spec["function"].get("parameters") or {}
    missing = [r for r in schema.get("required") or [] if r not in args]
    if missing:
        return _name(spec), args, f"Error: missing {', '.join(missing)}. Parameters: {json.dumps(schema, ensure_ascii=False)[:RESULT_CHARS]}"
    return _name(spec), args, None
