"""Image generation through a ComfyUI server, using any workflow the user picks.

A workflow is ComfyUI's API format (Workflow → Export (API)): {node_id: {"class_type", "inputs"}}. Encore fills in the
prompt, the seed and the image size, then returns the first image the workflow outputs. It finds those inputs itself:

- prompt: a text input containing {{prompt}}, else the text of the node feeding a sampler's "positive" input
- seed: every integer input named seed or noise_seed, randomized per image
- size: integer width/height inputs on latent-image nodes (or {{width}}/{{height}}), scaled to the requested shape
"""
import asyncio
import base64
import copy
import json
import random
import re
import secrets
import time
from pathlib import Path
from urllib.parse import urlsplit

import httpx

from . import db, providers

IMAGE_DIR = db.ROOT / "data" / "images"
TEMPLATE_DIR = Path(__file__).resolve().parent / "workflows"
NAME = re.compile(r"[A-Za-z0-9_-]{8,40}\.(png|jpg|webp|gif)")
UPLOAD = re.compile(r"data:image/(png|jpeg|webp|gif);base64,([A-Za-z0-9+/=]+)")
MAX_UPLOAD_BYTES = 5 * 1024 * 1024
MAX_WORKFLOW_BYTES = 300_000
MODEL_FILE = re.compile(r"\.(safetensors|sft|ckpt|pt|pth|bin|gguf)$", re.I)
TEXT_INPUTS = ("text", "prompt", "text_g", "text_l", "positive")
SHAPES = {"square": (1, 1), "portrait": (2, 3), "landscape": (3, 2), "wide": (16, 9), "tall": (9, 16)}


def normalize_url(url: str) -> str:
    url = url.strip().rstrip("/")
    if not url:
        return ""
    parts = urlsplit(url)
    if parts.scheme not in ("http", "https") or not parts.hostname or parts.username or parts.password or parts.query or parts.fragment:
        raise ValueError("Enter the ComfyUI address as http(s)://host:port, without credentials, query or fragment")
    return url


# ---------------------------------------------------------------- workflows
def parse_workflow(value) -> dict:
    """A workflow in API format, from JSON text or an object; raises ValueError with a fix when it isn't one."""
    if isinstance(value, str):
        if len(value.encode()) > MAX_WORKFLOW_BYTES:
            raise ValueError("That workflow is too large.")
        try:
            value = json.loads(value)
        except ValueError as exc:
            raise ValueError("That file isn't valid JSON.") from exc
    if isinstance(value, dict) and isinstance(value.get("workflow"), dict) and "class_type" not in value["workflow"]:
        value = value["workflow"]          # one of Encore's template files
    if isinstance(value, dict) and "nodes" in value and "links" in value:
        raise ValueError("This is ComfyUI's editor format. In ComfyUI use Workflow → Export (API) and upload that file.")
    if not isinstance(value, dict) or not value or not all(
            isinstance(n, dict) and isinstance(n.get("class_type"), str) and isinstance(n.get("inputs"), dict) for n in value.values()):
        raise ValueError("That isn't a ComfyUI workflow in API format (Workflow → Export (API)).")
    if len(json.dumps(value)) > MAX_WORKFLOW_BYTES:
        raise ValueError("That workflow is too large.")
    return value


def templates() -> list[dict]:
    """Starter workflows shipped as JSON files in backend/workflows."""
    out = []
    for path in sorted(TEMPLATE_DIR.glob("*.json")):
        try:
            data = json.loads(path.read_text())
            out.append({"id": path.stem, "name": data.get("name") or path.stem, "description": data.get("description", ""),
                        "workflow": parse_workflow(data["workflow"])})
        except (OSError, ValueError, KeyError):
            continue
    return out


def _linked(value):
    return isinstance(value, list) and len(value) == 2 and isinstance(value[0], (str, int))


def _placeholders(wf, name):
    return [(nid, key) for nid, node in wf.items() for key, v in node["inputs"].items()
            if isinstance(v, str) and "{{" + name + "}}" in v]


