"""Saved model connections and streaming protocol adapters."""
import asyncio
import copy
import ipaddress
import json
import logging
import os
import re
import time
from contextlib import asynccontextmanager
from urllib.parse import quote, urlsplit
import httpx
from . import db, pool, power, provider_keys

_context_cache = {}
_learned_context = {}   # (base_url, model) -> context size a model server named in an overflow error
# The context size inside overflow errors: llama.cpp "exceeds the available context size (65536 tokens)",
# OpenAI-style "maximum context length is 8192 tokens", LM Studio "context length of 4096".
CONTEXT_IN_ERROR = re.compile(r"(?:available context size|context length(?: is| of)?|context window(?: is| of)?)\s*\(?\s*(\d[\d,]*)\s*tokens", re.I)


KEEP_LOADED_SECONDS = 30 * 86400   # idle TTL before LM Studio unloads the model


class ModelError(RuntimeError):
    def __init__(self, message, status=None):
        super().__init__(message)
        self.status = status


LOAD_FAILED = re.compile(r"(fail\w*|unable|could ?n.t|cannot) to load|not (loaded|found)|no models? (are )?loaded|does not exist|crashed", re.I)
DOWN_SECONDS = 60
_down = {}


def unavailable(exc) -> bool:
    if isinstance(exc, httpx.TransportError):
        return True
    if not isinstance(exc, ModelError):
        return False
    return exc.status is None or exc.status >= 500 or exc.status in (401, 402, 403, 404, 408, 429) or bool(LOAD_FAILED.search(str(exc)))


def _down_key(connection):
    return (connection["base_url"], connection["model"]) if connection else None


def mark_down(connection):
    _down[_down_key(connection)] = time.monotonic() + DOWN_SECONDS


def is_down(connection) -> bool:
    return _down.get(_down_key(connection), 0) > time.monotonic()


def backup_note(failed, backup, exc) -> str:
    name = failed["model"] if failed else "The built-in model"
    if exc is None or isinstance(exc, httpx.TransportError):
        why = f"{name} couldn't be reached"
    else:
        why = f"{name} failed ({str(exc)[:200].rstrip('.')})"
    return f"{why}, so your backup model {backup['model']} took over."


def policy():
    """Server-wide rules for model connections. admins_only: only admins add them, and everyone uses the shared ones."""
    row = db.one("SELECT data FROM server_settings WHERE key='connections'")
    data = row["data"] if row and isinstance(row["data"], dict) else {}
    return {"admins_only": bool(data.get("admins_only"))}


def set_policy(admins_only):
    db.run("INSERT INTO server_settings(key,data) VALUES('connections',?) ON CONFLICT(key) DO UPDATE SET data=excluded.data",
           {"admins_only": bool(admins_only)})
    return policy()


def _is_admin(user_id):
    row = db.one("SELECT is_admin FROM users WHERE id=?", user_id)
    return bool(row and row["is_admin"])


# Shared connections are for everyone. Personal ones are for their owner, unless only admins may define
# connections: then only admins keep theirs, so everyone else runs on what the admins set up.
_VISIBLE = "(c.shared=1 OR (c.user_id=? AND (?=0 OR EXISTS(SELECT 1 FROM users u WHERE u.id=? AND u.is_admin=1))))"


def _visible_args(user_id):
    return (user_id, int(policy()["admins_only"]), user_id)


def visible(user_id):
    """The connections a user can pick, shared ones first."""
    return db.all(f"SELECT c.* FROM model_connections c WHERE {_VISIBLE} ORDER BY c.shared DESC, c.name COLLATE NOCASE, c.id",
                  *_visible_args(user_id))


def find(connection_id, user_id):
    """A connection the user may use, or None."""
    return db.one(f"SELECT c.* FROM model_connections c WHERE c.id=? AND {_VISIBLE}", connection_id, *_visible_args(user_id))


def can_edit(row, user_id):
    if row.get("shared"):
        return _is_admin(user_id)
    return row["user_id"] == user_id and (not policy()["admins_only"] or _is_admin(user_id))


TAILSCALE = ipaddress.ip_network("100.64.0.0/10")


