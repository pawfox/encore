"""Agent loop for chats and background tasks: streams the model, runs tool calls, reports progress."""
import asyncio
import json
import re
import secrets
import time

import httpx

from . import browser, clock, cutoff, imagegen, memory, permissions, toolbox, webtools, usage, reminders, providers
from .mcp_manager import manager as mcp

LLAMA = "http://127.0.0.1:8081"
CTX_CHAR_BUDGET = 80_000   # older tool results are trimmed past this

WEB_TOOLS = [
    {"type": "function", "function": {
        "name": "web_search",
        "description": "Search the web. Returns results with title, url and snippet. Set news=true for recent news/events.",
        "parameters": {"type": "object", "properties": {
            "query": {"type": "string", "description": "The search query"},
            "news": {"type": "boolean", "description": "Search recent news articles instead of general web pages"}},
            "required": ["query"]}}},
    {"type": "function", "function": {
        "name": "open_url",
        "description": "Open a web page and return its readable text. Use after web_search to read the most relevant results.",
        "parameters": {"type": "object", "properties": {"url": {"type": "string", "description": "Full http(s) URL"}},
                       "required": ["url"]}}},
]

MEMORY_TOOLS = [
    {"type": "function", "function": {
        "name": "save_memory",
        "description": "Save a lasting fact about the user to long-term memory (one short third-person sentence).",
        "parameters": {"type": "object", "properties": {"fact": {"type": "string", "description": "e.g. 'Lives in Ashburn, Virginia'"}},
                       "required": ["fact"]}}},
    {"type": "function", "function": {
        "name": "update_memory",
        "description": "Rewrite a saved memory that changed or that you learned more about. The new text replaces the old.",
        "parameters": {"type": "object", "properties": {
            "id": {"type": "integer", "description": "The number in [brackets] in your memory list"},
            "fact": {"type": "string", "description": "The full new fact, one short third-person sentence"}},
                       "required": ["id", "fact"]}}},
    {"type": "function", "function": {
        "name": "delete_memory",
        "description": "Delete a saved memory by its id (the number in [brackets] in your memory list).",
        "parameters": {"type": "object", "properties": {"id": {"type": "integer"}}, "required": ["id"]}}},
]
REMINDER_TOOLS = [
    {"type": "function", "function": {
        "name": "create_reminder", "description": "Schedule an actual notification via ntfy. Use for explicit reminder requests. Provide delay_seconds for relative delays, or at for an absolute ISO 8601 timestamp WITH timezone offset. Never claim success unless this tool succeeds.",
        "parameters": {"type": "object", "properties": {
            "message": {"type": "string", "description": "The reminder text to notify the user with"},
            "delay_seconds": {"type": "number", "description": "Seconds from now, e.g. 1200 for 20 minutes"},
            "at": {"type": "string", "description": "Absolute ISO time including timezone, e.g. 2026-12-06T09:00:00-05:00"}}, "required": ["message"]}}},
    {"type": "function", "function": {"name": "list_reminders", "description": "List the user's reminders and delivery status.", "parameters": {"type": "object", "properties": {}}}},
    {"type": "function", "function": {"name": "cancel_reminder", "description": "Cancel one of the user's pending reminders by id.", "parameters": {"type": "object", "properties": {"id": {"type": "integer"}}, "required": ["id"]}}},
]

MEMORY_TOOL_NAMES = {"save_memory", "update_memory", "delete_memory"}

DELEGATE_TOOL = {"type": "function", "function": {
    "name": "delegate",
    "description": "Hand one self-contained part of the request to a helper agent and get its result back. Several delegate "
                   "calls in one reply run at the same time, on separate servers when there are several. The helper can't see "
                   "this conversation, so give it everything it needs. It has the same web and app tools you have.",
    "parameters": {"type": "object", "properties": {
        "task": {"type": "string", "description": "The complete task for this helper, including what to return"},
        "title": {"type": "string", "description": "A short label for the user, e.g. 'Compare laptop prices'"}},
        "required": ["task"]}}}
MAX_HELPERS = 8           # helpers one reply can start at once

# A checklist pinned under the reply, and questions with options: for chats and coding sessions, where the user watches.
PLAN_MAX_ITEMS = 7        # short enough to read at a glance
PLAN_ITEM_CHARS = 80
PLAN_NUDGE_CALLS = 3      # tool calls without a plan update before the model is reminded to tick items off
ASK_MAX_OPTIONS = 3
PLAN_TOOL = {"type": "function", "function": {
    "name": "update_plan",
    "description": "Show the user a short checklist of the steps for this request, pinned under your reply. Call it first "
                   "for any request with more than two or three steps, then again each time you finish an item. Send the whole "
                   "list each time: 3-6 items of a few words each, exactly one in_progress, finished ones done. End with every "
                   "item done, or drop the ones you decided not to do.",
    "parameters": {"type": "object", "properties": {
        "items": {"type": "array", "description": f"The whole list, in order (at most {PLAN_MAX_ITEMS})", "items": {
            "type": "object", "properties": {
                "text": {"type": "string", "description": "A few words, e.g. 'Compare prices'"},
                "status": {"type": "string", "enum": ["pending", "in_progress", "done"]}},
            "required": ["text", "status"]}}},
        "required": ["items"]}}}
ASK_TOOL = {"type": "function", "function": {
    "name": "ask_user",
    "description": "Ask the user a question and wait for the answer. Use it only when a decision is genuinely theirs (which "
                   "approach, an ambiguous request, a trade-off) and you can't settle it yourself. Offer 2-3 concrete options "
                   "and mark the one you'd pick as recommended; the user can also type their own answer.",
    "parameters": {"type": "object", "properties": {
        "question": {"type": "string", "description": "One clear question"},
        "options": {"type": "array", "description": "2-3 options", "items": {"type": "object", "properties": {
            "label": {"type": "string", "description": "A few words"},
            "description": {"type": "string", "description": "One short sentence: what this means or costs"},
            "recommended": {"type": "boolean", "description": "true on exactly one option: the one you'd pick"}},
            "required": ["label"]}}},
        "required": ["question", "options"]}}}
PLAN_TOOL_NAMES = {"update_plan", "ask_user"}


def clean_plan(args: dict) -> tuple[list | None, str]:
    """The checklist from an update_plan call, kept short, and the text for the model (an error when items is None)."""
    raw = args.get("items") if isinstance(args, dict) else None
    if not isinstance(raw, list) or not raw:
        return None, "Error: items must be a non-empty list of {text, status}."
    items = []
    for item in raw[:PLAN_MAX_ITEMS]:
        if isinstance(item, str):
            item = {"text": item}
        if not isinstance(item, dict) or not str(item.get("text") or "").strip():
            continue
        status = item.get("status") if item.get("status") in ("pending", "in_progress", "done") else "pending"
        items.append({"text": " ".join(str(item["text"]).split())[:PLAN_ITEM_CHARS], "status": status})
    if not items:
        return None, "Error: every item needs a text."
    done = sum(i["status"] == "done" for i in items)
    note = f"Plan updated: {done} of {len(items)} done."
    if len(raw) > PLAN_MAX_ITEMS:
        note += f" Only the first {PLAN_MAX_ITEMS} items were kept: keep the list short."
    if done < len(items):
        note += " Mark each item done with update_plan as soon as it's finished."
    return items, note


def plan_reminder(plan: list | None, calls_since: int) -> str:
    """A nudge for the end of a tool result when the model has worked a while without updating its list."""
    if not plan or all(i["status"] == "done" for i in plan) or calls_since < PLAN_NUDGE_CALLS:
        return ""
    left = ", ".join(f"'{i['text']}' ({i['status'].replace('_', ' ')})" for i in plan if i["status"] != "done")
    return (f"\n\n[Checklist, not done yet: {left}. If you've finished any of these, mark them done with update_plan "
            "now; keep the item you're working on in_progress.]")