def prompt_targets(wf: dict) -> list[tuple[str, str]]:
    """Where the prompt goes: {{prompt}} placeholders, else the text behind each sampler's positive input."""
    found = _placeholders(wf, "prompt")
    if found:
        return found
    for node in wf.values():
        start = node["inputs"].get("positive")
        seen, todo = set(), [start] if _linked(start) else []
        while todo:
            nid = str(todo.pop(0)[0])
            if nid in seen or nid not in wf:
                continue
            seen.add(nid)
            inputs = wf[nid]["inputs"]
            key = next((k for k in TEXT_INPUTS if isinstance(inputs.get(k), str)), None)
            if key:
                found.append((nid, key))
                break
            todo += [v for v in inputs.values() if _linked(v)]
    if not found:
        # A workflow with exactly one text box: that's the prompt.
        texts = [(nid, k) for nid, n in wf.items() for k in TEXT_INPUTS if isinstance(n["inputs"].get(k), str)]
        if len(texts) == 1:
            found = texts
    return list(dict.fromkeys(found))


def size_targets(wf: dict) -> list[str]:
    """Nodes whose width/height set the image size."""
    marked = {nid for nid, _ in _placeholders(wf, "width") + _placeholders(wf, "height")}
    if marked:
        return sorted(marked)
    return [nid for nid, n in wf.items() if "latent" in n["class_type"].lower()
            and isinstance(n["inputs"].get("width"), int) and isinstance(n["inputs"].get("height"), int)]


def seed_targets(wf: dict) -> list[tuple[str, str]]:
    return [(nid, k) for nid, n in wf.items() for k in ("seed", "noise_seed") if isinstance(n["inputs"].get(k), int)]


def tool_for(wf: dict) -> dict:
    props = {"prompt": {"type": "string", "description": "Detailed English description: subject, setting, style, lighting, composition. "
                                                         "Put any text that should appear in the image in quotes."}}
    if size_targets(wf):
        props["shape"] = {"type": "string", "enum": list(SHAPES), "description": "Image shape. Default square."}
    return {"type": "function", "function": {
        "name": "generate_image", "description": "Create an image from a text description. The image is shown to the user under your reply.",
        "parameters": {"type": "object", "properties": props, "required": ["prompt"]}}}


def _base_size(wf, targets):
    for nid in targets:
        w, h = wf[nid]["inputs"].get("width"), wf[nid]["inputs"].get("height")
        if isinstance(w, int) and isinstance(h, int) and w > 0 and h > 0:
            return w, h
    return 1024, 1024


def _shape_size(base, shape):
    """The workflow's own pixel count in the requested aspect, in steps of 64."""
    rw, rh = SHAPES.get(shape, SHAPES["square"])
    w = (base[0] * base[1] * rw / rh) ** 0.5
    return max(256, round(w / 64) * 64), max(256, round(w * rh / rw / 64) * 64)


def fill(wf: dict, prompt: str, shape: str | None, seed: int) -> tuple[dict, int, int]:
    """A copy of the workflow ready to queue, and the image size it will make."""
    wf = copy.deepcopy(wf)
    targets = prompt_targets(wf)
    if not targets:
        raise ValueError("Couldn't tell where the prompt goes in this workflow. Type {{prompt}} into its prompt box in ComfyUI and export it again.")
    for nid, key in targets:
        v = wf[nid]["inputs"][key]
        wf[nid]["inputs"][key] = v.replace("{{prompt}}", prompt) if "{{prompt}}" in v else prompt
    for nid, key in seed_targets(wf):
        wf[nid]["inputs"][key] = seed
    sized = size_targets(wf)
    width, height = _base_size(wf, sized)
    if sized and shape:
        width, height = _shape_size((width, height), shape)
    for nid in sized:
        inputs = wf[nid]["inputs"]
        for key, val in (("width", width), ("height", height)):
            if isinstance(inputs.get(key), int) or inputs.get(key) == "{{" + key + "}}":
                inputs[key] = val
    return wf, width, height