def _own_network(url):
    """True for servers on this machine, the local network or Tailscale, which ignore request fields they don't know."""
    host = (urlsplit(url).hostname or "").lower()
    try:
        address = ipaddress.ip_address(host)
        return address.is_private or address.is_loopback or address.is_link_local or address in TAILSCALE
    except ValueError:
        # localhost, mDNS and home-network names, and Docker service names such as "ollama"
        return host == "localhost" or "." not in host or host.endswith((".local", ".lan", ".home", ".internal", ".home.arpa", ".ts.net"))


def share_proxy():
    """The sharing network's HTTP proxy (the Tailscale sidecar), or None to reach buddies directly."""
    proxy = os.environ.get("ENCORE_SHARE_PROXY", "").strip()
    socket = os.environ.get("ENCORE_TAILSCALE_SOCKET")
    if not proxy or (socket and not os.path.exists(socket)):
        return None    # the sidecar isn't running: buddies' addresses must be reachable directly
    return proxy


def via_share(connection) -> bool:
    return bool(connection and connection.get("buddy_peer"))


def client_for(connection, **kwargs) -> httpx.AsyncClient:
    """An HTTP client for this connection: a buddy's GPU is reached through the sharing network."""
    proxy = share_proxy() if via_share(connection) else None
    client = httpx.AsyncClient(proxy=proxy, **kwargs)
    client._encore_share = via_share(connection)
    return client


def _needs_share_client(client, connection) -> bool:
    return via_share(connection) and bool(share_proxy()) and not getattr(client, "_encore_share", False)


def thinking_mode(connection):
    """How a request says how much to think: "llama", "openai", "both", "anthropic_…" or "none".

    "auto" (the default) sends what local servers understand: LM Studio and Ollama follow OpenAI's
    reasoning_effort, llama.cpp its chat_template_kwargs, and each ignores the other. Cloud APIs can
    reject fields they don't support, so there "auto" sends nothing and the provider decides.
    """
    mode = connection.get("reasoning_mode") or "none"
    if mode != "auto":
        return mode
    if via_share(connection):
        return "llama"    # a buddy's encore takes llama.cpp's fields and translates them for its own servers
    if connection.get("kind") == "anthropic" or not _own_network(connection.get("base_url") or ""):
        return "none"
    return "both" if connection.get("kind") == "llama" else "openai"


def public(row, user_id=None):
    out = {key: value for key, value in row.items() if key not in ("key_cipher", "user_id", "model")} | {
        "has_key": bool(row["key_cipher"]), "keep_loaded": bool(row.get("keep_loaded")), "shared": bool(row.get("shared")),
        "thinking": thinking_mode(row) != "none"}   # whether the thinking picker applies
    if user_id is not None:
        out["editable"] = can_edit(row, user_id)
        if row.get("shared") and not out["editable"]:
            # Everyone can use a shared endpoint; only admins see where it is.
            out.pop("base_url", None)
            out.pop("has_key", None)
    return out


def get(connection_id, user_id, model=None, *, need_model=True):
    """Load a connection with `model` filled in."""
    if connection_id is None:
        return None
    row = find(connection_id, user_id)
    if not row:
        raise ValueError("Model connection not found. Select another model.")
    # Only legacy connections store a model.
    model = (model.strip() if isinstance(model, str) else "") or row["model"]
    if not model and need_model:
        raise ValueError(f"Choose a model for {row['name']}.")
    return row | {"api_key": provider_keys.decrypt(row["key_cipher"]), "model": model}


def get_or_default(connection_id, user_id, model=None):
    """get(), but the user's default model when the saved connection was removed, so a schedule keeps working."""
    if connection_id is None or find(connection_id, user_id):
        return get(connection_id, user_id, model)
    row = db.one("SELECT data FROM user_settings WHERE user_id=?", user_id)
    data = row["data"] if row else {}
    cid, default = data.get("default_connection_id"), data.get("default_model")
    if cid is not None and default and find(cid, user_id):
        logging.warning("model connection %s was removed; using the default model %s", connection_id, default)
        return get(cid, user_id, default)
    raise ValueError("The model connection this used was removed, and there's no default model to use instead. "
                     "Choose a default model in Settings, or edit this and pick another model.")