def clean_question(args: dict, step_id: str) -> dict | str:
    """The question step for an ask_user call (2-3 options, exactly one recommended), or an error for the model."""
    args = args if isinstance(args, dict) else {}
    question = str(args.get("question") or "").strip()[:1000]
    options = []
    for o in args.get("options") or []:
        if isinstance(o, str):
            o = {"label": o}
        if isinstance(o, dict) and str(o.get("label") or "").strip():
            options.append({"label": " ".join(str(o["label"]).split())[:120],
                            "description": " ".join(str(o.get("description") or "").split())[:300],
                            "recommended": o.get("recommended") is True})
    options = options[:ASK_MAX_OPTIONS]
    if not question or len(options) < 2:
        return "Error: ask_user needs a question and 2-3 options, each with a label."
    first = next((n for n, o in enumerate(options) if o["recommended"]), 0)
    for n, o in enumerate(options):
        o["recommended"] = n == first
    return {"type": "question", "id": step_id, "question": question, "options": options, "status": "waiting"}


def answer_text(step: dict) -> str:
    """What the model is told about the user's answer to its question."""
    text = step["answer"]
    picked = any(o["label"] == text for o in step["options"])
    return f"The user answered: {text}" + ("" if picked else "\n(Their own words, not one of your options.)")
HELPER_TOOL_BUDGET = 8    # tool calls per helper
_NUMBERS = {"two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7, "eight": 8}
AGENTS_ASKED = re.compile(r"\b(?:use|using|with|run|start|spin up|launch|deploy|split (?:it|this|the work) (?:between|across|among))\s+"
                          r"(\d{1,2}|two|three|four|five|six|seven|eight)\s+(?:sub-?)?(?:agents?|helpers?|workers?)\b", re.I)


EARLIER_RUN = re.compile(r"<earlier_run\b.*?</earlier_run>", re.S)


def helpers_requested(history: list) -> int | None:
    """How many agents the newest user message asks for ("use 3 agents"), if any."""
    for m in reversed(history):
        if m.get("role") != "user":
            continue
        content = m.get("content")
        text = content if isinstance(content, str) else " ".join(p.get("text", "") for p in content or [] if p.get("type") == "text")
        found = AGENTS_ASKED.search(EARLIER_RUN.sub("", text or ""))
        if not found:
            return None
        word = found.group(1).lower()
        return max(1, min(MAX_HELPERS, int(word) if word.isdigit() else _NUMBERS[word]))
    return None


def _ask_for_helpers(messages: list, count: int) -> list:
    """Remind the model, on this request only, how many helpers the user asked for."""
    note = (f"\n\n[encore: The user asked for {count} agent{'s' if count != 1 else ''}. In this reply, split the request into "
            f"{count} self-contained part{'s' if count != 1 else ''} and call delegate {count} time{'s' if count != 1 else ''} at once, "
            "one call per part. Then combine their results into one answer.]")
    out = list(messages)
    for i in range(len(out) - 1, -1, -1):
        if out[i].get("role") == "user":
            content = out[i].get("content")
            out[i] = {**out[i], "content": content + note if isinstance(content, str) else list(content or []) + [{"type": "text", "text": note}]}
            break
    return out


def helper_prompt(*, web: bool, mcp_on: bool, model_name: str | None, settings: dict | None = None) -> str:
    now = clock.now(settings)
    s = (f"You are a helper agent for encore, an assistant. Your model is {json.dumps(model_name or 'the local model')}. "
         f"Today is {now.strftime('%A, %B %d, %Y')}. encore gave you one part of a larger request; other helpers may be "
         "working on the other parts at the same time.\n"
         "- Do only your part, thoroughly. You can't see the conversation or ask questions: if something is unclear, take the "
         "most likely reading and say which one you took.\n"
         "- Finish with a complete, self-contained result for encore, which will combine it with the others. Lead with the "
         "answer, then the details. Write it for encore, not for the user.")
    if web:
        s += ("\n- You can use web_search and open_url. Read the best sources rather than relying on snippets, and cite them "
              "as markdown links like [1](https://example.com/page). Never invent URLs.")
    if mcp_on:
        s += "\n- You also have tools from connected apps; use them when your part needs them."
    if web or mcp_on:
        s += f"\nYou can make at most {HELPER_TOOL_BUDGET} tool calls."
    return s

TOOL_CALL_TEXT = re.compile(r"<tool_call>.*?(</tool_call>|$)", re.S)
# GLM vision models wrap answers in these markers.
BOX_MARKERS = re.compile(r"<\|(?:begin|end)_of_box\|>")


def with_clock(messages: list, settings: dict | str | None = None, at: float | None = None) -> list:
    """The messages to send, each user message stamped with the time it was sent.

    The time lives on the messages rather than in the system prompt because the server reuses the
    processed start of a conversation only while it stays byte-identical: a clock at the top changes
    every minute and forces it to re-read the whole conversation (minutes, on a long chat). Every
    message keeps its own stamp (its `_sent`) for good, so each request only adds to the last one:
    models that keep a running state (Qwen's hybrid attention, Mamba) can't reuse any of a prompt that
    changed partway, so moving one stamp along would re-read everything. The newest message without a
    `_sent` gets `at` (the time it was sent, so a reply that takes many tool steps keeps one stamp) or
    the current time. Older messages without one (saved before messages had times) get none."""
    out = list(messages)
    newest = next((i for i in range(len(out) - 1, -1, -1) if out[i].get("role") == "user"), None)
    for i, m in enumerate(out):
        if m.get("role") != "user":
            continue
        ts = m.get("_sent")
        if ts is None and i != newest:
            continue
        when = clock.from_ts(ts if ts is not None else at, settings) if (ts is not None or at is not None) else clock.now(settings)
        stamp = f"[Sent {when.strftime('%a %Y-%m-%d %H:%M %Z')}]\n"
        content = m.get("content")
        if isinstance(content, str):
            out[i] = {**m, "content": stamp + content}
        elif isinstance(content, list):
            out[i] = {**m, "content": [{"type": "text", "text": stamp}] + content}
    return out


def _zone_label(now, settings: dict | None) -> str:
    """The zone's IANA name when the user picked one (e.g. Europe/London), else its abbreviation."""
    return (settings or {}).get("timezone") or now.tzname()


def system_prompt(settings: dict, *, web: bool, mcp_on: bool, task_mode: bool, budget: int,
                  memories: list | None = None, incognito: bool = False, model_name: str | None = None, helpers: bool = True,
                  images: bool = False, use_browser: bool = False) -> str:
    """memories=None means memory is turned off for this user. use_browser: the browser tool is offered."""
    now = clock.now(settings)
    s = (f"You are encore, a helpful, friendly and knowledgeable assistant running locally "
         f"as encore. Your current model is {json.dumps(model_name or 'Qwen4-35B-A3B (local)')}. "
         f"Today is {now.strftime('%A, %B %d, %Y')} ({_zone_label(now, settings)}, UTC{now.strftime('%z')}); each user message notes when it was sent. "
         "Answer clearly. Use Markdown (headings, lists, tables, code blocks) when it improves readability. "
         "Speak directly to the user: never narrate your own reasoning, plans or tool use in the reply "
         "(no \"The user wants…\" or \"I should call…\") — just give the answer. "
         "When the user asks for a web page, a visual or interactive demo, or an SVG, give it as one complete html or svg code "
         "block with its CSS and scripts inside: they can run it with the block's Preview button.")
    if incognito:
        s += "\nThis is an incognito conversation. Chat history is not saved. Memory changes, reminders, and connected apps are unavailable; do not claim to save anything. Saved personalization, if provided, is read-only."
    if not task_mode:
        s += ("\n\nFor a request that takes several steps of work (research across several sources, a multi-part task), "
              "make update_plan your first call: a checklist of 3-6 items of a few words each, the first in_progress. Each "
              "time you finish an item, call update_plan again with it done and the next in_progress. Skip it for simple "
              "questions and quick answers. When a request is ambiguous in a way that changes your answer, or a choice is "
              "genuinely the user's, call ask_user with 2-3 concrete options and mark the one you'd pick as recommended; "
              "don't ask about things you can reasonably decide yourself.")
    if not task_mode and not incognito:
        s += ("\nYou can create, list and cancel real reminders via create_reminder, list_reminders and cancel_reminder. "
              "For explicit reminder requests, call the tool; only confirm a reminder after it succeeds. "
              "Use delay_seconds for relative times, and include the correct timezone offset for absolute times "
              "(times the user gives are in their time zone, noted above, unless they say otherwise). "
              "Reminder delivery uses ntfy without loading the model. If setup is missing, explain how to enable it.")
    if web:
        s += ("\n\nYou have web access via web_search and open_url. Use them for current events, prices, weather, "
              "recent releases, or specific facts you're unsure of — not for things you already know well "
              "(general explanations, math, coding). Be efficient: usually one or two searches and reading the two "
              "or three best results is enough. When you use information from a page, cite it inline as a numbered "
              "markdown link like [1](https://example.com/page). Never invent URLs.")
    if use_browser:
        s += "\n" + browser.PROMPT
    if mcp_on:
        s += ("\n\nYou also have tools from connected apps (MCP servers); use them when the request needs them. Most run right "
              "away. Ones that delete, interrupt or send something wait for the user's approval, which encore asks for when you "
              "make the call, so don't ask for it in your reply first. If one is declined or blocked, don't try to get the same "
              "effect another way.")
        if task_mode:
            s += " If an action isn't approved in time, carry on without it and say in the result what was left undone."
    if images:
        s += ("\n\nYou can create images with generate_image when the user asks for a picture, drawing, photo or similar. "
              "Write a detailed English prompt (subject, setting, style, lighting, composition). The image appears under "
              "your reply automatically: don't link or embed it. Your reply may end as soon as the image is ready, so put "
              "anything you want to say with it (one short sentence is plenty) in the same message as the tool call.")
    if web or mcp_on or images:
        s += f"\nYou can make at most {budget} tool calls for this reply."
    if helpers:
        s += ("\n\nYou can hand parts of a request to helper agents with delegate; several delegate calls in one reply run in "
              "parallel. When the user asks for a number of agents (\"use 3 agents\"), split the work into that many "
              "self-contained parts and call delegate that many times in one reply. Otherwise delegate only when a request "
              "has clearly separate parts that each need real work, such as researching several topics. Combine the "
              "helpers' results into one answer; don't paste them one after another.")
    if task_mode:
        s += ("\n\nYou are running as an autonomous background task: the user is not watching and cannot answer "
              "questions. Don't ask for clarification — make reasonable assumptions and state them. Work through the job efficiently — stop researching as soon as you have enough to do it well — "
              "then finish with a complete, well-structured final result (a report, summary, or the "
              "requested output). Start the final result directly; don't narrate what you did step by step.")
    if settings.get("display_name"):
        s += "\nThe user’s preferred display name is " + json.dumps(settings["display_name"]) + "."
    if memories is not None:
        s += memory.prompt_block(memories, auto=settings.get("auto_memory", True))
    if settings.get("custom", "").strip():
        s += "\n\nThe user's custom instructions:\n" + settings["custom"].strip()
    return s


CHARS_PER_TOKEN = 3.6   # deliberately low so estimates err large
TOOL_CHARS_PER_TOKEN = 2.8
CONTEXT_MARGIN = 512    # chat template + first reply tokens
# Context-overflow error wording across model servers.
CONTEXT_OVERFLOW = re.compile(r"(?:greater|longer) than the context length|exceeds? (?:the )?(?:available )?context|context[_ ]length[_ ]exceeded"
                              r"|maximum context length|context window|too many tokens|prompt is too long", re.I)


def _duration(seconds):
    """Total reply time for the stats line: 4.2s, 38s, 2m 05s, 1h 50m."""
    if seconds < 10:
        return f"{seconds:.1f}s"
    if seconds < 60:
        return f"{seconds:.0f}s"
    if seconds < 3600:
        return f"{int(seconds // 60)}m {int(seconds % 60):02d}s"
    return f"{int(seconds // 3600)}h {int(seconds % 3600 // 60):02d}m"


def _is_app(tool, mcp_map) -> bool:
    return tool["function"]["name"] in mcp_map or tool["function"]["name"] in toolbox.NAMES


def _drop_tools(tools, mcp_map):
    """Next smaller tool set after a context overflow (MCP first, then all), or None."""
    without_apps = [t for t in tools if not _is_app(t, mcp_map)]
    if len(without_apps) < len(tools):
        return without_apps, "Apps were"
    return ([], "Tools were") if tools else (None, None)


async def _note(msg, emit, text, shown_notices):
    if text in shown_notices:
        return
    msg["steps"] = [s for s in msg["steps"] if s.get("type") != "notice" or s.get("backup")]
    msg["steps"].append({"type": "notice", "text": text})
    await emit("steps", msg)


# (server root, model) -> when we last learned it can't count tokens exactly; asked again after a while
_no_exact: dict[tuple, float] = {}
_count_via: dict[tuple, str] = {}     # which counting endpoint a server has: "template" or "anthropic"


def _counter(connection):
    """Where to count this connection's prompts: (root, headers, model), or None when it can't be asked."""
    if connection is None:
        return LLAMA, {}, ""
    if providers.via_share(connection):
        return None
    if connection.get("kind") == "llama" or (connection.get("kind") == "openai" and providers._own_network(connection.get("base_url") or "")):
        return connection["base_url"].removesuffix("/v1"), providers.headers(connection), connection.get("model") or ""
    return None


async def _count_template(client, root, hdrs, model, messages, tools, kwargs):
    """llama.cpp: render through the chat template (/apply-template), then /tokenize. "missing" when it can't."""
    payload = {"model": model, "messages": messages, "chat_template_kwargs": kwargs or {}}     # servers with several models need the name
    if tools:
        payload["tools"] = tools
    rendered = await client.post(root + "/apply-template", json=payload, headers=hdrs, timeout=15)
    if rendered.status_code in (404, 405, 501):
        return "missing"
    if rendered.status_code != 200:
        return None
    try:
        data = rendered.json()
    except ValueError:
        return None
    if isinstance(data.get("tokens"), list):
        return len(data["tokens"])
    if not isinstance(data.get("prompt"), str):
        return "missing"
    counted = await client.post(root + "/tokenize", json={"model": model, "content": data["prompt"]}, headers=hdrs, timeout=15)
    if counted.status_code in (404, 405, 501):
        return "missing"
    if counted.status_code != 200:
        return None
    try:
        tokens = counted.json().get("tokens")
    except ValueError:
        return None
    return len(tokens) if isinstance(tokens, list) else None


async def _count_anthropic(client, root, hdrs, model, messages, tools):
    """Strata (and other servers with Anthropic's /v1/messages/count_tokens): renders and tokenizes, no inference."""
    conn = {"model": model, "max_tokens": 1, "reasoning_mode": "none"}
    body = providers.anthropic_body(conn, messages, tools, "off")
    body.pop("stream", None)
    response = await client.post(root + "/v1/messages/count_tokens", json=body, headers=hdrs, timeout=15)
    if response.status_code in (404, 405, 501):
        return "missing"
    if response.status_code != 200:
        return None
    try:
        n = response.json().get("input_tokens")
    except ValueError:
        return None
    return n if isinstance(n, int) else None


async def count_tokens(client, connection, messages, tools=None, kwargs=None) -> int | None:
    """The exact number of tokens the server would read for these messages and tools, or None.

    llama.cpp-family servers count through /apply-template and /tokenize; Strata through Anthropic's
    /v1/messages/count_tokens. Neither runs the model. Tried for llama.cpp-kind connections and for
    OpenAI-kind ones on the local network (Strata is often added that way); cloud APIs and shared
    buddies are skipped. Which endpoint works is remembered, and so is a server that has neither."""
    where = _counter(connection)
    if not where:
        return None
    root, hdrs, model = where
    key = (root, model)
    if time.monotonic() - _no_exact.get(key, 0) < 300:
        return None    # learned recently that this server can't count; don't ask again yet
    messages = [{k: v for k, v in m.items() if not k.startswith("_")} for m in messages]
    for way in [_count_via[key]] if key in _count_via else ["template", "anthropic"]:
        try:
            n = await (_count_template(client, root, hdrs, model, messages, tools, kwargs) if way == "template"
                       else _count_anthropic(client, root, hdrs, model, messages, tools))
        except (httpx.HTTPError, KeyError, TypeError, ValueError):
            return None    # transient, or a message it can't convert; don't mark the server as unable
        if n == "missing":
            continue
        if n is not None:
            _count_via[key] = way
        return n
    _count_via.pop(key, None)
    _no_exact[key] = time.monotonic()
    return None


async def exact_prompt_tokens(client, connection, body) -> int | None:
    """The exact number of prompt tokens the server will evaluate for this request, or None (see count_tokens)."""
    if _counter(connection) is None:
        return None
    return await count_tokens(client, connection, body["messages"], body.get("tools"), body.get("chat_template_kwargs"))


def _blank(messages: list, role: str) -> list:
    """The messages with one role's text (and, for replies, tool-call arguments) emptied, so the difference in
    token count is exactly what that role's content costs."""
    out = []
    for m in messages:
        if m.get("role") != role:
            out.append(m)
            continue
        m = {**m, "content": " "}      # not "": an empty message would be dropped, taking its role markers with it
        if m.get("tool_calls"):
            m["tool_calls"] = [{**c, "function": {**c["function"], "arguments": "{}"}} for c in m["tool_calls"]]
        out.append(m)
    return out


async def exact_parts(client, connection, body) -> dict | None:
    """What each part of the prompt costs, counted by the server: tools, system prompt, the user's messages, replies
    and tool calls, tool results. Each is the drop in the count when that part is taken out; the template's own
    markers between messages are shared out over the messages. None when the server can't count."""
    if _counter(connection) is None:
        return None
    messages, tools, kw = body["messages"], body.get("tools"), body.get("chat_template_kwargs")
    roles = [r for r in ("user", "assistant", "tool") if any(m.get("role") == r for m in messages)]
    system = [m for m in messages if m.get("role") == "system"]
    jobs = [count_tokens(client, connection, messages, tools, kw), count_tokens(client, connection, messages, None, kw),
            count_tokens(client, connection, system, None, kw) if system else asyncio.sleep(0, 0)]
    jobs += [count_tokens(client, connection, _blank(messages, r), None, kw) for r in roles]
    counts = await asyncio.gather(*jobs, return_exceptions=True)
    if any(not isinstance(c, int) for c in counts):
        return None
    full, base, system_n, *without = counts
    parts = {"tools": max(0, full - base), "system": system_n}
    for r, n in zip(roles, without):
        parts[r] = max(0, base - n)
    images = sum(1 for m in messages if m.get("role") == "user" and isinstance(m.get("content"), list)
                 for p in m["content"] if p.get("type") == "image_url")
    if images and parts.get("user"):
        parts["images"] = min(parts["user"], images * IMAGE_TOKENS)
        parts["user"] -= parts["images"]
    # The role markers around each message: share them out over the messages in proportion.
    content = sum(parts.get(r, 0) for r in roles)
    overhead = base - system_n - content - parts.get("images", 0)
    if content > 0 and overhead:
        for r in roles:
            parts[r] = max(0, parts[r] + overhead * parts[r] / content)
    elif roles and overhead > 0:
        parts["system"] += overhead
    return parts


async def safe_parts(client, connection, body) -> dict | None:
    """exact_parts that never raises: it runs beside the request, and a failure only means the split is estimated."""
    try:
        return await exact_parts(client, connection, body)
    except Exception:
        return None


def estimate_tokens(history: list, tools: list | None) -> int:
    """Rough prompt size in tokens; images count as a flat amount."""
    chars = len(json.dumps(tools or [])) * CHARS_PER_TOKEN / TOOL_CHARS_PER_TOKEN
    images = 0
    for m in history:
        content = m.get("content")
        if isinstance(content, list):
            for part in content:
                if part.get("type") == "image_url":images += 1
                else:chars += len(part.get("text") or "")
        else:
            chars += len(content or "")
        chars += len(json.dumps(m.get("tool_calls") or []))
    return int(chars / CHARS_PER_TOKEN) + images * 1000


IMAGE_TOKENS = 1000      # a flat guess per image; servers differ a lot


def context_breakdown(messages: list, tools: list | None, limit: int | None, usage: dict | None = None, exact: int | None = None,
                      split: dict | None = None) -> dict:
    """What fills the model's context, for the context menu in the header.

    The parts come from `split` when the server counted each one (exact_parts), and are otherwise
    estimated from their length. When the server reported how many prompt tokens it really read
    (`usage`), or counted them exactly beforehand (`exact`), they are scaled to add up to that number.
    `source` says where the total came from: "server" (its reported count), "tokenizer" (counted
    exactly before sending), or "estimate"; `split_exact` whether the parts were counted.
    """
    chars = {"system": 0, "tools": len(json.dumps(tools)) * CHARS_PER_TOKEN / TOOL_CHARS_PER_TOKEN if tools else 0,
             "user": 0, "assistant": 0, "tool": 0}
    images = 0
    for m in messages:
        role = m.get("role")
        key = role if role in chars else "user"
        content = m.get("content")
        if isinstance(content, list):
            for part in content:
                if part.get("type") == "image_url":
                    images += 1
                else:
                    chars[key] += len(part.get("text") or "")
        else:
            chars[key] += len(content or "")
        if m.get("tool_calls"):
            chars["assistant"] += len(json.dumps(m["tool_calls"]))
    tokens = {k: v / CHARS_PER_TOKEN for k, v in chars.items()}
    tokens["images"] = images * IMAGE_TOKENS
    if split:
        tokens = {k: float(split.get(k, 0)) for k in tokens}
    reported = (usage or {}).get("prompt_tokens")
    reported = reported if isinstance(reported, int) and reported > 0 else None
    prompt = reported if reported else (exact if isinstance(exact, int) and exact > 0 else None)
    measured = prompt is not None
    estimate = sum(tokens.values())
    if measured and estimate:
        tokens = {k: v * prompt / estimate for k, v in tokens.items()}
    parts = [{"key": k, "tokens": round(v)} for k, v in tokens.items() if round(v) > 0]
    source = "server" if reported else ("tokenizer" if measured else "estimate")
    return {"used": sum(p["tokens"] for p in parts), "limit": limit or None, "parts": parts, "measured": measured, "source": source,
            "split_exact": bool(split)}


def with_reply(context: dict | None, reply: str) -> dict | None:
    """The breakdown with the final answer added: it joins the conversation, so the next request carries it."""
    extra = round(len(reply or "") / CHARS_PER_TOKEN)
    if not context or not extra:
        return context
    parts = [dict(p) for p in context["parts"]]
    mine = next((p for p in parts if p["key"] == "assistant"), None)
    if mine:
        mine["tokens"] += extra
    else:
        parts.append({"key": "assistant", "tokens": extra})
    return {**context, "parts": parts, "used": context["used"] + extra}


async def _fit_context(client, connection, history, body, tools, mcp_map, msg, emit, shown_notices=frozenset()):
    """Drop tools until the request fits the loaded context; raise if it still can't.

    Returns the tools to use, the context size (None when the server doesn't say), and the exact prompt
    token count when the server can count (None otherwise, so callers fall back to their estimate)."""
    limit = await providers.loaded_context(client, connection)
    if not limit:
        return tools, None, None
    room = limit - CONTEXT_MARGIN

    exact = await exact_prompt_tokens(client, connection, body)
    count = exact if exact else estimate_tokens(history, body.get("tools"))
    for label, keep in (("Apps were", lambda t: not _is_app(t, mcp_map)), ("Tools were", lambda t: False)):
        if count <= room or not body.get("tools"):
            break
        smaller = [t for t in tools if keep(t)]
        if len(smaller) == len(tools):
            continue
        tools = smaller
        if tools:body["tools"] = tools
        else:body.pop("tools", None)
        await _note(msg, emit, f"{label} left out to fit {connection['model']}'s {limit:,}-token context. Raise its context length on the model server to use them.", shown_notices)
        exact = await exact_prompt_tokens(client, connection, body)
        count = exact if exact else estimate_tokens(history, body.get("tools"))
    if count > room:
        raise RuntimeError(f"{connection['model']} is loaded with a {limit:,}-token context, but this conversation needs about {count:,} tokens. "
                           "Raise the model's context length on the model server (in LM Studio: My Models → model settings → Context Length; "
                           "in Ollama: set OLLAMA_CONTEXT_LENGTH, e.g. 32768, and restart it), reload it, and try again.")
    return tools, limit, exact


def _trim_context(history: list):
    """Stub out the oldest tool outputs when the conversation outgrows the context."""
    total = sum(len(m.get("content") or "") for m in history)
    for m in history:
        if total <= CTX_CHAR_BUDGET:
            break
        if m["role"] == "tool" and len(m["content"]) > 200:
            total -= len(m["content"]) - 60
            m["content"] = "[older tool output removed to save space]"


async def authorize(conn, tool: str, args: dict, step: dict, approve=None, changed=None) -> str | None:
    mode, reason = permissions.decide(conn, tool, args)
    if mode == "allow":
        return None
    if mode == "block":
        step["error"] = "Blocked in Settings → Connectors"
        return "Error: the user has blocked this tool. Don't try to do the same thing another way."
    if approve is None:
        step["error"] = "Needs your approval, which isn't possible here"
        return "Error: this action needs the user's approval, which isn't possible here. It was not run."
    step.update(id=secrets.token_urlsafe(12), status="approval", reason=reason)
    if changed:
        await changed()
    try:
        decision = await approve(step, conn, tool)
    except BaseException:
        step["status"] = "stopped"
        raise
    if decision["approve"]:
        step["status"] = "approved"
        if changed:
            await changed()
        return None
    if decision.get("expired"):
        step["status"] = "expired"
        return "Not run: this action needs the user's approval and nobody answered in time. Carry on without it."
    note = decision.get("note")
    step.update(status="denied", **({"note": note} if note else {}))
    return "Not run: the user declined this action." + (f" Their note: {note}" if note else
                                                        " Don't retry it or work around it; continue without it or ask what they'd prefer.")


async def _run_tool(name: str, args: dict, mcp_map: dict, step: dict, user_id: int | None = None,
                    settings: dict | None = None, connection: dict | None = None, images: dict | None = None,
                    approve=None, changed=None) -> str:
    if name in {"create_reminder", "list_reminders", "cancel_reminder"}:
        step.update(type="reminder", action=name)
        if user_id is None:
            step["error"] = "Sign in to use reminders"
            return "Error: " + step["error"]
        try:
            if name == "create_reminder":
                result = reminders.create(user_id, args.get("message"), delay_seconds=args.get("delay_seconds"), at=args.get("at"))
                step.update(message=result["message"], due=result["due"])
                return json.dumps({"id": result["id"], "message": result["message"], "due": clock.from_ts(result["due"], clock.for_user(user_id)).isoformat(), "status": "pending", "delivery": "ntfy; keep the encore web server running"})
            if name == "list_reminders":
                return json.dumps(reminders.list_for(user_id))
            cancelled = reminders.cancel(user_id, int(args["id"]))
            if not cancelled:
                raise ValueError("Reminder is already sent, sending, cancelled, or not found")
            return "Reminder cancelled."
        except (ValueError, TypeError, KeyError, OverflowError) as exc:
            step["error"] = str(exc)
            return "Error: " + str(exc)
    if name in MEMORY_TOOL_NAMES and user_id is None:
        step.update(type="memory", error="Memory is unavailable in this conversation")
        return "Error: memory is unavailable in this conversation"
    if name == "save_memory":
        fact = str(args.get("fact") or args.get("content") or "").strip()
        step.update(type="memory", action="saved", content=fact)
        try:
            mid = memory.add(user_id, fact)
            step["id"] = mid
            return f"Saved to memory as [{mid}]."
        except ValueError as e:
            step["error"] = str(e)
            return f"Error: {e}"
    if name == "update_memory":
        step.update(type="memory", action="updated", content=str(args.get("fact") or args.get("content") or "").strip())
        try:
            fact = memory.update(user_id, int(args.get("id")), step["content"])
        except (TypeError, ValueError) as e:
            step["error"] = str(e)
            return f"Error: {e}"
        if fact is None:
            step["error"] = "no such memory"
            return "Error: no memory with that id."
        step.update(id=int(args["id"]), content=fact)
        return f"Updated memory [{step['id']}]."
    if name == "delete_memory":
        step.update(type="memory", action="deleted")
        try:
            removed = memory.delete(user_id, int(args.get("id")))
        except (TypeError, ValueError):
            removed = None
        if removed is None:
            step["error"] = "no such memory"
            return "Error: no memory with that id."
        step["content"] = removed
        return f"Deleted memory: {removed}"
    if name == "web_search":
        step.update(type="search", query=args.get("query", ""))
        try:
            res = await asyncio.to_thread(webtools.web_search, step["query"], 6, bool(args.get("news")))
            step["results"] = res
            return json.dumps([{"n": i + 1, **r} for i, r in enumerate(res)])
        except Exception as e:
            step["error"] = str(e)
            return f"Error: {e}"
    if name == "open_url":
        step.update(type="open", url=args.get("url", ""))
        try:
            d = await asyncio.to_thread(webtools.fetch_page, step["url"])
            step.update(title=d["title"], url=d["url"])
            return f"URL: {d['url']}\nTitle: {d['title']}\n\n{d['text']}" + ("\n\n[page truncated]" if d["truncated"] else "")
        except Exception as e:
            step["error"] = str(e)
            return f"Error: {e}"
    if name == "browser":
        return await browser.run_tool(user_id, args, step)
    if name == "generate_image":
        prompt = str(args.get("prompt") or "").strip()
        step.update(type="image", prompt=prompt[:1000])
        if not prompt or not images:
            step["error"] = "Image generation is unavailable here" if prompt else "No prompt"
            return "Error: " + step["error"]
        try:
            out = await imagegen.generate(images["owner"], images["url"], images["workflow"], prompt, args.get("shape") and str(args["shape"]), connection)
            step.update(url=out["url"], width=out["width"], height=out["height"], secs=out["secs"])
            return f"Image created ({out['width']}x{out['height']}) and shown to the user."
        except ValueError as e:
            step["error"] = str(e)
            return f"Error: {e}"
    if name in mcp_map:
        conn, tool, args = mcp.route(mcp_map[name], args)
        if conn is None:
            step.update(type="mcp", tool=tool, error=args[7:])
            return args
        step.update(type="mcp", server=conn.cfg["name"], tool=tool, args=args)
        refused = await authorize(conn, tool, args, step, approve, changed)
        if refused:
            return refused
        out = await mcp.call(conn, tool, args)
        step["preview"] = out[:400]
        if out.startswith("Error:"):
            step["error"] = out[6:].strip()[:300]
        return out
    step.update(type="mcp", server="?", tool=name, error="unknown tool")
    return f"Error: unknown tool {name}"


def _images_finish_reply(call_list, msg, connection) -> bool:
    """True when this round only made images, all of them worked, and the model shares its GPU with them."""
    if not connection or connection.get("kind") != "llama" or not call_list:
        return False
    if any(c["function"]["name"] != "generate_image" for c in call_list):
        return False
    made = [s for s in msg["steps"] if s.get("type") == "image"][-len(call_list):]
    return len(made) == len(call_list) and all(s.get("url") for s in made)


async def warm_cache(client, connection, body: dict, affinity: str | None, user_id: int | None) -> dict:
    """Have the model server read a conversation now, while the user types its next message: the request is the
    one the reply will send, without that message, and asks for a single token. Servers that keep processed
    prompts (llama.cpp, Strata, vLLM, SGLang) then only read the new message when it's sent."""
    warm = {**body, "max_tokens": 1, "temperature": 0}
    warm.pop("cache_prompt", None)
    connection = connection | {"max_tokens": 1} if connection else None
    result = {"warmed": True}
    async for payload in providers.stream(client, connection, warm, LLAMA, affinity=affinity):
        u = payload.get("usage")
        if u:
            details = u.get("prompt_tokens_details") or {}
            result.update(prompt_tokens=u.get("prompt_tokens"), cached_tokens=details.get("cached_tokens"))
            # Its tokens aren't counted (the reply counts them again); its GPU time and energy are.
            usage.record(user_id, "warmup", {"prompt_tokens": 0, "completion_tokens": 0, "_encore": u.get("_encore")},
                         connection["model"] if connection else None)
    return result


def replay(m: dict) -> list[dict]:
    """A saved message as model history. A reply that made images is sent as the generate_image calls it really
    was: shown as plain text ("Here's your dragon…"), the model learns to answer that way without the tool."""
    made = [s for s in m.get("steps") or [] if s.get("type") == "image" and s.get("url")] if m.get("role") == "assistant" else []
    if not made:
        out = {"role": m["role"], "content": m["content"]}
        if m.get("role") == "user" and m.get("sent"):
            out["_sent"] = m["sent"]      # see with_clock
        return [out]
    calls = [{"id": f"img{i}", "type": "function", "function": {"name": "generate_image", "arguments": json.dumps({"prompt": s.get("prompt", "")})}}
             for i, s in enumerate(made)]
    out = [{"role": "assistant", "content": "", "tool_calls": calls}]
    out += [{"role": "tool", "tool_call_id": c["id"], "content": "Image created and shown to the user."}
            for c, s in zip(calls, made)]
    if m.get("content"):
        out.append({"role": "assistant", "content": m["content"]})
    return out


def image_tools(settings: dict, user_id) -> bool:
    return user_id is not None and bool(settings.get("comfyui_url")) and bool(settings.get("image_workflow"))


def browser_offered(web: bool, user_id: int | None, usage_kind: str = "chat", is_helper: bool = False) -> bool:
    """The browser comes with web access, for a signed-in user's own chats and tasks. Not in incognito (it keeps the
    user's cookies), and not for helpers (they'd fight over the one browser)."""
    return (bool(web) and user_id is not None and usage_kind != "incognito" and not is_helper
            and browser.available())


def thinking_options(think=False, reasoning_level=None):
    level = reasoning_level if reasoning_level is not None else ("high" if think else "off")
    if level not in {"off", "low", "high", "xhigh"}:
        raise ValueError("Unsupported reasoning level")
    return {"enable_thinking": level != "off", "reasoning_effort": level}


async def run_agent(history: list, *, settings: dict, web: bool, think: bool, use_mcp: bool,
                    budget: int, on_event=None, user_id: int | None = None, use_memory: bool = False, usage_kind: str = "chat", reasoning_level: str | None = None, connection: dict | None = None, shown_notices=frozenset(), affinity: str | None = None,
                    helpers: bool = False, is_helper: bool = False, images: dict | None = None, ask=None, warm: bool = False,
                    extra_tools: dict | None = None, approve=None, backup: dict | None = None, must_finish: bool = False) -> dict:
    """Run until the model gives a final answer and return that message. `history` starts with the system message.

    extra_tools: {name: (spec, handler[, free])} the caller adds; `await handler(args, step)` returns the result text.
    A free tool doesn't count against the budget and stays on offer once the budget is used up.
    must_finish: for background jobs. A reply that got stuck or was cut off is retried, then raises RuntimeError.

    warm: build the first request exactly as a reply would, but only have the server read it (see warm_cache), so
    the reply to the message the user is typing starts from a processed prompt. Returns warm_cache's result.

    on_event(kind, msg) is awaited on progress: "content", "reasoning", "steps", "content_set", and for a helper
    "endpoint" (the name of the server answering). helpers offers the delegate tool: helper agents that run
    this same loop in parallel, each with its own affinity so a pool spreads them over its servers.

    ask, when the user is watching: awaited with a question step (from ask_user) and returns their answer. It also
    turns on update_plan, a checklist sent to on_event as "plan".
    """
    msg = {"role": "assistant", "content": "", "reasoning": "", "steps": []}
    emit = on_event or (lambda *a: asyncio.sleep(0))
    tools, mcp_map, app_specs, finds = [], {}, [], 0
    if web:
        tools += WEB_TOOLS
    if browser_offered(web, user_id, usage_kind, is_helper):
        tools.append(browser.TOOL)
    if use_mcp:
        app_specs, mcp_map = mcp.tool_specs()
        tools += toolbox.pack(app_specs)
    if user_id is not None and usage_kind == "chat" and not is_helper:
        tools += REMINDER_TOOLS
    if use_memory and user_id is not None:
        tools += MEMORY_TOOLS
    if helpers and not is_helper:
        tools += [DELEGATE_TOOL]
    asked = helpers_requested(history) if helpers and not is_helper else None
    if images is None and image_tools(settings, user_id):
        images = {"url": settings["comfyui_url"], "workflow": settings["image_workflow"], "owner": user_id}
    if images:
        tools.append(imagegen.tool_for(images["workflow"]))
    if ask is not None and not is_helper:
        tools += [PLAN_TOOL, ASK_TOOL]
    extra_tools = extra_tools or {}
    tools += [v[0] for v in extra_tools.values()]
    free_tools = {n for n, v in extra_tools.items() if len(v) > 2 and v[2]}
    plan_calls, browser_calls = 0, 0
    allowed_tool_names = {tool["function"]["name"] for tool in tools}
    calls_used, tokens, gen_s, think_start, cutoffs = 0, 0, 0.0, None, 0
    started, sent = time.perf_counter(), time.time()
    limit, context, exact = None, None, None

    async def use_backup(exc):
        nonlocal connection, backup, loading
        failed, connection, backup = connection, backup, None
        if isinstance(exc, httpx.TransportError):
            providers.mark_down(failed)
        old = failed["model"] if failed else "Qwen4-35B-A3B (local)"
        if history and isinstance(history[0].get("content"), str):
            history[0]["content"] = history[0]["content"].replace(json.dumps(old), json.dumps(connection["model"]), 1)
        msg["model"] = connection["model"]
        msg["steps"].append({"type": "notice", "backup": True, "text": providers.backup_note(failed, connection, exc)})
        await emit("model", connection["model"])
        await emit("steps", msg)
        loading = on_event is not None and await providers.model_loaded(client, connection) is False
        if loading:
            await emit("loading", connection["model"])

    loading = False
    async with httpx.AsyncClient(timeout=httpx.Timeout(600, connect=10)) as client:
        if backup and not warm and providers.is_down(connection):
            await use_backup(None)
        # On-demand servers (LM Studio) load the model on first request; show that until output arrives.
        loading = on_event is not None and connection is not None and await providers.model_loaded(client, connection) is False
        if loading:
            await emit("loading", connection["model"])
        while True:
            offer_tools = tools and calls_used < budget
            _trim_context(history)
            messages = with_clock(history, settings, sent)
            if asked and "delegate" in allowed_tool_names:
                messages = _ask_for_helpers(messages, asked)
            body = {"messages": messages, "stream": True, "temperature": max(settings.get("temp", 0.7), cutoff.RETRY_TEMPERATURE) if cutoffs else settings.get("temp", 0.7),
                    "stream_options": {"include_usage": True}, "top_p": 0.8, "top_k": 20, "chat_template_kwargs": thinking_options(think, reasoning_level)}
            if usage_kind == "incognito":
                body["cache_prompt"] = False
            if offer_tools:
                body["tools"] = tools
            elif tools and free_tools:
                body["tools"] = [t for t in tools if t["function"]["name"] in free_tools]
            if connection is not None:
                tools, limit, exact = await _fit_context(client, connection, history, body, tools, mcp_map, msg, emit, shown_notices)
                allowed_tool_names = {tool["function"]["name"] for tool in tools}
            if warm:
                return await warm_cache(client, connection, body, affinity, user_id)
            # An estimate now, so the header shows the request while it runs; the server's count replaces it after.
            await emit("context", context_breakdown(body["messages"], body.get("tools"), limit, exact=exact))
            # Each part's exact size, counted by the server beside the request (no inference, a few ms each).
            split_task = asyncio.create_task(safe_parts(client, connection, body))
            round_text, calls, finish = "", {}, None
            watch = cutoff.Watch()
            stream = providers.stream(client, connection, body, LLAMA, affinity=affinity, report_endpoint=is_helper)
            t0 = time.perf_counter()
            native_content = None
            streamed = False
            round_usage = None
            thought = len(msg["reasoning"])
            try:
                async for payload in stream:
                    if "_endpoint" in payload:
                        await emit("endpoint", payload["_endpoint"]["name"])
                        continue
                    streamed = True
                    if loading:
                        loading = False
                        await emit("loaded", None)
                    if "_native_content" in payload:native_content = payload["_native_content"]
                    if payload.get("usage"):
                        round_usage = payload["usage"]
                        usage.record(user_id, usage_kind, payload["usage"], connection["model"] if connection else None)
                    ch = (payload.get("choices") or [None])[0]
                    if not ch:
                        continue
                    d = ch.get("delta") or {}
                    finish = ch.get("finish_reason") or finish
                    if d.get("reasoning_content"):
                        think_start = think_start or time.perf_counter()
                        msg["reasoning"] += d["reasoning_content"]
                        tokens += 1
                        await emit("reasoning", d["reasoning_content"])
                    if d.get("content"):
                        d["content"] = BOX_MARKERS.sub("", d["content"])
                    if d.get("content"):
                        if think_start and "thinkSecs" not in msg:
                            msg["thinkSecs"] = max(1, round(time.perf_counter() - think_start))
                        round_text += d["content"]
                        msg["content"] += d["content"]
                        tokens += 1
                        await emit("content", d["content"])
                    for tc in d.get("tool_calls") or []:
                        c = calls.setdefault(tc.get("index", 0), {"id": "", "type": "function",
                                                                   "function": {"name": "", "arguments": ""}})
                        c["id"] = tc.get("id") or c["id"]
                        fn = tc.get("function") or {}
                        c["function"]["name"] += fn.get("name") or ""
                        c["function"]["arguments"] += fn.get("arguments") or ""
                        tokens += 1
                    if watch.feed(d):
                        await stream.aclose()       # hangs up, so the server stops writing too
                        break
            except (RuntimeError, httpx.TransportError) as exc:
                # Prompt too long for the loaded context: retry with fewer tools.
                overflow = not streamed and CONTEXT_OVERFLOW.search(str(exc))
                if backup and not overflow and not (round_text or calls or len(msg["reasoning"]) > thought) and providers.unavailable(exc):
                    await use_backup(exc)
                    continue
                if overflow:
                    providers.learn_context(connection, exc)    # so the next fit check knows the real size
                smaller, label = _drop_tools(tools, mcp_map) if overflow else (None, None)
                if smaller is None and overflow:
                    model = connection["model"] if connection else "The model"
                    raise RuntimeError(f"This conversation is too long for {model}'s context, even without tools. Raise the model's context length "
                                       "on the model server (in LM Studio: My Models → model settings → Context Length), reload it, or start a new chat.") from exc
                if smaller is None:
                    raise
                tools = smaller
                allowed_tool_names = {tool["function"]["name"] for tool in tools}
                model = connection["model"] if connection else "the model"
                await _note(msg, emit, f"{label} left out because the prompt was too long for {model}'s context. Raise its context length on the model server to use them.", shown_notices)
                continue
            gen_s += time.perf_counter() - t0
            context = context_breakdown(body["messages"], body.get("tools"), limit, round_usage, exact=exact, split=await split_task)
            await emit("context", context)

            if watch.stuck:
                msg["reasoning"] = cutoff.trim(msg["reasoning"])
                kept = cutoff.trim(round_text)
                if kept != round_text:
                    msg["content"] = msg["content"][: len(msg["content"]) - len(round_text)] + kept
                    round_text = kept
                    await emit("content_set", msg["content"])
            if must_finish and (watch.stuck or finish == "length"):
                # Nobody is watching this job: a reply that never ended must not pass for a finished one.
                if cutoffs >= cutoff.MAX_RETRIES and not backup:
                    raise RuntimeError(cutoff.failure(watch.stuck))
                switch = cutoffs >= cutoff.MAX_RETRIES
                cutoffs = 0 if switch else cutoffs + 1
                if round_text:
                    msg["content"] = msg["content"][: len(msg["content"]) - len(round_text)]
                    await emit("content_set", msg["content"])
                cutoff.retry(history, watch.stuck)
                if switch:
                    await use_backup(cutoff.reason(watch.stuck))
                else:
                    await _note(msg, emit, cutoff.notice(watch.stuck), shown_notices)
                continue
            if watch.stuck:
                await _note(msg, emit, "The model got stuck repeating itself, so encore stopped it.", shown_notices)
            if not calls or watch.stuck or finish == "length":
                break

            cutoffs = 0
            # Tool calls: hide any preamble text, run them, loop.
            if round_text:
                msg["content"] = msg["content"][: len(msg["content"]) - len(round_text)]
                await emit("content_set", msg["content"])
            call_list = [calls[k] for k in sorted(calls)]
            for i, c in enumerate(call_list):     # some servers leave ids out; results are matched to calls by id
                c["id"] = c["id"] or f"call_{secrets.token_hex(6)}_{i}"
            history.append({"role": "assistant", "content": round_text, "tool_calls": call_list, **({"_anthropic_content": native_content} if native_content else {})})
            started_helpers, over_budget = {}, set()
            for call in call_list:
                if call["function"]["name"] == "delegate" and "delegate" in allowed_tool_names and len(started_helpers) < MAX_HELPERS:
                    # Helpers count against the tool budget, or a model that keeps delegating would never stop.
                    if calls_used >= budget:
                        over_budget.add(call["id"])
                        continue
                    calls_used += 1
                    try:
                        args = json.loads(call["function"]["arguments"] or "{}")
                    except ValueError:
                        args = {}
                    step = {"type": "agent", "title": str(args.get("title") or "")[:120], "task": str(args.get("task") or "")[:4000],
                            "steps": [], "pending": True}
                    msg["steps"].append(step)
                    started_helpers[call["id"]] = (step, asyncio.create_task(_run_helper(
                        step, args, msg, emit, settings=settings, web=web, use_mcp=use_mcp, user_id=user_id, usage_kind=usage_kind,
                        reasoning_level=reasoning_level, connection=connection, affinity=f"{affinity or 'chat'}:{call['id']}", approve=approve, backup=backup)))
            if started_helpers:
                asked = None
                await emit("steps", msg)
            try:
                for call in call_list:
                    name = call["function"]["name"]
                    if call["id"] in started_helpers:
                        step, task = started_helpers[call["id"]]
                        result = await task
                        step.pop("pending", None)
                        await emit("steps", msg)
                        history.append({"role": "tool", "tool_call_id": call["id"], "content": result})
                        continue
                    if call["id"] in over_budget:
                        history.append({"role": "tool", "tool_call_id": call["id"], "content": "Skipped: tool budget used up."})
                        continue
                    if name == "delegate" and name in allowed_tool_names:
                        history.append({"role": "tool", "tool_call_id": call["id"], "content":
                                        f"Error: start at most {MAX_HELPERS} helpers at once. Start this one after the others report back."})
                        continue
                    if name in PLAN_TOOL_NAMES and name in allowed_tool_names:     # not counted against the budget
                        try:
                            args = json.loads(call["function"]["arguments"] or "{}")
                        except ValueError:
                            args = {}
                        if name == "update_plan":
                            items, result = clean_plan(args)
                            if items is not None:
                                msg["plan"], plan_calls = items, 0
                                await emit("plan", items)
                        else:
                            step = clean_question(args, call["id"])
                            if isinstance(step, str):
                                result = step
                            else:
                                msg["steps"].append(step)
                                await emit("steps", msg)
                                step["answer"] = str(await ask(step))[:4000]
                                step["status"] = "answered"
                                await emit("steps", msg)
                                result = answer_text(step)
                        history.append({"role": "tool", "tool_call_id": call["id"], "content": result})
                        continue
                    if name == toolbox.FIND and name in allowed_tool_names:
                        try:
                            args = json.loads(call["function"]["arguments"] or "{}")
                        except ValueError:
                            args = {}
                        query = str(args.get("query") or "")[:300] if isinstance(args, dict) else ""
                        finds += 1
                        if finds > toolbox.FREE_FINDS:
                            calls_used += 1
                        msg["steps"].append({"type": "tools", "query": query})
                        await emit("steps", msg)
                        history.append({"role": "tool", "tool_call_id": call["id"], "content": toolbox.find(app_specs, query)})
                        continue
                    is_memory = name in MEMORY_TOOL_NAMES and name in allowed_tool_names
                    # Browser actions have their own limit: a few clicks through a site would use up a chat's budget.
                    is_browser = name == "browser" and name in allowed_tool_names
                    if is_browser and browser_calls >= browser.CALLS_PER_REPLY:
                        history.append({"role": "tool", "tool_call_id": call["id"], "content":
                                        "Skipped: you've used all your browser actions for this reply. Tell the user where you got to."})
                        continue
                    if calls_used >= budget and not is_memory and not is_browser and name not in free_tools:
                        history.append({"role": "tool", "tool_call_id": call["id"],
                                        "content": "Skipped: tool budget used up."})
                        continue
                    if is_browser:
                        browser_calls += 1
                    elif not is_memory and name not in free_tools:   # memory and free tools don't count against the budget
                        calls_used += 1
                    try:
                        args = json.loads(call["function"]["arguments"] or "{}")
                    except ValueError:
                        args = {}
                    problem, by_lookup = None, toolbox.CALL in allowed_tool_names
                    if name == toolbox.CALL and by_lookup:
                        name, args, problem = toolbox.unwrap(args, app_specs)
                    step = {"pending": True}
                    if is_browser:
                        step.update(type="browser", label=browser.describe(user_id, args))
                    msg["steps"].append(step)
                    await emit("steps", msg)
                    if problem:
                        step.update(type="mcp", server="encore", tool=name or toolbox.CALL, error=problem.removeprefix("Error: ")[:300])
                        result = problem
                    elif name not in allowed_tool_names and not (by_lookup and name in mcp_map):
                        step.update(type="mcp", server="encore", tool=name, error="Tool unavailable in this conversation")
                        result = "Error: tool unavailable in this conversation"
                    elif name in extra_tools:
                        try:
                            result = await extra_tools[name][1](args, step)
                        except Exception as exc:  # noqa: BLE001 - the model hears what went wrong and carries on
                            step["error"] = str(exc)[:300] or type(exc).__name__
                            result = f"Error: {step['error']}"
                    else:
                        result = await _run_tool(name, args, mcp_map, step, user_id, settings, connection, images,
                                                 approve=approve, changed=lambda: emit("steps", msg))
                    step.pop("pending", None)
                    await emit("steps", msg)
                    plan_calls += 1
                    nudge = plan_reminder(msg.get("plan"), plan_calls)
                    if nudge:
                        result, plan_calls = result + nudge, 0
                    history.append({"role": "tool", "tool_call_id": call["id"], "content": result})
            finally:
                pending = [task for _, task in started_helpers.values() if not task.done()]
                for task in pending:
                    task.cancel()
                if pending:
                    await asyncio.gather(*pending, return_exceptions=True)
            if _images_finish_reply(call_list, msg, connection):
                # The image is the answer. A caption would first reload the chat model onto the GPU the image
                # model just used and re-read the whole conversation, which takes far longer than the image.
                if round_text:
                    msg["content"] += round_text
                    await emit("content_set", msg["content"])
                break
            if calls_used >= budget:
                history[-1]["content"] += ("\n\n[You have used all your tool calls. Do not call any more tools"
                                           + (f" except {', '.join(sorted(free_tools))}" if free_tools else "")
                                           + " — write your final answer now using what you found.]")

    msg["content"] = BOX_MARKERS.sub("", TOOL_CALL_TEXT.sub("", msg["content"])).strip()
    plan = msg.get("plan")
    if plan and any(i["status"] != "done" for i in plan):
        # The reply is finished, so the checklist is too: close it out instead of leaving items stuck in progress.
        msg["plan"] = [{**i, "status": "done"} for i in plan]
        await emit("plan", msg["plan"])
    if context:
        msg["context"] = with_reply(context, msg["content"])
    if tokens and gen_s:
        msg["stats"] = f"{tokens / gen_s:.1f} tok/s · {_duration(time.perf_counter() - started)}"
    return msg


async def _run_helper(step: dict, args: dict, parent: dict, emit, *, settings: dict, web: bool, use_mcp: bool,
                      user_id: int | None, usage_kind: str, reasoning_level: str | None, connection: dict | None, affinity: str, approve=None, backup: dict | None = None) -> str:
    """One helper agent: this same loop on its own conversation. Its steps show inside its step in the parent."""
    task = step["task"].strip()
    if not task:
        step["error"] = "No task given"
        return "Error: give the helper a task."

    async def on_event(kind, payload):
        if kind == "steps":
            step["steps"] = [s for s in payload["steps"] if s.get("type") != "notice"]
            await emit("steps", parent)
        elif kind == "endpoint":
            step["endpoint"] = payload
            await emit("steps", parent)

    history = [{"role": "system", "content": helper_prompt(web=web, mcp_on=use_mcp, model_name=connection["model"] if connection else None, settings=settings)},
               {"role": "user", "content": task}]
    try:
        result = await run_agent(history, settings={"temp": settings.get("temp", 0.7), "timezone": settings.get("timezone", "")}, web=web, think=False, use_mcp=use_mcp,
                                 budget=HELPER_TOOL_BUDGET, on_event=on_event, user_id=user_id, usage_kind=usage_kind,
                                 reasoning_level=reasoning_level, connection=connection, affinity=affinity, is_helper=True, approve=approve, backup=backup)
    except asyncio.CancelledError:
        raise
    except Exception as exc:  # noqa: BLE001
        error = (providers.describe_error(exc, connection) if isinstance(exc, httpx.HTTPError) else str(exc))[:500] or type(exc).__name__
        step["error"] = error
        return f"Error: the helper failed: {error}"
    report = result["content"].strip()
    step["report"] = report[:20000]
    if result.get("stats"):
        step["stats"] = result["stats"]
    return report or "The helper finished without a result."