# ---------------------------------------------------------------- talking to ComfyUI
async def _object_info(client, base, classes):
    info = {}
    for cls in sorted(set(classes)):
        r = await client.get(f"{base}/object_info/{cls}")
        r.raise_for_status()
        data = r.json()
        if cls not in data:
            raise ValueError(f"This ComfyUI doesn't have the node \"{cls}\". Install the custom node it comes from.")
        info[cls] = data[cls]
    return info


def _file_inputs(wf, info):
    """Every input that picks a model file, with the files ComfyUI has for it."""
    out = []
    for nid, node in sorted(wf.items(), key=lambda kv: (len(kv[0]), kv[0])):
        spec = info.get(node["class_type"], {}).get("input", {})
        for key, value in node["inputs"].items():
            options = (spec.get("required", {}).get(key) or spec.get("optional", {}).get(key) or [None])[0]
            if isinstance(value, str) and isinstance(options, list) and (MODEL_FILE.search(value) or any(
                    isinstance(o, str) and MODEL_FILE.search(o) for o in options)):
                title = (node.get("_meta") or {}).get("title") or node["class_type"]
                out.append({"node": nid, "input": key, "title": title, "value": value, "options": options,
                            "missing": value not in options})
    return out


async def inspect(base: str, wf: dict) -> dict:
    """What the settings page shows: the model-file choices and what Encore found to fill in."""
    async with httpx.AsyncClient(timeout=15) as client:
        try:
            stats = (await client.get(f"{base}/system_stats")).json()
            info = await _object_info(client, base, [n["class_type"] for n in wf.values()])
        except httpx.HTTPError as exc:
            raise ValueError(f"Couldn't reach ComfyUI at {base}") from exc
    gpu = (stats.get("devices") or [{}])[0].get("name", "")
    # "cuda:0 NVIDIA GeForce RTX 5070 : cudaMallocAsync" → "NVIDIA GeForce RTX 5070"
    device = re.sub(r"^\S+:\d+\s+", "", gpu.split(" : ")[0]).strip()
    return {"device": device, "files": _file_inputs(wf, info), "prompt": bool(prompt_targets(wf)),
            "size": bool(size_targets(wf)), "seed": bool(seed_targets(wf))}


async def _free_llm(client, connection):
    """Unload the chat model from a llama.cpp router so the image model fits on the same GPU.

    The router loads it again on the next request."""
    if not connection or connection.get("kind") != "llama":
        return False
    root = connection["base_url"].removesuffix("/v1")
    try:
        r = await client.get(f"{root}/models", timeout=5)
        loaded = [m["id"] for m in r.json().get("data", []) if (m.get("status") or {}).get("value") == "loaded"]
        for model in loaded:
            await client.post(f"{root}/models/unload", json={"model": model}, timeout=30)
        if loaded:
            for _ in range(40):   # wait for the GPU memory to be released
                await asyncio.sleep(0.25)
                r = await client.get(f"{root}/models", timeout=5)
                if not any((m.get("status") or {}).get("value") in ("loaded", "unloading") for m in r.json().get("data", [])):
                    break
        return bool(loaded)
    except (httpx.HTTPError, ValueError, KeyError, AttributeError):
        return False


async def generate(user_id: int | None, base: str, wf: dict, prompt: str, shape: str | None = None,
                   connection: dict | None = None) -> dict:
    """Run the workflow. user_id=None (incognito) returns the image inline instead of saving it."""
    seed = random.randrange(2**31)
    graph, width, height = fill(wf, prompt, shape, seed)
    started = time.monotonic()
    async with httpx.AsyncClient(timeout=httpx.Timeout(30, connect=10)) as client:
        try:
            async with providers.lend_gpu(connection if connection and connection.get("kind") == "llama" else None):
                await _free_llm(client, connection)
                data = await _run(client, base, graph, started)
        except httpx.HTTPError as exc:
            raise ValueError(f"Couldn't reach ComfyUI at {base}: {type(exc).__name__}") from exc
    out = {"width": width, "height": height, "seed": seed, "secs": round(time.monotonic() - started, 1)}
    if user_id is None:   # incognito: nothing is written to disk
        return {**out, "url": "data:image/png;base64," + base64.b64encode(data).decode()}
    folder = IMAGE_DIR / str(user_id)
    folder.mkdir(parents=True, exist_ok=True)
    name = secrets.token_urlsafe(12) + ".png"
    (folder / name).write_bytes(data)
    return {**out, "url": f"/api/images/{name}"}