def describe_error(exc, connection):
    """A message for a failed request to the model server that says which server it was and what to check."""
    if connection:
        who = f"the model server for {connection['name']} ({urlsplit(connection['base_url']).netloc})"
        fix = "Check that it's running and reachable from the encore server, or pick another model."
    else:
        who, fix = "encore's built-in model server", "An admin may need to load the model in Settings."
    if isinstance(exc, httpx.ConnectError):
        return f"Couldn't connect to {who}. {fix}"
    if isinstance(exc, httpx.TimeoutException):
        return f"{who[0].upper() + who[1:]} took too long to respond. {fix}"
    if isinstance(exc, (httpx.RemoteProtocolError, httpx.ReadError)):
        return f"The connection to {who} was cut off mid-reply. {fix}"
    return f"The request to {who} failed: {exc or type(exc).__name__}"


def normalize_url(url):
    url = url.strip().rstrip("/")
    parts = urlsplit(url)
    if parts.scheme not in ("http", "https") or not parts.hostname or parts.username or parts.password or parts.query or parts.fragment:
        raise ValueError("Enter an HTTP(S) API base URL without credentials, query or fragment")
    for suffix in ("/chat/completions", "/messages", "/models"):
        if url.endswith(suffix):url = url[:-len(suffix)]
    if not urlsplit(url).path:url += "/v1"
    return url


def background_model(connection_id, user_id):
    """Most recently used model on a connection, for background jobs (avoids model swaps on LM Studio/Ollama)."""
    row = db.one("SELECT model_label FROM chats WHERE connection_id=? AND user_id=? AND model_label IS NOT NULL ORDER BY updated DESC LIMIT 1", connection_id, user_id)
    return row["model_label"] if row else None


def system_model_set(user_id):
    row = db.one("SELECT data FROM user_settings WHERE user_id=?", user_id)
    data = row["data"] if row else {}
    return data.get("system_connection_id") is not None and bool(data.get("system_model")) and bool(
        find(data["system_connection_id"], user_id))


def system_connection(user_id, fallback_connection_id):
    """Connection and model for background jobs: the user's System model setting, else the fallback connection."""
    row = db.one("SELECT data FROM user_settings WHERE user_id=?", user_id)
    data = row["data"] if row else {}
    cid, model = data.get("system_connection_id"), data.get("system_model")
    if cid is not None and model:
        try:
            return get(cid, user_id, model)
        except ValueError:
            pass  # chosen connection was removed
    if fallback_connection_id is None:
        return None
    return get(fallback_connection_id, user_id, background_model(fallback_connection_id, user_id))


def system_connections(user_id, fallback_connection_id):
    """The models to try for a background job, in order: the System model setting, then the user's default model,
    then the chat's own connection. A failure on one moves on to the next. [None] means the built-in model."""
    row = db.one("SELECT data FROM user_settings WHERE user_id=?", user_id)
    data = row["data"] if row else {}
    out, seen = [], set()

    def add(cid, model):
        if cid is None or (cid, model or None) in seen:
            return
        try:
            connection = get(cid, user_id, model or background_model(cid, user_id))
        except ValueError:
            return     # removed, or no model chosen
        seen.add((cid, model or None))
        out.append(connection)
    if data.get("system_model"):
        add(data.get("system_connection_id"), data.get("system_model"))
    if data.get("default_model"):
        add(data.get("default_connection_id"), data.get("default_model"))
    add(fallback_connection_id, None)
    return out or [None]


async def with_fallback(user_id, fallback_connection_id, job, what="background job"):
    """Runs `await job(connection)` on each of system_connections in turn until one works; raises the last error."""
    error = None
    for connection in system_connections(user_id, fallback_connection_id):
        try:
            return await job(connection)
        except Exception as exc:  # noqa: BLE001 - try the next model
            error = exc
            name = connection["model"] if connection else "the built-in model"
            logging.warning("%s failed on %s (%s); trying the next model", what, name, exc)
    raise error


def helper_connection(user_id):
    """Connection and model for coding agents' helpers when the user chose one, else None (use the session's)."""
    row = db.one("SELECT data FROM user_settings WHERE user_id=?", user_id)
    data = row["data"] if row else {}
    cid, model = data.get("helper_connection_id"), data.get("helper_model")
    if cid is None or not model:
        return None
    try:
        return get(cid, user_id, model)
    except ValueError:
        return None  # chosen connection was removed


def backup_connection(user_id, connection):
    row = db.one("SELECT data FROM user_settings WHERE user_id=?", user_id)
    data = row["data"] if row else {}
    cid, model = data.get("backup_connection_id"), data.get("backup_model")
    if cid is None or not model or (connection and (connection["id"], connection["model"]) == (cid, model)):
        return None
    try:
        return get(cid, user_id, model)
    except ValueError:
        return None


def learn_context(connection, error) -> int | None:
    """Remember the context size a model server named in an overflow error; returns it, or None if it named none."""
    found = CONTEXT_IN_ERROR.search(str(error))
    if not connection or not found:
        return None
    value = int(found.group(1).replace(",", ""))
    if value <= 0:
        return None
    _learned_context[(connection["base_url"], connection["model"])] = value
    return value


async def loaded_context(client, connection):
    """Loaded context length (LM Studio, llama.cpp, Ollama), or None when unknown or not loaded yet.

    For a pool it is the smallest among the servers that can take the request, so a conversation
    trimmed to it fits whichever server serves it. When the server can't say (e.g. the model isn't
    loaded yet), the size it named in an earlier overflow error stands in.
    """
    value = await _measured_context(client, connection)
    if value or not connection:
        return value
    return _learned_context.get((connection["base_url"], connection["model"]))


async def _measured_context(client, connection):
    group = pool.members(connection)
    if len(group) <= 1:
        return await _context_of(client, connection)
    now = time.time()
    usable = [m for m in group if pool._usable(m, connection.get("model"), now)] or group
    values = await asyncio.gather(*(_context_of(client, pool.resolve(m, connection)) for m in usable))
    known = [v for v in values if v]
    return min(known) if known else None


async def _ollama_context(client, connection, root):
    """Ollama: the context of the loaded model (/api/ps), else a num_ctx set in its Modelfile (/api/show)."""
    response = await client.get(root + "/api/ps", headers=headers(connection), timeout=5)
    if response.status_code != 200:
        return None    # not Ollama
    key = pool.model_key(connection["model"])
    for item in response.json().get("models") or []:
        if key in (pool.model_key(item.get("name") or ""), pool.model_key(item.get("model") or "")):
            if isinstance(item.get("context_length"), int):
                return item["context_length"]
    response = await client.post(root + "/api/show", json={"model": connection["model"]}, headers=headers(connection), timeout=5)
    if response.status_code == 200:
        found = re.search(r"^\s*num_ctx\s+(\d+)", response.json().get("parameters") or "", re.M)
        if found:
            return int(found.group(1))
    return None


async def _context_of(client, connection):
    if connection["kind"] == "anthropic":
        return None
    if _needs_share_client(client, connection):
        async with client_for(connection, timeout=10) as share_client:
            return await _context_of(share_client, connection)
    key = (connection["base_url"], connection["model"])
    cached = _context_cache.get(key)
    # Unknown often means "not loaded yet", which changes as soon as the first request loads it.
    if cached and time.monotonic() - cached[0] < (15 if cached[1] else 3):
        return cached[1]
    root = connection["base_url"].removesuffix("/v1")
    value = None
    try:
        response = await client.get(f"{root}/api/v0/models/{quote(connection['model'], safe='/')}", headers=headers(connection), timeout=5)
        if response.status_code == 200:
            value = response.json().get("loaded_context_length")
        if value is None and connection["kind"] == "llama":
            response = await client.get(root + "/props", headers=headers(connection), timeout=5)
            if response.status_code == 200:
                data = response.json()
                value = data.get("default_generation_settings", {}).get("n_ctx")
                if data.get("role") == "router":
                    value = await _router_context(client, connection, root)
        if value is None and connection["kind"] == "llama":
            value = await _ollama_context(client, connection, root)
    except (httpx.HTTPError, ValueError, AttributeError, TypeError):
        value = None
    value = value if isinstance(value, int) and value > 0 else None
    _context_cache[key] = (time.monotonic(), value)
    return value