async def _run(client, base, graph, started) -> bytes:
    """Queue the workflow, wait for it and return the first image; always frees ComfyUI's GPU memory after."""
    try:
        r = await client.post(f"{base}/prompt", json={"prompt": graph, "client_id": secrets.token_hex(8)})
        if r.status_code != 200:
            err = r.json()
            detail = (err.get("error") or {}).get("message") or str(err)[:300]
            for node in (err.get("node_errors") or {}).values():
                detail += " " + "; ".join(e.get("details") or e.get("message", "") for e in node.get("errors", []))
            raise ValueError(f"ComfyUI rejected the workflow: {detail.strip()[:500]}")
        pid = r.json()["prompt_id"]
        entry = None
        while time.monotonic() - started < 600:
            await asyncio.sleep(0.5)
            entry = (await client.get(f"{base}/history/{pid}")).json().get(pid)
            status = (entry or {}).get("status") or {}
            if status.get("completed") or status.get("status_str") == "error":
                break
        else:
            raise ValueError("ComfyUI took longer than 10 minutes.")
        status = entry.get("status") or {}
        if status.get("status_str") == "error":
            msg = next((m[1].get("exception_message") for m in status.get("messages", []) if m[0] == "execution_error"), "unknown error")
            raise ValueError(f"ComfyUI failed: {msg.strip()[:500]}")
        image = next((o["images"][0] for o in (entry.get("outputs") or {}).values() if o.get("images")), None)
        if not image:
            raise ValueError("The workflow finished without an image. Make sure it ends in a Save Image or Preview Image node.")
        r = await client.get(f"{base}/view", params={"filename": image["filename"], "subfolder": image.get("subfolder", ""),
                                                     "type": image.get("type", "output")})
        r.raise_for_status()
        return r.content
    finally:
        # Give the GPU back to the chat model.
        try:
            await client.post(f"{base}/free", json={"unload_models": True, "free_memory": True}, timeout=10)
            await asyncio.sleep(1.5)   # ComfyUI frees on its next queue check, not before answering
        except httpx.HTTPError:
            pass


def media_type(name: str) -> str:
    return "image/" + name.rsplit(".", 1)[1].replace("jpg", "jpeg")


def read_upload(image: str) -> tuple[str, bytes]:
    found = UPLOAD.fullmatch(image) if len(image) <= 7_000_000 else None
    if not found:
        raise ValueError("Invalid image attachment")
    try:
        data = base64.b64decode(found[2], validate=True)
    except ValueError as exc:
        raise ValueError("Invalid image attachment") from exc
    if len(data) > MAX_UPLOAD_BYTES:
        raise ValueError("Each image must be 5 MB or smaller")
    return found[1], data


def save_uploads(user_id: int, images: list[str]) -> list[str]:
    ready = [read_upload(image) for image in images]
    folder = IMAGE_DIR / str(user_id)
    folder.mkdir(parents=True, exist_ok=True)
    names = []
    for kind, data in ready:
        names.append(f"{secrets.token_urlsafe(12)}.{kind.replace('jpeg', 'jpg')}")
        (folder / names[-1]).write_bytes(data)
    return names


def data_url(user_id: int, name: str) -> str | None:
    path = path_for(user_id, name)
    if not path:
        return None
    return f"data:{media_type(name)};base64,{base64.b64encode(path.read_bytes()).decode()}"


def remove(user_id: int, names: list[str]):
    for name in names:
        path = path_for(user_id, name)
        if path:
            path.unlink(missing_ok=True)


def path_for(user_id: int, name: str):
    if not NAME.fullmatch(name):
        return None
    p = IMAGE_DIR / str(user_id) / name
    return p if p.is_file() else None