async def _router_context(client, connection, root):
    """llama.cpp router mode: /props only knows the per-conversation context of a model that is loaded.

    Asking /props about any other model would load it (and unload the one in use), so unloaded models stay unknown.
    """
    response = await client.get(root + "/models", headers=headers(connection), timeout=5)
    if response.status_code != 200:
        return None
    for item in response.json().get("data") or []:
        if connection["model"] in [item.get("id"), *(item.get("aliases") or [])]:
            if (item.get("status") or {}).get("value") != "loaded":
                return None
            response = await client.get(root + "/props", params={"model": item["id"]}, headers=headers(connection), timeout=5)
            if response.status_code == 200:
                return response.json().get("default_generation_settings", {}).get("n_ctx")
    return None


async def model_loaded(client, connection):
    """Whether the model is in memory (LM Studio, Ollama), or None when the server can't say."""
    if connection["kind"] == "anthropic" or not connection.get("model") or via_share(connection):
        return None
    root = connection["base_url"].removesuffix("/v1")
    try:
        response = await client.get(f"{root}/api/v0/models/{quote(connection['model'], safe='/')}", headers=headers(connection), timeout=3)
        if response.status_code == 200 and isinstance(state := response.json().get("state"), str):
            return state == "loaded"
        if connection["kind"] == "llama":
            response = await client.get(root + "/api/ps", headers=headers(connection), timeout=3)
            if response.status_code == 200:
                running = response.json().get("models") or []
                return any(connection["model"] in (m.get("name"), m.get("model")) for m in running)
    except (httpx.HTTPError, ValueError, AttributeError):
        pass
    return None


def headers(connection):
    if connection["kind"] == "anthropic":
        return {"x-api-key": connection.get("api_key", ""), "anthropic-version": "2023-06-01"}
    return {"Authorization": "Bearer " + connection["api_key"]} if connection.get("api_key") else {}


@asynccontextmanager
async def model_lease(connection, *, scheduled=False):
    if connection is not None:
        yield
    else:
        from .model_manager import manager
        async with manager.lease(scheduled=scheduled):yield


def _content(value):
    if isinstance(value, str):return [{"type":"text", "text":value}] if value else []
    result=[]
    for part in value or []:
        if part.get("type") == "text":
            if part.get("text"):result.append({"type":"text", "text":part["text"]})
        elif part.get("type") == "image_url":
            url=part["image_url"]["url"]
            if url.startswith("data:"):
                media,data=url.split(",",1)
                result.append({"type":"image", "source":{"type":"base64", "media_type":media[5:].split(";")[0], "data":data}})
            else:result.append({"type":"image", "source":{"type":"url", "url":url}})
    return result


def anthropic_body(connection, history, tools, level):
    system=[];messages=[]
    for item in history:
        role=item["role"]
        if role=="system":system.append(item["content"]);continue
        if role=="tool":
            role="user";content=[{"type":"tool_result","tool_use_id":item["tool_call_id"],"content":item["content"]}]
        elif item.get("_anthropic_content"):
            content=copy.deepcopy(item["_anthropic_content"])
        else:
            content=_content(item.get("content"))
            for tool in item.get("tool_calls",[]):
                content.append({"type":"tool_use","id":tool["id"],"name":tool["function"]["name"],"input":json.loads(tool["function"].get("arguments") or "{}")})
        if not content:continue
        if messages and messages[-1]["role"]==role:messages[-1]["content"].extend(content)
        else:messages.append({"role":role,"content":content})
    body={"model":connection["model"],"system":"\n\n".join(system),"messages":messages,"max_tokens":connection["max_tokens"],"stream":True}
    if tools:body["tools"]=[{"name":tool["function"]["name"],"description":tool["function"].get("description", ""),"input_schema":tool["function"]["parameters"]} for tool in tools]
    mode=connection["reasoning_mode"]
    if level == "off" and mode.startswith("anthropic_"):body["thinking"]={"type":"disabled"}
    if level != "off" and mode=="anthropic_adaptive":
        body["thinking"]={"type":"adaptive"};body["output_config"]={"effort":{"low":"low","high":"high","xhigh":"max"}[level]}
    elif level != "off" and mode=="anthropic_budget":
        budget={"low":1024,"high":4096,"xhigh":8192}[level]
        if connection["max_tokens"]<=budget:raise ValueError("Increase max output tokens above the selected thinking budget")
        body["thinking"]={"type":"enabled","budget_tokens":budget}
    return body


# Errors that mean the request never reached a model, so another member of the pool can take it.
_RETRYABLE = (httpx.ConnectError, httpx.ConnectTimeout)


async def completions(client, connection, body, affinity=None, report_endpoint=False):
    """Stream a reply from the connection, or from the least busy member of its pool.

    affinity names the conversation, so its requests keep going to the same server (and hit its prompt
    cache) for as long as that server has room. With report_endpoint, the first event says which
    connection is serving: {"_endpoint": {"id", "name"}}.
    """
    tried = set()
    group = pool.members(connection)
    if len(group) > 1:
        # Know which members are up and which models each one has before choosing (cached, so usually instant).
        await pool.refresh(group)
    while True:
        member = pool.pick(connection, affinity, tried)
        tried.add(member.get("id"))
        target = pool.resolve(member, connection)
        started = False
        try:
            async with pool.use(member):
                if report_endpoint:
                    yield {"_endpoint": {"id": member.get("id"), "name": member.get("name")}}
                async for event in _completions(client, target, body):
                    if not started:
                        started = True
                        pool.mark_up(member)
                        pool._remember(affinity, member.get("id"))
                    yield event
            return
        except _RETRYABLE as exc:
            pool.mark_down(member, exc)
            if started or len(tried) >= len(pool.members(connection)):
                raise


# Model servers whose GPU is lent to image generation: root URL → event set when it's free again.
_gpu_lent: dict[str, asyncio.Event] = {}


@asynccontextmanager
async def lend_gpu(connection):
    """Hold this server's requests while its GPU makes an image, so nothing loads a model back in meanwhile."""
    root = connection["base_url"].removesuffix("/v1") if connection else None
    if not root or root in _gpu_lent:
        yield
        return
    _gpu_lent[root] = asyncio.Event()
    try:
        yield
    finally:
        _gpu_lent.pop(root).set()


async def _gpu_free(connection):
    event = _gpu_lent.get(connection["base_url"].removesuffix("/v1"))
    if event:
        await asyncio.wait_for(event.wait(), 660)


def _metered(connection) -> bool:
    """Whether a request's GPU energy is measured: models on this machine or the local network, not a buddy's."""
    return connection is None or (not via_share(connection) and _own_network(connection.get("base_url") or ""))


async def _completions(client, connection, body):
    if _needs_share_client(client, connection):
        async with client_for(connection, timeout=httpx.Timeout(900, connect=15)) as share_client:
            async for event in _completions(share_client, connection, body):
                yield event
        return
    await _gpu_free(connection)
    async with power.measure(_metered(connection)) as metered:
        async for event in _send(client, connection, body):
            if isinstance(event.get("usage"), dict):
                event["usage"]["_encore"] = metered()
            yield event


async def _send(client, connection, body):
    native=connection["kind"]=="anthropic"
    level=body.get("chat_template_kwargs",{}).get("reasoning_effort","off")
    if native:
        outgoing=anthropic_body(connection,body["messages"],body.get("tools",[]),level)
        endpoint="/messages"
    else:
        outgoing={"model":connection["model"],"messages":[{k:v for k,v in m.items() if not k.startswith("_")} for m in body["messages"]],"stream":True,"stream_options":{"include_usage":True}}
        outgoing["max_tokens" if connection["kind"]=="llama" else "max_completion_tokens"]=connection["max_tokens"]
        mode=thinking_mode(connection)
        if mode in ("llama","both"):outgoing["chat_template_kwargs"]=body["chat_template_kwargs"]
        if mode in ("openai","both"):outgoing["reasoning_effort"]={"off":"none","low":"low","high":"high","xhigh":"high"}[level]
        # Local servers always get it: without it some run at 0, where small models get stuck repeating themselves.
        # Cloud APIs don't, as their reasoning models can reject it.
        if connection["kind"]=="llama" or via_share(connection) or _own_network(connection["base_url"]):outgoing["temperature"]=body["temperature"]
        if body.get("tools"):outgoing["tools"]=body["tools"]
        if connection.get("keep_loaded"):
            # LM Studio ttl / Ollama keep_alive.
            outgoing["ttl" if connection["kind"]=="openai" else "keep_alive"]=KEEP_LOADED_SECONDS if connection["kind"]=="openai" else -1
        endpoint="/chat/completions"
    async with client.stream("POST",connection["base_url"]+endpoint,json=outgoing,headers=headers(connection)) as response:
        if response.status_code!=200:
            detail = "Check the connection, model and API key."
            try:
                error = json.loads(await response.aread()).get("error", {})
                if isinstance(error,dict) and isinstance(error.get("message"),str):detail = error["message"]
            except (ValueError,TypeError):pass
            if connection.get("api_key"):detail = detail.replace(connection["api_key"],"[redacted]")
            raise ModelError(f"API request failed (HTTP {response.status_code}): {detail[:300]}", response.status_code)
        blocks={};arguments={};counts={};finished=False
        async for line in response.aiter_lines():
            if not line.startswith("data:"):continue
            raw=line[5:].strip()
            if not raw or raw=="[DONE]":continue
            event=json.loads(raw)
            if not native:
                if event.get("error"):
                    error=event["error"];detail=error.get("message") if isinstance(error,dict) else error
                    detail=str(detail or "unknown error")
                    if connection.get("api_key"):detail=detail.replace(connection["api_key"],"[redacted]")
                    raise ModelError(f"The API returned an error while generating a reply: {detail[:300]}")
                yield event;continue
            kind=event.get("type");delta={};finish=None
            if kind=="error":raise ModelError("The Anthropic-compatible API returned a streaming error")
            if kind=="message_start":counts.update(event.get("message",{}).get("usage",{}))
            elif kind=="content_block_start":
                index=event["index"];block=copy.deepcopy(event["content_block"]);blocks[index]=block
                if block["type"]=="tool_use":
                    arguments[index]=""
                    delta={"tool_calls":[{"index":index,"id":block["id"],"function":{"name":block["name"],"arguments":json.dumps(block["input"]) if block.get("input") else ""}}]}
                elif block["type"]=="text":delta={"content":block.get("text", "")}
                elif block["type"]=="thinking":delta={"reasoning_content":block.get("thinking", "")}
            elif kind=="content_block_delta":
                index=event["index"];part=event["delta"];block=blocks[index]
                if part["type"]=="text_delta":block["text"]=block.get("text","")+part["text"];delta={"content":part["text"]}
                elif part["type"]=="thinking_delta":block["thinking"]=block.get("thinking","")+part["thinking"];delta={"reasoning_content":part["thinking"]}
                elif part["type"]=="signature_delta":block["signature"]=block.get("signature","")+part["signature"]
                elif part["type"]=="input_json_delta":
                    arguments[index]+=part["partial_json"];delta={"tool_calls":[{"index":index,"function":{"arguments":part["partial_json"]}}]}
            elif kind=="content_block_stop":
                index=event["index"]
                if arguments.get(index):blocks[index]["input"]=json.loads(arguments[index])
            elif kind=="message_delta":
                counts.update(event.get("usage",{}));reason=event.get("delta",{}).get("stop_reason")
                finish="tool_calls" if reason=="tool_use" else "length" if reason=="max_tokens" else "stop"
            elif kind=="message_stop":
                finished=True
                yield {"choices":[],"usage":{"prompt_tokens":sum(counts.get(k,0) for k in ("input_tokens","cache_creation_input_tokens","cache_read_input_tokens")),"completion_tokens":counts.get("output_tokens",0),"prompt_tokens_details":{"cached_tokens":counts.get("cache_read_input_tokens",0)}},"_native_content":[blocks[i] for i in sorted(blocks)]}
            if delta or finish:yield {"choices":[{"delta":delta,"finish_reason":finish}]}
        if native and not finished:raise RuntimeError("The API connection ended before the reply finished")


async def stream(client, connection, body, local_url, affinity=None, report_endpoint=False):
    if connection is not None:
        async for event in completions(client,connection,body,affinity,report_endpoint):yield event
        return
    async with power.measure(True) as metered, client.stream("POST",local_url+"/v1/chat/completions",json=body) as response:
        if response.status_code!=200:raise ModelError(f"Model server error {response.status_code}", response.status_code)
        async for line in response.aiter_lines():
            if not line.startswith("data:"):continue
            raw=line[5:].strip()
            if raw and raw!="[DONE]":
                event=json.loads(raw)
                if isinstance(event.get("usage"),dict):event["usage"]["_encore"]=metered()
                yield event
