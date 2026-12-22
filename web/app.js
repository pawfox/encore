// =====================================================================
//  encore front-end: auth, chats, background tasks, schedules, connectors
// =====================================================================
const $ = (id) => document.getElementById(id);
const toBottomBtn = document.getElementById("toBottom");   // moves between reply boxes, so keep hold of it
const esc = (s) => String(s ?? "").replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;").replace(/"/g, "&quot;");
const icon = (n, extra = "") => `<svg class="i ${extra}"><use href="#i-${n}"/></svg>`;

const S = {
  connections: [], connectionId: null, apiFailed: false, incognito: false, incognitoPersonalization: false, chatSession: 0, generationPhase: "Working on it…", suggestions: [], user: null, chats: [], view: "chat", chatId: null, chat: null, taskId: null,
  images: [], documents: [], readingImages: false, readingDocs: false, controller: null, editingIndex: -1, renamingId: null, settings: { custom: "", temp: 0.7 },
  health: {}, unseen: null, pollTimer: null, schedEditing: null, showTaskForm: false,
};
const prefs = Object.assign({ theme: "system", web: true, think: false, mcp: true, bg: false, showTokenSpeed: false },
  JSON.parse(localStorage.getItem("qprefs") || "{}"));
const REASONING_LEVELS = ["off", "low", "high", "xhigh"];
const REASONING_NAMES = ["Off", "Low", "High", "Extra High"];
const MAX_DOCS = 8;
const MAX_DOC_BYTES = 1024 * 1024;        // text files read in the browser
const MAX_PDF_BYTES = 10 * 1024 * 1024;   // PDFs, text extracted by the server
const TEXT_EXT = /\.(txt|md|markdown|csv|tsv|json|ya?ml|xml|html?|log|py|js|jsx|ts|tsx|java|c|cc|cpp|rs|go|rb|sh|sql|toml|ini|cfg)$/i;
prefs.reasoning_level = REASONING_LEVELS.includes(prefs.reasoning_level) ? prefs.reasoning_level : prefs.think ? "high" : "off";
prefs.think = prefs.reasoning_level !== "off";
const savePrefs = () => localStorage.setItem("qprefs", JSON.stringify(prefs));
document.documentElement.classList.toggle("show-token-speed", !!prefs.showTokenSpeed);

// ---------------------------------------------------------------- API
async function api(path, { method, body } = {}) {
  const r = await fetch(path, {
    method: method || (body !== undefined ? "POST" : "GET"),
    headers: body !== undefined ? { "Content-Type": "application/json" } : {},
    body: body !== undefined ? JSON.stringify(body) : undefined,
  });
  if (r.status === 401 && !path.startsWith("/api/auth")) { showAuth(false); throw new Error("Please log in again"); }
  const data = await r.json().catch(() => ({}));
  if (!r.ok) {
    const d = data.detail;
    throw new Error(typeof d === "string" ? d : Array.isArray(d) ? d.map(x => x.msg).join("; ") : `Error ${r.status}`);
  }
  return data;
}

function toast(text, onclick) {
  const t = document.createElement("div"); t.className = "toast"; t.textContent = text;
  t.onclick = () => { t.remove(); onclick && onclick(); };
  $("toasts").appendChild(t); setTimeout(() => t.remove(), 6000);
}

// In-app confirm dialog; requests are queued.
let confirmationQueue = Promise.resolve();
function confirmAction(message) {
  const show = () => new Promise(resolve => {
    const dialog = $("confirmDialog");
    const verb = message.startsWith("Cancel") ? "Cancel reminder" : message.startsWith("Forget") ? "Forget" : message.startsWith("Remove") ? "Remove" : message.startsWith("Restore") ? "Restore" : message.startsWith("Log out") ? "Log out" : message.startsWith("Turn off") ? "Turn off" : "Delete";
    $("confirmTitle").textContent = `${verb} confirmation`;
    $("confirmMessage").textContent = message;
    $("confirmAccept").textContent = verb;
    dialog.returnValue = "cancel";
    dialog.addEventListener("close", () => resolve(dialog.returnValue === "confirm"), { once: true });
    dialog.showModal();
  });
  const result = confirmationQueue.then(show);
  confirmationQueue = result.catch(() => false);
  return result;
}
$("confirmDialog").addEventListener("click", event => {
  if (event.target !== event.currentTarget) return;
  const bounds = event.currentTarget.getBoundingClientRect();
  if (event.clientX < bounds.left || event.clientX > bounds.right || event.clientY < bounds.top || event.clientY > bounds.bottom)
    event.currentTarget.close("cancel");
});
$("confirmDialog").addEventListener("keydown", event => event.stopPropagation());

// ---------------------------------------------------------------- theme
const mq = matchMedia("(prefers-color-scheme: light)");
function applyTheme() {
  document.documentElement.classList.toggle("light", prefs.theme === "light" || (prefs.theme === "system" && mq.matches));
  const light = document.documentElement.classList.contains("light");
  document.querySelector('meta[name="theme-color"]')?.setAttribute("content", light ? "#ffffff" : "#212121");
  $("favicon")?.setAttribute("href", light ? "/icons/logo-light.svg" : "/icons/logo-dark.svg");
}
mq.addEventListener("change", applyTheme); applyTheme();

// =====================================================================
//  Auth
// =====================================================================
let authMode = "login";
function showAuth(setup) {
  if (S.incognito) { S.controller?.abort(); S.controller = null; discardIncognito(); }
  authMode = setup ? "setup" : "login";
  $("app").hidden = true; $("auth").hidden = false;
  $("authTitle").textContent = setup ? "Create your account" : "Welcome back";
  $("authSub").textContent = setup ? "It's your first time here, welcome!" : "Log in to encore.";
  $("authPass2").hidden = !setup; $("authPass2").required = setup;
  $("authPass").autocomplete = setup ? "new-password" : "current-password";
  $("authBtn").textContent = setup ? "Create account" : "Log in";
  $("authErr").textContent = "";
  $("authUser").hidden = $("authPass").hidden = false;
  $("authCode").hidden = $("authBack").hidden = true; $("authCode").required = false; $("authCode").value = "";
  clearInterval(S.pollTimer); clearInterval(S.statsTimer);
  setTimeout(() => $("authUser").focus());
}
function showAuthCode() {
  authMode = "code";
  $("authTitle").textContent = "Enter your code";
  $("authSub").textContent = "Open your authenticator app, or use one of your recovery codes.";
  $("authUser").hidden = $("authPass").hidden = true;
  $("authCode").hidden = $("authBack").hidden = false; $("authCode").required = true;
  $("authErr").textContent = "";
  setTimeout(() => $("authCode").focus());
}
$("authBack").onclick = () => { $("authPass").value = ""; showAuth(false); };
$("authForm").onsubmit = async (e) => {
  e.preventDefault();
  const username = $("authUser").value.trim(), password = $("authPass").value;
  if (authMode === "setup" && password !== $("authPass2").value) { $("authErr").textContent = "Passwords don't match"; return; }
  $("authBtn").disabled = true;
  try {
    const code = authMode === "code" ? { code: $("authCode").value.trim() } : {};
    const res = await api(authMode === "setup" ? "/api/auth/setup" : "/api/auth/login", { body: { username, password, ...code } });
    if (res.needs_code) { showAuthCode(); return; }
    $("authPass").value = $("authPass2").value = $("authCode").value = "";
    await boot();
  } catch (err) { $("authErr").textContent = err.message; if (authMode === "code") $("authCode").select(); }
  finally { $("authBtn").disabled = false; }
};
// =====================================================================
//  Guided setup
// =====================================================================
const SETUP_PROVIDERS = [
  { id: "lmstudio", label: "LM Studio", kind: "openai", base: "http://127.0.0.1:1234/v1", key: false },
  { id: "ollama", label: "Ollama", kind: "llama", base: "http://127.0.0.1:11434/v1", key: false },
  { id: "openai", label: "OpenAI", kind: "openai", base: "https://api.openai.com/v1", key: true, reasoning: "openai" },
  { id: "anthropic", label: "Anthropic", kind: "anthropic", base: "https://api.anthropic.com/v1", key: true },
  { id: "openrouter", label: "OpenRouter", kind: "openai", base: "https://openrouter.ai/api/v1", key: true },
  { id: "other", label: "Other", kind: "openai", base: "", key: null },
];
const SETUP_OPTIONS = [
  ["default_web", "Search the web", "Look things up and read pages when a question needs it"],
  ["default_apps", "Use apps", "Call tools from connected apps (MCP servers)"],
  ["memory", "Remember things about you", "Save useful details across chats"],
  ["suggestions_enabled", "Personalized suggestions", "Show prompt ideas on the home screen"],
];
const setup = { step: 0, provider: null, connectionId: null, models: [], prefs: {} };
function showSetup() {
  $("auth").hidden = true; $("app").hidden = true; $("setup").hidden = false;
  clearInterval(S.pollTimer); clearInterval(S.statsTimer);
  Object.assign(setup, { step: 0, provider: null, connectionId: null, models: [],
    prefs: Object.fromEntries(SETUP_OPTIONS.map(([key]) => [key, S.settings[key] !== false])) });
  $("setupName").value = S.settings.display_name || "";
  $("setupCustom").value = S.settings.custom || "";
  $("setupOptions").innerHTML = SETUP_OPTIONS.map(([key, title, sub]) => `<div class="setup-option"><div><b id="setup-${key}">${title}</b><small>${sub}</small></div><button type="button" class="switch" data-key="${key}" role="switch" aria-labelledby="setup-${key}"></button></div>`).join("");
  $("setupOptions").querySelectorAll(".switch").forEach(button => button.onclick = () => { setup.prefs[button.dataset.key] = !setup.prefs[button.dataset.key]; paintSetupOptions(); });
  $("setupProviders").innerHTML = SETUP_PROVIDERS.map(p => `<button type="button" role="radio" aria-checked="false" data-provider="${p.id}">${esc(p.label)}</button>`).join("");
  $("setupProviders").querySelectorAll("button").forEach(button => button.onclick = () => pickSetupProvider(button.dataset.provider));
  pickSetupProvider("lmstudio");
  setup.managed = !S.connPolicy.can_add;
  const step2 = $("setupForm").querySelector('section[data-step="2"]');
  step2.querySelector("h1").textContent = setup.managed ? "Pick a model" : "Connect a model";
  step2.querySelector("p").textContent = setup.managed ? "Your admin set up the models on this server. Pick the one new chats should use." : "encore needs a model server or API to run on. Pick where yours is.";
  ["setupProviders", "setupBase", "setupKey", "setupConnect"].forEach(id => $(id).hidden = setup.managed);
  if (setup.managed) loadManagedSetupModels();
  paintSetupOptions(); showSetupStep(0);
}
// Users who can't add connections choose from the shared ones.
async function loadManagedSetupModels() {
  $("setupHint").textContent = "Loading models…"; $("setupHint").className = "setup-hint";
  const options = [];
  for (const c of pickerConnections()) {
    try { const { models } = await api(`/api/model-connections/${c.id}/models`); chatModels(models).sort((a, b) => a.localeCompare(b)).forEach(m => options.push([c, m])); } catch {}
  }
  setup.models = options.map(([, m]) => m);
  $("setupModel").innerHTML = options.map(([c, m]) => `<option value="${c.id}\t${esc(m)}">${esc(m)} · ${esc(poolLabel(c))}</option>`).join("");
  $("setupModel").hidden = !options.length;
  $("setupHint").textContent = options.length ? "" : S.connections.length ? "Couldn't reach the shared models. Ask your admin to check them." : "Your admin hasn't added any models yet. Ask them to add one, then reload.";
  if (setup.step === 2) $("setupNext").disabled = !options.length;
}
function paintSetupOptions() {
  $("setupOptions").querySelectorAll(".switch").forEach(button => {
    const on = setup.prefs[button.dataset.key];
    button.classList.toggle("on", on); button.setAttribute("aria-checked", String(on));
  });
}
function pickSetupProvider(id) {
  const provider = SETUP_PROVIDERS.find(p => p.id === id);
  setup.provider = provider;
  $("setupProviders").querySelectorAll("button").forEach(b => b.setAttribute("aria-checked", String(b.dataset.provider === id)));
  $("setupBase").value = provider.base;
  $("setupKey").value = "";
  $("setupKey").placeholder = provider.key ? "API key" : provider.key === false ? "API key (usually not needed)" : "API key (if the server needs one)";
  resetSetupModels();
}
function resetSetupModels() {
  setup.models = [];
  $("setupModel").hidden = true; $("setupModel").innerHTML = "";
  $("setupHint").textContent = ""; $("setupHint").className = "setup-hint";
  if (setup.step === 2) $("setupNext").disabled = true;
}
$("setupBase").oninput = $("setupKey").oninput = resetSetupModels;
function showSetupStep(step) {
  setup.step = step;
  $("setupForm").querySelectorAll("section").forEach(section => section.hidden = Number(section.dataset.step) !== step);
  $("setupSteps").querySelectorAll("i").forEach((dot, i) => dot.classList.toggle("on", i <= step));
  $("setupBack").hidden = step === 0;
  $("setupNext").textContent = step === 2 ? "Finish setup" : "Continue";
  $("setupNext").disabled = step === 2 && !setup.models.length;
  $("setupErr").textContent = "";
  setTimeout(() => (step === 0 ? $("setupName") : step === 1 ? $("setupCustom") : setup.managed ? $("setupModel") : $("setupBase")).focus());
}
$("setupBack").onclick = () => showSetupStep(Math.max(0, setup.step - 1));
$("setupConnect").onclick = async () => {
  const provider = setup.provider, base = $("setupBase").value.trim(), key = $("setupKey").value.trim();
  $("setupErr").textContent = "";
  if (!base) { $("setupErr").textContent = "Enter the server's base URL"; return; }
  if (provider.key && !key) { $("setupErr").textContent = `${provider.label} needs an API key`; return; }
  $("setupConnect").disabled = true; resetSetupModels();
  $("setupHint").textContent = "Connecting…";
  try {
    const body = { name: provider.id === "other" ? new URL(base).host || "Model server" : provider.label, kind: provider.kind, base_url: base,
                   api_key: key || null, reasoning_mode: provider.reasoning || (provider.kind === "anthropic" ? "none" : "auto"), max_tokens: 4096 };
    const saved = await api(setup.connectionId === null ? "/api/model-connections" : `/api/model-connections/${setup.connectionId}`,
                            { method: setup.connectionId === null ? "POST" : "PUT", body });
    setup.connectionId = saved.id;
    const { models } = await api(`/api/model-connections/${saved.id}/models`);
    setup.models = chatModels(models).sort((a, b) => a.localeCompare(b));
    if (!setup.models.length) throw new Error("Connected, but the server lists no chat models. Load or download one there, then try again.");
    $("setupModel").innerHTML = setup.models.map(m => `<option value="${esc(m)}">${esc(m)}</option>`).join("");
    $("setupModel").hidden = false;
    $("setupHint").textContent = `Connected · ${setup.models.length} model${setup.models.length === 1 ? "" : "s"} found. Pick the one new chats should use.`;
    $("setupHint").className = "setup-hint ok";
    $("setupNext").disabled = false;
  } catch (err) {
    $("setupHint").textContent = "";
    $("setupErr").textContent = err instanceof TypeError ? "Enter a valid URL"
      : err.message === "Could not connect to this API" ? `Couldn't reach ${base}. Check that ${provider.id === "other" ? "the server" : provider.label} is running and the address is right.` : err.message;
  } finally { $("setupConnect").disabled = false; }
};
$("setupForm").onsubmit = async (e) => {
  e.preventDefault();
  if (setup.step < 2) return showSetupStep(setup.step + 1);
  if (!setup.models.length) { $("setupErr").textContent = "Connect a model to finish setup"; return; }
  $("setupNext").disabled = true;
  try {
    const [managedId, managedModel] = $("setupModel").value.split("\t");
    S.settings = await api("/api/onboarding", { body: { display_name: $("setupName").value.trim(), custom: $("setupCustom").value.trim(),
      ...setup.prefs, timezone: deviceTz(), connection_id: setup.managed ? Number(managedId) : setup.connectionId, model: setup.managed ? managedModel : $("setupModel").value } });
    $("setup").hidden = true;
    await boot();
  } catch (err) { $("setupErr").textContent = err.message; $("setupNext").disabled = false; }
};
$("logout").onclick = async () => { await api("/api/auth/logout", { body: {} }).catch(() => {}); location.reload(); };

async function boot() {
  const st = await api("/api/auth/status");
  if (!st.user) return showAuth(st.needs_setup);
  S.user = st.user;
  $("auth").hidden = true;
  // Load everything first so "Choose a model" never flashes.
  const [settings, chats] = await Promise.all([api("/api/settings"), api("/api/chats"), loadModelConnections()]);
  S.settings = settings;
  if (!S.settings.onboarded) return showSetup();
  $("setup").hidden = true;
  // Never chosen (accounts from before the setting): start from this device's zone. "" means "server default" on purpose.
  if (S.settings.timezone == null) {
    try { S.settings = await api("/api/settings", { method: "PUT", body: { timezone: deviceTz() } }); } catch {}
  }
  $("userName").textContent = S.settings.display_name || S.user.username;
  Object.assign(prefs, defaultComposerOptions()); savePrefs();
  applyDefaultModel();
  paintAvatar($("avatar")); applyMetricsVisibility();
  S.chats = chats; renderSidebar();
  updateComposer();
  if (innerWidth < 800) setSidebar(false);
  $("app").hidden = false;
  route();
  loadSuggestions();
  health(); clearInterval(S.pollTimer); S.pollTimer = setInterval(health, 5000);
  stats(); clearInterval(S.statsTimer); S.statsTimer = setInterval(stats, 2500);
}

// ---------------------------------------------------------------- profile picture
const avatarUrl = () => S.settings.avatar || `https://few.bio/pfp-api?username=${encodeURIComponent(S.user.username)}`;
function paintAvatar(el) {
  el.textContent = "";
  const img = new Image();
  img.alt = ""; img.referrerPolicy = "no-referrer";
  img.onerror = () => { el.textContent = S.user.username[0]; };
  img.src = avatarUrl();
  el.appendChild(img);
}

// ---------------------------------------------------------------- CPU / RAM / GPU dials
function dial(label, pct, tip) {
  const r = 10.5, c = 2 * Math.PI * r, v = Math.max(0, Math.min(100, pct || 0));
  const color = v >= 90 ? "var(--red)" : v >= 70 ? "var(--amber)" : "var(--green)";
  return `<div class="dial" title="${esc(tip)}"><svg viewBox="0 0 26 26"><circle class="track" cx="13" cy="13" r="${r}"/>
    <circle class="val" cx="13" cy="13" r="${r}" stroke="${color}" stroke-dasharray="${(v / 100) * c} ${c}"/></svg>
    <span class="pct">${Math.round(v)}</span><span class="lbl2">${label}</span></div>`;
}
function applyMetricsVisibility() {
  const hidden = S.settings.show_metrics === false;
  $("dials").hidden = hidden;
  if (hidden) $("dials").replaceChildren();
}
async function stats() {
  if (document.hidden || S.settings.show_metrics === false) return;
  let s; try { s = await api("/api/system"); } catch { return; }
  const g = s.gpu;
  $("dials").innerHTML =
    dial("CPU", s.cpu, `CPU: ${s.cpu.toFixed(0)}%`) +
    dial("RAM", s.ram, `RAM: ${s.ram_used.toFixed(1)} / ${s.ram_total.toFixed(1)} GB (${s.ram.toFixed(0)}%)`) +
    (g ? dial("GPU", g.util, `${g.name}\nGPU load: ${g.util.toFixed(0)}%\nVRAM: ${g.mem_used.toFixed(1)} / ${g.mem_total.toFixed(1)} GB\nTemp: ${g.temp.toFixed(0)}°C`) : "");
}

// =====================================================================
//  Markdown + syntax highlighting (no external libraries)
// =====================================================================
const KW = new Set(("if else elif for while do return function def class import from as export default const let var new try catch " +
  "except finally raise throw with yield async await lambda in of is not and or None True False null undefined true false " +
  "this self super public private protected static void int float double char bool boolean string struct enum interface " +
  "extends implements package fn pub mut use mod impl match switch case break continue pass global nonlocal typeof instanceof " +
  "delete echo then fi done select where insert update create table into values func go defer chan map type range end local").split(" "));
function highlight(code, lang) {
  lang = (lang || "").toLowerCase();
  const hashC = !/^(js|javascript|ts|typescript|jsx|tsx|java|c|cpp|c\+\+|cs|csharp|go|rust|rs|swift|kotlin|css|html|xml|json)$/.test(lang);
  const slashC = !/^(py|python|sh|bash|shell|ps1|powershell|yaml|yml|toml|ruby|rb|r)$/.test(lang);
  const parts = [];
  if (slashC) parts.push(String.raw`\/\/[^\n]*|\/\*[\s\S]*?\*\/`);
  if (hashC) parts.push(String.raw`#[^\n]*`);
  if (lang === "sql" || lang === "lua") parts.push(String.raw`--[^\n]*`);
  const re = new RegExp(`(${parts.join("|") || "(?!)"})|("""[\\s\\S]*?"""|"(?:\\\\.|[^"\\\\\\n])*"|'(?:\\\\.|[^'\\\\\\n])*'|\`(?:\\\\.|[^\`\\\\])*\`)|\\b(\\d+(?:\\.\\d+)?)\\b|([A-Za-z_$][\\w$]*)(?=\\s*\\()|([A-Za-z_][\\w]*)`, "g");
  let out = "", last = 0, m;
  while ((m = re.exec(code))) {
    out += esc(code.slice(last, m.index)); last = re.lastIndex;
    if (m[1]) out += `<span class="tk-com">${esc(m[1])}</span>`;
    else if (m[2]) out += `<span class="tk-str">${esc(m[2])}</span>`;
    else if (m[3]) out += `<span class="tk-num">${esc(m[3])}</span>`;
    else if (m[4]) out += KW.has(m[4]) ? `<span class="tk-kw">${esc(m[4])}</span>` : `<span class="tk-fn">${esc(m[4])}</span>`;
    else out += KW.has(m[5]) ? `<span class="tk-kw">${esc(m[5])}</span>` : esc(m[5]);
  }
  return out + esc(code.slice(last));
}
function inline(s) {
  const codes = [];
  s = s.replace(/`([^`\n]+)`/g, (_, c) => { codes.push(c); return "\u0000" + (codes.length - 1) + "\u0000"; });
  s = esc(s)
    .replace(/\*\*([^*]+)\*\*/g, "<strong>$1</strong>")
    .replace(/__([^_]+)__/g, "<strong>$1</strong>")
    .replace(/(^|[^*\w])\*([^*\n]+)\*(?!\w)/g, "$1<em>$2</em>")
    .replace(/~~([^~]+)~~/g, "<del>$1</del>")
    .replace(/\[(\d{1,2})\]\((https?:\/\/[^\s)]+)\)/g, '<a class="cite" href="$2" target="_blank" rel="noopener">$1</a>')
    .replace(/\[([^\]]+)\]\((https?:\/\/[^\s)]+)\)/g, '<a href="$2" target="_blank" rel="noopener">$1</a>')
    .replace(/(^|[\s(])(https?:\/\/[^\s<)]+[^\s<).,;:!?'"])/g, '$1<a href="$2" target="_blank" rel="noopener">$2</a>');
  return s.replace(/\u0000(\d+)\u0000/g, (_, i) => "<code>" + esc(codes[i]) + "</code>");
}
const LIST_RE = /^(\s*)([-*+]|\d+[.)])\s+(.*)$/;
function renderList(lines, i) {
  const base = lines[i].match(LIST_RE)[1].length, ordered = /\d/.test(lines[i].match(LIST_RE)[2]);
  let html = ordered ? "<ol>" : "<ul>";
  while (i < lines.length) {
    const m = lines[i].match(LIST_RE);
    if (!m) {
      if (lines[i].trim() && /^\s{2,}/.test(lines[i]) && html.endsWith("</li>")) { html = html.slice(0, -5) + "<br>" + inline(lines[i].trim()) + "</li>"; i++; continue; }
      if (!lines[i].trim() && i + 1 < lines.length && LIST_RE.test(lines[i + 1]) && lines[i + 1].match(LIST_RE)[1].length >= base) { i++; continue; }
      break;
    }
    const ind = m[1].length;
    if (ind < base) break;
    if (ind > base) { const [sub, ni] = renderList(lines, i); html = html.replace(/<\/li>$/, "") + sub + "</li>"; i = ni; continue; }
    html += "<li>" + inline(m[3]) + "</li>"; i++;
  }
  return [html + (ordered ? "</ol>" : "</ul>"), i];
}
const markdown = (src) => markdownBlocks(src).join("");

// Hide unfinished table lines while streaming so they don't flash as plain text.
function streamSafe(src) {
  let lines = String(src || "").replace(/\r/g, "").split("\n");
  if (/^\s*\|/.test(lines[lines.length - 1])) lines.pop();                 // row still being typed
  let j = lines.length;
  while (j > 0 && /^\s*\|/.test(lines[j - 1])) j--;
  const tail = lines.slice(j);
  if (tail.length && !tail.some(l => /^\s*\|[\s:|-]+\|\s*$/.test(l))) lines = lines.slice(0, j);  // header waiting for |---|
  return lines.join("\n");
}

// Render markdown into `el`, touching only changed blocks.
function renderMarkdownInto(el, src, live) {
  const blocks = markdownBlocks(live ? streamSafe(src) : src);
  const prev = el._blocks || [];
  for (let i = 0; i < blocks.length; i++) {
    const kid = el.children[i];
    if (kid && prev[i] === blocks[i]) continue;
    const t = document.createElement("template");
    t.innerHTML = blocks[i];
    const node = t.content.firstElementChild || document.createElement("div");
    kid ? el.replaceChild(node, kid) : el.appendChild(node);
  }
  while (el.children.length > blocks.length) el.lastElementChild.remove();
  el._blocks = blocks;
}

function canPreview(code, lang) {
  lang = (lang || "").toLowerCase();
  if (["html", "htm", "svg"].includes(lang)) return !!code.trim();
  return ["", "xml"].includes(lang) && /^\s*(<\?xml[^>]*\?>\s*)?(<!doctype (html|svg)|<html[\s>]|<svg[\s>])/i.test(code);
}

const isWholePage = code => /<!doctype html|<html[\s>]|<body[\s>]/i.test(code) || /^\s*(<\?xml[^>]*\?>\s*)?(<!doctype svg[^>]*>\s*)?<svg[\s>]/i.test(code);
function wholePages(src) {
  const lines = String(src || "").replace(/\r/g, "").split("\n");
  const found = [];
  for (let i = 0; i < lines.length; i++) {
    const fence = lines[i].match(/^\s*(```+|~~~+)\s*([\w+#.-]*)/);
    if (!fence) continue;
    const start = ++i;
    while (i < lines.length && !lines[i].trim().startsWith(fence[1])) i++;
    if (i >= lines.length) break;
    const code = lines.slice(start, i).join("\n");
    if (canPreview(code, fence[2]) && isWholePage(code)) found.push(code);
  }
  return found;
}

function markdownBlocks(src) {
  const lines = String(src || "").replace(/\r/g, "").split("\n");
  const out = []; let i = 0;
  while (i < lines.length) {
    const line = lines[i];
    const fence = line.match(/^\s*(```+|~~~+)\s*([\w+#.-]*)/);
    if (fence) {
      const lang = fence[2]; const buf = []; i++;
      while (i < lines.length && !lines[i].trim().startsWith(fence[1])) buf.push(lines[i++]);
      const preview = i < lines.length && canPreview(buf.join("\n"), lang) ? `<button onclick="previewCode(this)">${icon("play")}Preview</button>` : "";
      i++;
      out.push(`<pre><div class="bar"><span>${esc(lang || "code")}</span><span class="acts">${preview}<button onclick="copyCode(this)">${icon("copy")}Copy</button></span></div><code>${highlight(buf.join("\n"), lang)}</code></pre>`);
      continue;
    }
    const h = line.match(/^(#{1,6})\s+(.*)/);
    if (h) { const n = Math.min(h[1].length, 4); out.push(`<h${n}>${inline(h[2])}</h${n}>`); i++; continue; }
    if (/^\s*([-*_])(\s*\1){2,}\s*$/.test(line)) { out.push("<hr>"); i++; continue; }
    if (/^\s*>/.test(line)) {
      const buf = []; while (i < lines.length && /^\s*>/.test(lines[i])) buf.push(lines[i++].replace(/^\s*>\s?/, ""));
      out.push(`<blockquote>${markdown(buf.join("\n"))}</blockquote>`); continue;
    }
    if (/^\s*\|.*\|\s*$/.test(line) && i + 1 < lines.length && /^\s*\|[\s:|-]+\|\s*$/.test(lines[i + 1])) {
      const row = (l) => l.trim().replace(/^\||\|$/g, "").split("|").map(c => inline(c.trim()));
      let t = '<div class="tbl"><table><thead><tr>' + row(line).map(c => `<th>${c}</th>`).join("") + "</tr></thead><tbody>"; i += 2;
      while (i < lines.length && /^\s*\|.*\|\s*$/.test(lines[i])) t += "<tr>" + row(lines[i++]).map(c => `<td>${c}</td>`).join("") + "</tr>";
      out.push(t + "</tbody></table></div>"); continue;
    }
    if (LIST_RE.test(line)) { const [html, ni] = renderList(lines, i); out.push(html); i = ni; continue; }
    if (!line.trim()) { i++; continue; }
    const buf = [];
    while (i < lines.length && lines[i].trim() && !/^\s*(```|~~~|#{1,6}\s|>|\|)/.test(lines[i]) && !LIST_RE.test(lines[i])) buf.push(lines[i++]);
    if (!buf.length) buf.push(lines[i++]);
    out.push("<p>" + buf.map(inline).join("<br>") + "</p>");
  }
  return out;
}
function flash(btn, label) { const old = btn.innerHTML; btn.innerHTML = icon("check") + (label || ""); setTimeout(() => btn.innerHTML = old, 1300); }
window.previewCode = (btn) => showPreview(btn.closest("pre").querySelector("code").textContent, null, chatPages());
window.copyCode = (btn) => copyCommand(btn, btn.closest("pre").querySelector("code").innerText, "Copied");

// ---------------------------------------------------------------- small helpers
const host = (u) => { try { return new URL(u).hostname.replace(/^www\./, ""); } catch { return u; } };
function favicon(u) {
  const h = host(u); let n = 0; for (const ch of h) n = (n * 31 + ch.charCodeAt(0)) >>> 0;
  return `<span class="fav" style="background:hsl(${n % 360} 45% 42%)">${esc(h[0] || "?")}</span>`;
}
const chip = (url, title) => `<a class="chip" href="${esc(url)}" target="_blank" rel="noopener" title="${esc(title || url)}">${favicon(url)}<span>${esc(title || host(url))}</span></a>`;
function ago(ts) {
  if (!ts) return "";
  const s = Date.now() / 1000 - ts, f = (n, u) => `${Math.floor(n)} ${u}${Math.floor(n) === 1 ? "" : "s"}`;
  if (s < -60) return "in " + ago(2 * Date.now() / 1000 - ts).replace(" ago", "");
  if (s < 60) return "just now";
  if (s < 3600) return f(s / 60, "min") + " ago";
  if (s < 86400) return f(s / 3600, "hour") + " ago";
  return f(s / 86400, "day") + " ago";
}
// The zone chosen in Settings (undefined = this device's own zone). Schedules and reminders run in it.
const userTz = () => S.settings.timezone || undefined;
const deviceTz = () => Intl.DateTimeFormat().resolvedOptions().timeZone;
function hourOptions() { return S.settings.time_format === "12h" ? { hourCycle: "h12" } : S.settings.time_format === "24h" ? { hourCycle: "h23" } : {}; }
function timeOptions() { return { ...hourOptions(), timeZone: userTz() }; }
// Calendar fields of a moment in the user's zone.
function zonedParts(date) {
  const parts = Object.fromEntries(new Intl.DateTimeFormat("en-US", { timeZone: userTz(), year: "numeric", month: "2-digit", day: "2-digit", hour: "2-digit", minute: "2-digit", hourCycle: "h23" })
    .formatToParts(date).map(p => [p.type, p.value]));
  return { year: +parts.year, month: +parts.month, day: +parts.day, hour: +parts.hour % 24, minute: +parts.minute };
}
const fmtTime = (ts) => new Date(ts * 1000).toLocaleString(undefined, { weekday: "short", month: "short", day: "numeric", hour: "numeric", minute: "2-digit", ...timeOptions() });
function fmtClock(value) {
  const [hour, minute] = value.split(":").map(Number);
  return new Date(2000, 0, 1, hour, minute).toLocaleTimeString(undefined, { hour: "numeric", minute: "2-digit", ...hourOptions() });
}
function defaultComposerOptions() {
  const level = REASONING_LEVELS.includes(S.settings.default_reasoning) ? S.settings.default_reasoning : "off";
  return { web: S.settings.default_web !== false, mcp: S.settings.default_apps !== false, reasoning_level: level, think: level !== "off" };
}
function dur(a, b) { const s = Math.round((b || Date.now() / 1000) - a); return s < 60 ? `${s}s` : s < 3600 ? `${Math.floor(s / 60)}m ${s % 60}s` : `${Math.floor(s / 3600)}h ${Math.floor(s % 3600 / 60)}m`; }

// =====================================================================
//  Routing (hash-based so back/forward and reload work)
// =====================================================================
function go(hash) { const target = hash || "#"; if ((location.hash || "#") !== target) location.hash = target; else route(); }
window.addEventListener("hashchange", route);
// =====================================================================
//  Context usage (header button + breakdown)
// =====================================================================
const CTX_LABELS = { system: "System prompt & memory", tools: "Tool definitions", user: "Your messages", assistant: "Replies & tool calls", tool: "Tool results", images: "Images" };
const CTX_CODE_LABELS = { ...CTX_LABELS, system: "System prompt & project" };
function currentContext() {
  if (S.view === "chat") {
    if (S.liveContext && S.liveContext.session === S.chatSession) return S.liveContext.v;
    const msgs = S.chat?.messages || [];
    for (let i = msgs.length - 1; i >= 0; i--) if (msgs[i].context) return msgs[i].context;
  } else if (S.view === "code") {
    const msgs = S.code?.session?.messages || [];
    for (let i = msgs.length - 1; i >= 0; i--) if (msgs[i].context) return msgs[i].context;
  }
  return null;
}
const ctxNum = n => n >= 10000 ? `${(n / 1000).toFixed(n >= 100000 ? 0 : 1)}k` : Number(n || 0).toLocaleString();
function renderContext() {
  const ctx = currentContext(), btn = $("ctxBtn");
  btn.hidden = !ctx;
  if (!ctx) { if ($("ctxMenu").matches(":popover-open")) $("ctxMenu").hidePopover(); return; }
  const pct = ctx.limit ? Math.min(100, ctx.used / ctx.limit * 100) : null;
  $("ctxRingFill").setAttribute("stroke-dasharray", `${pct ?? 0} 100`);
  $("ctxBtnLabel").textContent = pct != null ? `${pct < 1 && ctx.used ? "<1" : Math.round(pct)}%` : ctxNum(ctx.used);
  btn.classList.toggle("warn", pct != null && pct >= 75 && pct < 90);
  btn.classList.toggle("full", pct != null && pct >= 90);
  btn.title = pct != null ? `Context: ${ctx.used.toLocaleString()} of ${ctx.limit.toLocaleString()} tokens used` : `Context: about ${ctx.used.toLocaleString()} tokens`;
  btn.setAttribute("aria-label", btn.title);
  if ($("ctxMenu").matches(":popover-open")) fillContextMenu(ctx);
}
function fillContextMenu(ctx) {
  const labels = S.view === "code" ? CTX_CODE_LABELS : CTX_LABELS;
  const total = ctx.limit || ctx.used || 1, share = n => n / total * 100;
  const pctText = n => { const p = share(n); return p > 0 && p < 1 ? "<1%" : `${Math.round(p)}%`; };
  const parts = ctx.parts.filter(p => p.tokens > 0).sort((a, b) => b.tokens - a.tokens);
  const free = ctx.limit ? Math.max(0, ctx.limit - ctx.used) : null;
  const bar = parts.map(p => `<i class="ctx-${esc(p.key)}" style="width:${share(p.tokens).toFixed(2)}%" title="${esc(labels[p.key] || p.key)}"></i>`).join("");
  const rows = parts.map(p => `<span class="ctx-dot ctx-${esc(p.key)}"></span><span class="lbl">${esc(labels[p.key] || p.key)}</span><span class="num">${ctxNum(p.tokens)}</span><span class="pct">${pctText(p.tokens)}</span>`).join("")
    + (free != null ? `<span class="ctx-dot ctx-free"></span><span class="lbl free">Free space</span><span class="num">${ctxNum(free)}</span><span class="pct">${pctText(free)}</span>` : "");
  const split = ctx.split_exact ? "each part counted by its tokenizer too." : "the split is estimated from text length.";
  const sourceNote = ctx.source === "tokenizer" ? `Counted exactly by the model server's tokenizer before sending; ${split}`
    : ctx.source === "server" ? `Total as counted by the model server at the last request; ${split}`
    : "Estimated from text length; the model server didn't report a count.";
  const note = sourceNote
    + (ctx.limit ? "" : " The server didn't report its context size either.")
    + (S.view === "chat" && ctx.limit && ctx.used / ctx.limit >= 0.75 ? " Older tool output is trimmed as the chat grows; a new chat starts fresh." : "");
  setHTML($("ctxMenu"), `<div class="ctx-head"><strong>Context</strong><span>${ctx.limit ? `${pctText(ctx.used)} used` : ""}</span></div>
    <div class="ctx-total">${ctx.used.toLocaleString()}${ctx.limit ? ` / ${ctx.limit.toLocaleString()}` : ""} tokens</div>
    <div class="ctx-bar" role="img" aria-label="Context used by part">${bar}</div>
    <div class="ctx-rows">${rows}</div><div class="ctx-note">${esc(note)}</div>`);
}
$("ctxBtn").onclick = () => {
  const menu = $("ctxMenu"), b = $("ctxBtn").getBoundingClientRect();
  const ctx = currentContext(); if (!ctx) return;
  fillContextMenu(ctx);
  const width = Math.min(300, innerWidth - 20);
  menu.style.top = (b.bottom + 8) + "px";
  menu.style.left = Math.max(10, Math.min(b.right - width, innerWidth - width - 10)) + "px";
  menu.togglePopover();
};
$("ctxMenu").addEventListener("toggle", event => $("ctxBtn").setAttribute("aria-expanded", String(event.newState === "open")));
window.addEventListener("resize", () => { if ($("ctxMenu").matches(":popover-open")) $("ctxMenu").hidePopover(); });

async function route() {
  if (!S.user) return;
  if (S.controller) S.controller.abort();
  closeCodeStream();
  closePreview();
  const h = location.hash.slice(1);
  let m;
  S.editingIndex = -1;
  if (h === "usage") return showUsage();
  if (h === "tasks" || h === "scheduled") return showTasks();
  if ((m = h.match(/^task\/(\d+)$/))) return showTask(+m[1]);
  if (h === "agents") return showAgents();
  if (h === "share") { history.replaceState(null, "", location.pathname); openSettingsTab("share"); return openChat(null); }
  if ((m = h.match(/^code\/(.+)$/))) return showCodeSession(m[1]);
  if ((m = h.match(/^c\/(.+)$/))) return openChat(m[1]);
  return openChat(null);
}
function setPageTitle(title) { document.title = title ? `${title} · encore` : "encore"; }
function setView(v) {
  if (v !== "chat" && S.incognito) discardIncognito();
  S.view = v;
  setPageTitle(null);   // each view sets its own title once loaded; never carry the previous view's over
  $("composerWrap").prepend(toBottomBtn); toBottomBtn.classList.remove("show");   // out of the page about to be replaced
  $("view").classList.remove("cs-view");
  $("composerWrap").hidden = v !== "chat" || modelUnavailable();
  $("modelBanner").hidden = true;
  $("navTasks").classList.toggle("active", v === "tasks" || v === "task");
  $("navUsage").classList.toggle("active", v === "usage");
  $("navAgents").classList.toggle("active", v === "agents" || v === "code");
  if (v !== "chat") S.chatId = null;
  renderSidebar();
  renderContext();
  if (innerWidth < 800) setSidebar(false);
}

// =====================================================================
//  Sidebar
// =====================================================================
async function loadChats() {
  S.chats = await api("/api/chats");
  renderSidebar();
}
function groupLabel(ts) {
  const now = new Date(), day = 864e5;
  const start = new Date(now.getFullYear(), now.getMonth(), now.getDate()).getTime() / 1000;
  if (ts >= start) return "Today";
  if (ts >= start - day / 1000) return "Yesterday";
  if (ts >= start - 7 * day / 1000) return "Previous 7 days";
  if (ts >= start - 30 * day / 1000) return "Previous 30 days";
  return new Date(ts * 1000).toLocaleString(undefined, { month: "long", year: "numeric" });
}
function renderSidebar() {
  const el = $("chats"); el.innerHTML = "";
  let lastGroup = null;
  const sorted = [...S.chats].sort((a, b) => Number(!!b.pinned) - Number(!!a.pinned) || b.updated - a.updated);
  for (const c of sorted) {
    const g = c.pinned ? "Pinned" : groupLabel(c.updated);
    if (g !== lastGroup) { el.insertAdjacentHTML("beforeend", `<div class="group">${esc(g)}</div>`); lastGroup = g; }
    const div = document.createElement("div");
    div.className = "chat-item" + (c.id === S.chatId && S.view === "chat" ? " active" : "");
    if (S.renamingId === c.id) {
      div.innerHTML = `<input value="${esc(c.title)}">`;
      const inp = div.querySelector("input");
      let done = false;
      const finish = async (ok) => {
        if (done) return; done = true;
        if (ok && inp.value.trim() && inp.value.trim() !== c.title) {
          c.title = inp.value.trim();
          await api(`/api/chats/${c.id}`, { method: "PATCH", body: { title: c.title } }).catch(e => toast(e.message));
          if (S.chatId === c.id && S.chat) S.chat.title = c.title;
          if (S.view === "chat") setPageTitle(S.chat?.title);
        }
        S.renamingId = null; renderSidebar();
      };
      inp.onkeydown = (e) => { if (e.key === "Enter") finish(true); if (e.key === "Escape") finish(false); };
      inp.onblur = () => finish(true);
      setTimeout(() => { inp.focus(); inp.select(); });
    } else {
      div.innerHTML = `<span class="t"></span><span class="acts"><button class="pin ${c.pinned ? "on" : ""}" title="${c.pinned ? "Unpin chat" : "Pin chat"}" aria-label="${c.pinned ? "Unpin chat" : "Pin chat"}" aria-pressed="${!!c.pinned}">${icon("pin")}</button><button title="Rename">${icon("edit")}</button><button class="del" title="Delete">${icon("trash")}</button></span>`;
      div.querySelector(".t").textContent = c.title;
      div.onclick = () => go("#c/" + c.id);
      div.ondblclick = () => { S.renamingId = c.id; renderSidebar(); };
      const [pin, ren, del] = div.querySelectorAll(".acts button");
      pin.onclick = async (e) => {
        e.stopPropagation(); pin.disabled = true;
        try {
          await api(`/api/chats/${c.id}`, { method: "PATCH", body: { pinned: !c.pinned } });
          await loadChats();
        } catch (err) { toast(err.message); pin.disabled = false; }
      };
      ren.onclick = (e) => { e.stopPropagation(); S.renamingId = c.id; renderSidebar(); };
      del.onclick = async (e) => {
        e.stopPropagation();
        if (!await confirmAction(`Delete "${c.title}"?`)) return;
        await api(`/api/chats/${c.id}`, { method: "DELETE" });
        S.chats = S.chats.filter(x => x.id !== c.id);
        if (S.chatId === c.id) go("#"); else renderSidebar();
      };
    }
    el.appendChild(div);
  }

}
let searchTimer, searchVersion = 0, searchMatches = [], searchIndex = -1;
function selectSearchResult(index) {
  searchIndex = index;
  $("searchResults").querySelectorAll("[role=option]").forEach((row, i) => {
    row.classList.toggle("selected", i === index); row.setAttribute("aria-selected", String(i === index));
    if (i === index) { $("filter").setAttribute("aria-activedescendant", row.id); row.scrollIntoView({ block: "nearest" }); }
  });
}
function openSearchMatch(index) {
  const chat = searchMatches[index]; if (!chat) return;
  $("searchDialog").close(); go("#c/" + chat.id);
}
async function searchChats() {
  const version = ++searchVersion, query = $("filter").value.trim();
  $("searchCaption").textContent = "Searching…";
  try {
    const matches = await api("/api/chats" + (query ? "?q=" + encodeURIComponent(query) : ""));
    if (version !== searchVersion || !$("searchDialog").open) return;
    searchMatches = matches; searchIndex = -1;
    $("filter").removeAttribute("aria-activedescendant");
    $("searchResults").replaceChildren();
    $("searchCaption").textContent = query ? `${matches.length} conversation${matches.length === 1 ? "" : "s"} found` : "Recent conversations";
    for (const [i, chat] of matches.entries()) {
      const row = document.createElement("div"); row.id = `search-result-${i}`;
      row.className = "search-result"; row.setAttribute("role", "option"); row.setAttribute("aria-selected", "false");
      row.innerHTML = `${icon(chat.pinned ? "pin" : "chat")}<span><strong>${esc(chat.title)}</strong><small>${chat.pinned ? "Pinned · " : ""}${esc(fmtTime(chat.updated))}</small></span>${icon("chev", "search-open")}`;
      row.onclick = () => openSearchMatch(i); row.onmouseenter = () => selectSearchResult(i);
      $("searchResults").appendChild(row);
    }
    if (!matches.length) $("searchResults").innerHTML = '<div class="search-empty">No conversations found. Try another search.</div>';
    else selectSearchResult(0);
  } catch (err) {
    if (version === searchVersion) { searchMatches = []; searchIndex = -1; $("searchResults").replaceChildren(); $("searchCaption").textContent = err.message; }
  }
}
function openSearch() {
  if (!S.user || $("searchDialog").open) return;
  if (innerWidth < 800) setSidebar(false);
  $("filter").value = ""; $("searchResults").replaceChildren();
  $("searchDialog").showModal(); $("filter").focus(); searchChats();
}
$("openSearch").onclick = openSearch;
$("closeSearch").onclick = () => $("searchDialog").close();
$("searchDialog").addEventListener("close", () => { clearTimeout(searchTimer); searchVersion++; });
$("searchDialog").addEventListener("click", event => {
  if (event.target !== event.currentTarget) return;
  const b = event.currentTarget.getBoundingClientRect();
  if (event.clientX < b.left || event.clientX > b.right || event.clientY < b.top || event.clientY > b.bottom) event.currentTarget.close();
});
$("filter").oninput = () => {
  clearTimeout(searchTimer); searchVersion++; searchMatches = []; searchIndex = -1;
  $("searchResults").replaceChildren(); $("filter").removeAttribute("aria-activedescendant");
  $("searchCaption").textContent = "Searching…";
  searchTimer = setTimeout(searchChats, 180);
};
$("searchDialog").addEventListener("keydown", event => {
  event.stopPropagation();
  if (["ArrowDown", "ArrowUp"].includes(event.key)) {
    event.preventDefault();
    if (searchMatches.length) selectSearchResult((searchIndex + (event.key === "ArrowDown" ? 1 : -1) + searchMatches.length) % searchMatches.length);
  } else if (event.key === "Enter") { event.preventDefault(); openSearchMatch(searchIndex); }
});
function clearComposerDraft() {
  S.images = []; $("input").value = ""; renderAttachments(); autosize();
}
function syncIncognitoUI() {
  const button = $("incognitoToggle");
  button.classList.toggle("on", S.incognito); button.setAttribute("aria-pressed", String(S.incognito));
  button.title = S.incognito ? "Leave incognito" : "Start incognito chat";
  button.setAttribute("aria-label", button.title); button.disabled = !!S.controller;
  $("incognitoOptions").hidden = !S.incognito || S.view !== "chat";
  $("incognitoPersonalization").disabled = !!S.controller;
  $("incognitoPersonalization").setAttribute("aria-checked", String(S.incognitoPersonalization));
  $("incognitoPersonalization").classList.toggle("on", S.incognitoPersonalization);
  $("incognitoPersonalizationValue").textContent = S.incognitoPersonalization ? "On" : "Off";
  $("app").classList.toggle("is-incognito", S.incognito);
}
function discardIncognito() {
  S.incognito = false; S.incognitoPersonalization = false; S.chat = null; S.chatId = null; S.chatSession++;
  clearComposerDraft(); Object.assign(prefs, defaultComposerOptions(), { bg: false }); syncIncognitoUI();
}
$("incognitoToggle").onclick = () => {
  if (S.controller) return;
  if (S.incognito) discardIncognito();
  else {
    S.incognito = true; S.incognitoPersonalization = false; S.chat = null; S.chatId = null; S.chatSession++;
    clearComposerDraft(); Object.assign(prefs, defaultComposerOptions(), { bg: false, web: false, mcp: false }); syncIncognitoUI();
  }
  go("#");
};
$("incognitoPersonalization").onclick = () => {
  if (S.controller || !S.incognito) return;
  S.incognitoPersonalization = !S.incognitoPersonalization; syncIncognitoUI();
};
window.addEventListener("pagehide", () => {
  if (!S.incognito) return;
  S.controller?.abort(); S.controller = null; discardIncognito(); $("view").replaceChildren();
});
window.addEventListener("pageshow", event => { if (event.persisted && S.view === "chat") { renderChat(); updateComposer(); } });
$("newChat").onclick = $("newChat2").onclick = () => { go("#"); setTimeout(() => $("input").focus()); };
$("navTasks").onclick = () => go("#tasks");
$("navUsage").onclick = () => go("#usage");
$("navAgents").onclick = () => go("#agents");
function setSidebar(open, restoreFocus = false) {
  const mobile = innerWidth < 800;
  $("sidebar").classList.toggle("collapsed", !open);
  $("sidebar").inert = !open;
  $("sidebarBackdrop").hidden = !mobile || !open;
  document.querySelector("#app > main").inert = mobile && open;
  $("toggleSide").setAttribute("aria-expanded", String(open));
  if (restoreFocus) $("toggleSide").focus();
}
$("toggleSide").onclick = () => {
  const open = $("sidebar").classList.contains("collapsed");
  setSidebar(open);
  if (open && innerWidth < 800) $("closeSide").focus();
};
$("closeSide").onclick = $("sidebarBackdrop").onclick = () => setSidebar(false, true);
matchMedia("(max-width: 799px)").addEventListener("change", event => setSidebar(!event.matches));
$("userBtn").onclick = (e) => { e.stopPropagation(); $("userMenu").hidden = !$("userMenu").hidden; };
document.addEventListener("click", () => $("userMenu").hidden = true);
document.addEventListener("keydown", (e) => {
  if (innerWidth < 800 && !$("sidebar").classList.contains("collapsed")) {
    if (e.key === "Escape") { e.preventDefault(); setSidebar(false, true); return; }
    if (e.key === "Tab") {
      const buttons = Array.from($("sidebar").querySelectorAll("button,input,a[href]")).filter(el => !el.disabled && el.getClientRects().length);
      const first = buttons[0], last = buttons.at(-1);
      if (e.shiftKey && document.activeElement === first) { e.preventDefault(); last?.focus(); }
      else if (!e.shiftKey && document.activeElement === last) { e.preventDefault(); first?.focus(); }
    }
  }
  if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === "k") { e.preventDefault(); openSearch(); return; }
  if (e.ctrlKey && e.shiftKey && e.key.toLowerCase() === "o") { e.preventDefault(); go("#"); }
  if (e.key === "Escape" && S.controller) stopReply();
});

// =====================================================================
//  Message rendering (shared by chats and tasks)
// =====================================================================
function stepHtml(s) {
  if (s.type === "reminder") {
    const label = s.pending ? "Updating reminders…" : s.error ? `Reminder failed: ${s.error}` : s.action === "create_reminder" ? `Reminder set for ${fmtTime(s.due)}` : s.action === "cancel_reminder" ? "Reminder cancelled" : "Checked reminders";
    return `<div class="step">${icon("clock")}<div class="what">${esc(label)}${s.message ? `<div class="preview">${esc(s.message)}</div>` : ""}</div></div>`;
  }
  if (s.type === "search") {
    const res = s.results ? `<div class="res">${s.results.slice(0, 6).map(r => chip(r.url, r.title)).join("")}</div>` : "";
    const label = s.pending ? `<span class="shimmer">Searching the web for “${esc(s.query)}”</span>` :
      s.error ? `Search failed for “${esc(s.query)}”: ${esc(s.error)}` : `Searched for “${esc(s.query)}”`;
    return `<div class="step">${icon("search")}<div class="what">${label}${res}</div></div>`;
  }
  if (s.type === "open") {
    const label = s.pending ? `<span class="shimmer">Reading ${esc(host(s.url))}</span>` :
      s.error ? `Couldn't read <a href="${esc(s.url)}" target="_blank" rel="noopener">${esc(host(s.url))}</a> — ${esc(s.error)}` :
      `Read <a href="${esc(s.url)}" target="_blank" rel="noopener">${esc(s.title || host(s.url))}</a>`;
    return `<div class="step">${icon("page")}<div class="what">${label}</div></div>`;
  }
  if (s.type === "image") {
    const label = s.pending ? `<span class="shimmer">Creating an image…</span>` : s.error ? `Couldn't create the image: ${esc(s.error)}` : `Created an image${s.secs ? ` in ${s.secs}s` : ""}`;
    return `<div class="step">${icon("image")}<div class="what">${label}${s.prompt ? `<div class="preview">${esc(s.prompt)}</div>` : ""}</div></div>`;
  }
  if (s.type === "mcp") {
    const name = `${esc(s.server)} › ${esc(s.tool)}`;
    const label = s.status === "approval" ? `<span class="shimmer">Waiting for your approval: ${name}</span>` :
      s.status === "denied" ? `You declined ${name}${s.note ? `: ${esc(s.note)}` : ""}` : s.status === "expired" ? `Skipped ${name}: not approved in time` :
      s.status === "stopped" ? `Stopped before ${name} ran` : s.pending ? `<span class="shimmer">Using ${name}</span>` : s.error ? `${name} failed: ${esc(s.error)}` : `Used ${name}`;
    const pv = !s.pending && s.preview && !s.error ? `<div class="preview">${esc(s.preview)}</div>` : "";
    return `<div class="step">${icon("plug")}<div class="what">${label}${pv}</div></div>`;
  }
  if (s.type === "tools") return `<div class="step">${icon("search")}<div class="what">Looked for app tools: “${esc(s.query)}”</div></div>`;
  if (s.type === "browser") {
    if (s.pending) autoOpenBrowser();
    const where = !s.pending && s.url && s.url !== "about:blank" ? ` <span class="faint">· ${esc(s.title || host(s.url))}</span>` : "";
    const label = s.pending ? `<span class="shimmer">${esc(s.label || "Using the browser")}</span>` :
      s.error ? `${esc(s.label || "Browser")} failed: ${esc(s.error)}` : `${esc(s.label || "Used the browser")}${where}`;
    return `<div class="step">${icon("browser")}<div class="what">${label}<button class="view-browser" data-view-browser>View</button></div></div>`;
  }
  if (s.type === "agent") {
    const name = esc(s.title || s.task.slice(0, 80) || "a task");
    const label = s.pending ? `<span class="shimmer">Agent working on ${name}</span>` : s.error ? `Agent failed on ${name}: ${esc(s.error)}` : `Agent finished ${name}`;
    const meta = [s.endpoint && `on ${esc(s.endpoint)}`, !s.pending && s.stats && esc(s.stats)].filter(Boolean).join(" · ");
    const inner = (s.steps || []).filter(x => x.type !== "memory").map(stepHtml).join("");
    const report = s.report ? `<details class="agent-report"><summary>Result</summary><div class="preview">${esc(s.report)}</div></details>` : "";
    return `<div class="step agent-step">${icon("brain")}<div class="what">${label}${meta ? ` <span class="faint">· ${meta}</span>` : ""}${inner ? `<div class="agent-sub">${inner}</div>` : ""}${report}</div></div>`;
  }
  return `<div class="step">${icon("chev")}<div class="what"><span class="shimmer">Working…</span></div></div>`;
}

function assistantEl() {
  const wrap = document.createElement("div"); wrap.className = "msg assistant";
  wrap.innerHTML = `<div class="mem-slot"></div><div class="act-slot"></div><div class="ap-slot"></div><div class="q-slot"></div><div class="content"></div><div class="img-slot"></div><div class="src-slot"></div><div class="msg-actions"></div>`;
  return wrap;
}

// Only touch the DOM when the HTML changed.
function setHTML(el, html) {
  if (el._html === html) return false;
  el._html = html; el.innerHTML = html;
  return true;
}

const waitingApprovals = steps => (steps || []).flatMap(s => s.type === "agent" ? waitingApprovals(s.steps) : s.type === "mcp" && s.status === "approval" ? [s] : []);

function renderApprovals(slot, list) {
  const ids = new Set(list.map(s => s.id));
  [...slot.children].forEach(el => { if (!ids.has(el.dataset.id)) el.remove(); });
  for (const s of list) {
    if ([...slot.children].some(el => el.dataset.id === s.id)) continue;
    const el = document.createElement("div"); el.className = "cstep approval"; el.dataset.id = s.id;
    el.innerHTML = `<div class="ap-head">${icon("alert")}<div><strong>Let ${esc(s.server)} run <code>${esc(s.tool)}</code>?</strong><div class="meta">${esc(s.reason || "")}</div></div></div>
      ${Object.keys(s.args || {}).length ? `<pre class="term">${esc(JSON.stringify(s.args, null, 2))}</pre>` : ""}
      <div class="approve-bar"><input class="field" data-note placeholder="Optional note" maxlength="2000">
      <button class="btn sm" data-d="yes">Approve</button>
      ${S.user?.is_admin ? `<button class="btn ghost sm" data-d="always" title="Approve, and never ask again for this tool">Always allow</button>` : ""}
      <button class="btn danger sm" data-d="no">Deny</button></div>`;
    el.querySelectorAll("[data-d]").forEach(b => b.onclick = async () => {
      el.querySelectorAll("button").forEach(x => x.disabled = true);
      try {
        await api(`/api/approvals/${s.id}/decide`, { body: { approve: b.dataset.d !== "no", always: b.dataset.d === "always", note: el.querySelector("[data-note]").value } });
      } catch (e) { toast(e.message); el.querySelectorAll("button").forEach(x => x.disabled = false); }
    });
    slot.appendChild(el);
  }
}

function fillAssistant(wrap, m, live, opts = {}) {
  // "Memory updated" notes
  const mems = (m.steps || []).filter(s => s.type === "memory" && !s.pending && !s.error);
  const notices = (m.steps || []).filter(s => s.type === "notice");
  if (setHTML(wrap.querySelector(".mem-slot"), notices.map(s =>
    `<div class="mem-note context-note" role="note">${icon("info")}<span>${esc(s.text)}</span></div>`).join("") + mems.map(s =>
    `<button class="mem-note" title="Manage memory">${icon("brain")}<span>${s.action === "deleted" ? "Forgot" : "Memory updated"}: ${esc(s.content)}</span></button>`).join("")))
    wrap.querySelectorAll(".mem-note").forEach(b => b.onclick = () => { modal.classList.add("show"); showTab("memory"); });

  const slot = wrap.querySelector(".act-slot");
  const steps = (m.steps || []).filter(s => s.type !== "memory" && s.type !== "notice" && s.type !== "question");
  const approvals = live ? waitingApprovals(steps) : [];
  renderApprovals(wrap.querySelector(".ap-slot"), approvals);
  const qSlot = wrap.querySelector(".q-slot"), questions = (m.steps || []).filter(s => s.type === "question");
  while (qSlot.children.length > questions.length) qSlot.lastElementChild.remove();
  questions.forEach((q, n) => {
    const el = qSlot.children[n] || qSlot.appendChild(document.createElement("div"));
    renderQuestion(el, q, "/api/chat/answer", live && q.status === "waiting");
  });
  if (m.reasoning || steps.length) {
    const busy = live && !m.content;
    const nS = steps.filter(s => s.type === "search").length;
    const nP = steps.filter(s => s.type === "open" && !s.error).length;
    const nT = steps.filter(s => s.type === "mcp").length;
    const nA = steps.filter(s => s.type === "agent").length;
    const nI = steps.filter(s => s.type === "image" && !s.error).length;
    let summary;
    if (busy) {
      const p = steps.find(s => s.pending);
      const agents = steps.filter(s => s.type === "agent" && s.pending).length;
      summary = `<span class="shimmer">${approvals.length ? "Waiting for your approval" : agents ? `${agents} agent${agents > 1 ? "s" : ""} working` : p ? (p.type === "search" ? "Searching the web" : p.type === "open" ? "Reading pages" : p.type === "image" ? "Creating an image" : "Using tools")
        : steps.length ? (opts.taskMode ? "Working" : "Thinking") : "Thinking"}</span>`;
    } else {
      const bits = [];
      if (m.reasoning) bits.push(m.thinkSecs ? `Thought for ${m.thinkSecs}s` : "Thought");
      if (nS) bits.push(`${nS} search${nS > 1 ? "es" : ""}`);
      if (nP) bits.push(`read ${nP} page${nP > 1 ? "s" : ""}`);
      if (nT) bits.push(`${nT} tool call${nT > 1 ? "s" : ""}`);
      if (nA) bits.push(`${nA} agent${nA > 1 ? "s" : ""}`);
      if (nI) bits.push(`${nI} image${nI > 1 ? "s" : ""}`);
      summary = bits.join(" · ") || "Activity";
    }
    let det = slot.querySelector("details");
    if (!det) {
      slot.innerHTML = `<details class="activity"><summary></summary><div class="body"></div></details>`;
      det = slot.querySelector("details"); det.open = !!live && !m.content;
    }
    // Fold the thinking away once the answer starts, unless the user scrolled up to read it.
    if (live && m.content && !wrap._autoClosed) { if (stick) det.open = false; wrap._autoClosed = true; }
    setHTML(det.querySelector("summary"), summary + icon("chev", "chev"));
    // Only rebuild the activity body while open.
    if (det.open || !live) setHTML(det.querySelector(".body"), (m.reasoning ? `<div class="think-text">${esc(m.reasoning)}</div>` : "") + steps.map(stepHtml).join(""));
    wrap._last = [m, live, opts];
    if (!det._toggleHooked) { det._toggleHooked = true; det.addEventListener("toggle", () => { if (det.open) fillAssistant(wrap, ...wrap._last); }); }
  } else setHTML(slot, "");

  // Rendered block-by-block so finished blocks stay put while streaming.
  const content = wrap.querySelector(".content");
  let md = content.querySelector(":scope > .md");
  if (!md) { content.innerHTML = '<div class="md"></div>'; md = content.firstElementChild; }
  const { text: answer, error } = splitReplyError(m);
  renderMarkdownInto(md, answer, live);
  let errorBox = content.querySelector(":scope > .reply-error");
  if (error) {
    if (!errorBox) { errorBox = document.createElement("div"); errorBox.className = "reply-error"; errorBox.setAttribute("role", "alert"); content.appendChild(errorBox); }
    setHTML(errorBox, `${icon("alert")}<span>${esc(error)}</span>`);
  } else errorBox?.remove();
  content.querySelectorAll(".dot").forEach(d => d.remove());
  const showDot = live && !error && (m.content || !(m.reasoning || steps.length));
  if (showDot) {
    const dot = document.createElement("span"); dot.className = "dot";
    let last = md.lastElementChild;
    while (last && ["UL", "OL"].includes(last.tagName) && last.lastElementChild) last = last.lastElementChild;
    if (last && !["PRE", "TABLE", "HR", "DIV", "BLOCKQUOTE"].includes(last.tagName)) last.appendChild(dot);
    else content.appendChild(dot);
  }

  const imgs = steps.filter(s => s.type === "image" && s.url);
  setHTML(wrap.querySelector(".img-slot"), imgs.map(s => { const img = `<img src="${esc(s.url)}" alt="${esc(s.prompt || "Generated image")}" width="${s.width || 1024}" height="${s.height || 1024}" loading="lazy">`;
    // Incognito images are inline data, which browsers won't open in a new tab.
    return s.url.startsWith("data:") ? `<span class="gen-image">${img}</span>` : `<a class="gen-image" href="${esc(s.url)}" target="_blank" rel="noopener">${img}</a>`; }).join(""));
  const pages = steps.filter(s => s.type === "open" && !s.error && !s.pending);
  setHTML(wrap.querySelector(".src-slot"), !live && pages.length ? `<div class="sources">${pages.map(p => chip(p.url, p.title)).join("")}</div>` : "");

  const actions = wrap.querySelector(".msg-actions");
  if (live) { setHTML(actions, ""); return; }
  actions._html = null; actions.innerHTML = "";
  actions.innerHTML = (answer ? `<button title="Copy" data-copy>${icon("copy")}</button>` : "") +
    (m.model ? `<span class="reply-model" title="${esc(m.model)}">${esc(m.model.split("/").pop())}</span>` : "") +
    (m.stats ? `<span class="stats">${esc(m.stats)}</span>` : "");
  const cp = actions.querySelector("[data-copy]");
  if (cp) cp.onclick = () => copyCommand(cp, answer);
}
// Errors live in m.error, never in the text: a paragraph starting with ⚠️ is the model's own words.
function splitReplyError(m) {
  return { text: m.content || "", error: m.error || "" };
}

function userEl(content, opts = {}) {
  const wrap = document.createElement("div"); wrap.className = "msg user";
  if (opts.editing) {
    wrap.innerHTML = `<div class="edit-box"><textarea></textarea><div class="row"><button class="pill">Cancel</button><button class="pill primary">Send</button></div></div>`;
    const ta = wrap.querySelector("textarea"); ta.value = content;
    const [cancel, ok] = wrap.querySelectorAll("button");
    cancel.onclick = opts.onCancel;
    ok.onclick = () => { const t = ta.value.trim(); if (t) opts.onSave(t); };
    ta.onkeydown = (e) => { if (e.key === "Enter" && !e.shiftKey) { e.preventDefault(); ok.click(); } if (e.key === "Escape") cancel.click(); };
    setTimeout(() => { ta.focus(); ta.style.height = ta.scrollHeight + "px"; });
    return wrap;
  }
  wrap.innerHTML = `<div class="bubble"></div><div class="msg-actions"><button title="Copy">${icon("copy")}</button>${opts.onEdit ? `<button title="Edit">${icon("edit")}</button>` : ""}</div>`;
  const bubble = wrap.querySelector(".bubble"); bubble.textContent = content;
  for (const src of opts.images || []) {
    if (!/^(data:image\/(png|jpeg|webp|gif);base64,|\/api\/images\/[\w-]+\.(png|jpg|webp|gif)$)/.test(src)) continue;
    const img = document.createElement("img"); img.src = src; img.alt = "Attached image"; img.className = "message-image"; bubble.appendChild(img);
  }
  for (const d of opts.documents || []) {
    const chip = document.createElement("div"); chip.className = "message-doc";
    chip.innerHTML = `${icon("page")}<span>${esc(d.name)}</span>`;
    bubble.appendChild(chip);
  }
  const [cp, ed] = wrap.querySelectorAll(".msg-actions button");
  cp.onclick = () => copyCommand(cp, content);
  if (ed) ed.onclick = opts.onEdit;
  return wrap;
}

// scroll handling
// `stick` = keep following new output. Any upward scroll by the user turns it off at once (a wheel notch
// is ~100px, so "still near the bottom" can't be the test: streaming would pull them straight back);
// scrolling back down to the bottom turns it on again. Only reaching the bottom does: rejoining "nearly
// there" snapped people who were reading the last lines down to the end.
let stick = true, lastScrollTop = 0;
const TO_BOTTOM_GAP = 200;      // px from the bottom before the ↓ button shows
const scrollGap = el => el.scrollHeight - el.scrollTop - el.clientHeight;
function syncToBottom() {
  const btn = toBottomBtn, host = S.view === "code" ? $("csComposer") : S.view === "chat" ? $("composerWrap") : null;
  if (host && btn.parentElement !== host) host.prepend(btn);     // it sits above whichever reply box is showing
  btn.classList.toggle("show", !!host && !host.hidden && scrollGap($("scroll")) > TO_BOTTOM_GAP);
}
$("scroll").addEventListener("scroll", () => {
  const el = $("scroll"), gap = scrollGap(el);
  // Going up while not at the bottom. (Content shrinking can also lower scrollTop, but then gap is ~0.)
  if (el.scrollTop < lastScrollTop - 1 && gap > 2) stick = false;
  else if (gap < 24) stick = true;
  lastScrollTop = el.scrollTop;
  syncToBottom();
}, { passive: true });
// Catch the intent before the scroll lands, so a frame of streamed text can't snap the view back first.
$("scroll").addEventListener("wheel", e => { if (e.deltaY < 0) stick = false; }, { passive: true });
let touchY = null;
$("scroll").addEventListener("touchstart", e => { touchY = e.touches[0].clientY; }, { passive: true });
$("scroll").addEventListener("touchmove", e => { if (touchY != null && e.touches[0].clientY > touchY + 4) stick = false; }, { passive: true });
document.addEventListener("keydown", e => {
  if (e.target.closest?.("input, textarea, select, [contenteditable]")) return;
  if (["ArrowUp", "PageUp", "Home"].includes(e.key) || (e.key === " " && e.shiftKey)) stick = false;
});
function scrollDown(force) {
  const el = $("scroll");
  if (S.settings.auto_scroll !== false) {
    if (force) stick = true;
    if (stick) { el.scrollTop = el.scrollHeight; lastScrollTop = el.scrollTop; }
  }
  syncToBottom();
}
// Re-drawing what's already on screen (a reply finished, a setting changed, a message opened for editing)
// keeps a reader where they are; only a newly opened chat or session starts at the bottom.
function keepScrollFor(key) {
  const el = $("scroll"), same = keepScrollFor.key === key && !stick;
  keepScrollFor.key = key;
  const top = el.scrollTop;
  return () => {
    if (!same) return scrollDown(true);
    el.scrollTop = top; lastScrollTop = el.scrollTop; syncToBottom();
  };
}
toBottomBtn.onclick = () => { stick = true; $("scroll").scrollTo({ top: $("scroll").scrollHeight, behavior: "smooth" }); };

// =====================================================================
//  Chat view
// =====================================================================
const SUGGESTIONS = [
  ["What's in the news today?", "Search the web for top headlines", "Give me a quick rundown of today's top news headlines.", { web: true }],
  ["Research in the background", "a deep-dive you can check later", "Research the best budget mechanical keyboards available right now and write a comparison table with prices and pros/cons.", { web: true, bg: true }],
  ["Write some code", "a Python script to rename files", "Write a Python script that renames all .jpeg files in a folder to .jpg.", {}],
  ["Help me plan", "a 3-day trip to Tokyo", "Plan a 3-day trip to Tokyo for a first-time visitor, with a rough budget.", {}],
];

async function openChat(id) {
  if (id && S.incognito) discardIncognito();
  const session = ++S.chatSession;
  if (S.incognito) { S.incognitoPersonalization = false; clearComposerDraft(); }
  syncIncognitoUI();
  if (!id && !S.incognito) { Object.assign(prefs, defaultComposerOptions()); savePrefs(); }
  setView("chat");
  S.chatId = id; S.chat = null;
  if (id) {
    try { const chat = await api(`/api/chats/${id}`); if (session !== S.chatSession) return; S.chat = chat; S.connectionId = chat.connection_id ?? null; S.modelName = chat.connection_id != null ? chat.model_label || null : null; S.apiFailed = false; renderModelMenu(); }
    catch (e) { toast(e.message); return go("#"); }
  }
  renderSidebar(); renderChat(); updateComposer();
  $("input").focus();
  if (S.chat?.live && session === S.chatSession) streamReply({}, () => {}, id);   // a reply still being written: show it as it goes
}

async function loadSuggestions() {
  if (S.incognito || S.settings.suggestions_enabled === false) { return; }
  try {
    const data = await api("/api/suggestions");
    if (S.incognito || S.settings.suggestions_enabled === false) return;
    const items = data.items.map(s => [s.title, s.description, s.prompt, {}]);
    const changed = JSON.stringify(items) !== JSON.stringify(S.suggestions);
    S.suggestions = items;
    if (changed && S.view === "chat" && !S.chat?.messages?.length && !S.controller) renderChat();
  } catch { /* keep default suggestions */ }
}

const HOME_GREETINGS = ["What's up, {name}?", "What's on your mind, {name}?", "What are we working on, {name}?", "Where should we start, {name}?", "Got an idea, {name}?", "Ready when you are, {name}."];
const previousGreeting = Number(sessionStorage.getItem("encoreGreetingIndex") ?? -1);
const homeGreetingIndex = Number.isInteger(previousGreeting) && previousGreeting >= -1 && previousGreeting < HOME_GREETINGS.length ? (previousGreeting + 1) % HOME_GREETINGS.length : 0;
sessionStorage.setItem("encoreGreetingIndex", String(homeGreetingIndex));
function homeGreeting() {
  const name = S.settings.display_name || S.user?.display_name || S.user?.username;
  return name ? HOME_GREETINGS[homeGreetingIndex].replace("{name}", name) : "What's on your mind?";
}


function renderChat() {
  setPageTitle(S.chat?.title);
  renderContext(); renderChatPlan();
  const restoreScroll = keepScrollFor("chat:" + S.chatSession);
  const view = $("view");
  view.innerHTML = ""; view.style.height = "";
  const msgs = S.chat?.messages || [];
  const control = S.health.model_control;
  const blocked = modelUnavailable();
  $("modelBanner").hidden = !blocked || !msgs.length;
  $("bannerLoad").hidden = true;
  $("bannerLoad").disabled = control?.state === "loading" || control?.state === "unloading";
  if (blocked && !msgs.length) {
    view.style.height = "100%";
    const hasConnections = S.connections.length > 0;
    view.innerHTML = `<div class="empty model-empty"><div class="empty-kaomoji" aria-hidden="true">ฅ^•ﻌ•^ฅ</div><h1>Choose a model</h1>${hasConnections ? "" : '<p class="sub">Connect a model server or API to start chatting.</p>'}<button class="btn ${hasConnections ? "ghost" : ""}" id="homeChooseModel">${hasConnections ? "Choose model" : "Add a model connection"}</button></div>`;
    const choose = $("homeChooseModel");
    choose.onclick = () => hasConnections ? openModelSelector(choose) : (modal.classList.add("show"), showTab("models"));
    return;
  }
  if (S.incognito && !msgs.length) {
    view.style.height = "100%";
    view.innerHTML = `<div class="empty incognito-empty"><div class="empty-kaomoji" aria-hidden="true">ฅ(¬ﻌ¬)ฅ</div><h1>I won't peek</h1></div>`;
    return;
  }
  const suggestions = S.settings.suggestions_enabled === false ? [] : S.suggestions.length ? S.suggestions : SUGGESTIONS;
  if (!msgs.length) {
    view.style.height = "100%";
    view.innerHTML = `<div class="empty"><div class="empty-kaomoji" aria-hidden="true">ฅ^•ﻌ•^ฅ</div><h1 class="home-greeting" id="homeGreeting">${esc(homeGreeting())}</h1><div class="suggest" ${suggestions.length ? "" : "hidden"}>${
      suggestions.map((s, i) => `<button data-i="${i}"><b>${esc(s[0])}</b><span>${esc(s[1])}</span></button>`).join("")}</div></div>`;
    view.querySelectorAll(".suggest button").forEach(b => b.onclick = () => {
      const s = suggestions[b.dataset.i];
      Object.assign(prefs, { bg: false }, s[3]); savePrefs(); updateComposer();
      $("input").value = s[2]; send();
    });
    return;
  }
  msgs.forEach((m, idx) => {
    if (m.role === "user") {
      view.appendChild(userEl(m.content, idx === S.editingIndex ? {
        editing: true,
        onCancel: () => { S.editingIndex = -1; renderChat(); },
        onSave: (t) => { S.editingIndex = -1; streamReply({ chat_id: S.chatId, edit_index: idx, content: t, images: m.images || [] }, () => { S.chat.messages = S.chat.messages.slice(0, idx).concat({ role: "user", content: t, images: m.images, documents: m.documents }); }); },
      } : { images: m.images, documents: m.documents, onEdit: () => { if (!S.controller) { S.editingIndex = idx; renderChat(); } } }));
    } else {
      const w = assistantEl();
      fillAssistant(w, m, false);
      view.appendChild(w);
    }
  });
  view.lastElementChild?.classList.add("last");
  restoreScroll();
}

// The checklist pinned above the message box: the reply being written, else the last reply's unfinished list.
function renderChatPlan() {
  const live = S.controller && S.livePlan?.session === S.chatSession;
  renderPlan($("chatPlan"), live ? S.livePlan.plan : [...(S.chat?.messages || [])].reverse().find(m => m.role === "assistant")?.plan, !!live);
}

function retryReply() {
  if (S.controller || (!S.chatId && !S.incognito)) return;
  streamReply({ chat_id: S.chatId, regenerate: true }, () => {
    if (S.chat.messages.at(-1)?.role === "assistant") S.chat.messages.pop();
  });
}

function renderAttachments() {
  const el = $("attachments"); el.replaceChildren(); el.hidden = !S.images.length && !S.documents.length;
  S.images.forEach((src, i) => {
    const card = document.createElement("div"); card.className = "attachment";
    const img = document.createElement("img"); img.src = src; img.alt = `Attachment ${i + 1}`;
    const remove = document.createElement("button"); remove.type = "button"; remove.textContent = "×"; remove.setAttribute("aria-label", `Remove image ${i + 1}`);
    remove.onclick = () => { if (S.controller) return; S.images.splice(i, 1); renderAttachments(); updateComposer(); };
    card.append(img, remove); el.appendChild(card);
  });
  S.documents.forEach((d, i) => {
    const card = document.createElement("div"); card.className = "attachment doc";
    const label = document.createElement("span"); label.className = "doc-name"; label.textContent = d.name;
    const size = document.createElement("small"); size.textContent = d.data ? "PDF" : `${Math.max(1, Math.round(d.text.length / 1024))} KB`;
    const remove = document.createElement("button"); remove.type = "button"; remove.textContent = "×"; remove.setAttribute("aria-label", `Remove ${d.name}`);
    remove.onclick = () => { if (S.controller) return; S.documents.splice(i, 1); renderAttachments(); updateComposer(); };
    card.append(label, size, remove); el.appendChild(card);
  });
}
function positionComposerMenu() {
  const bounds = $("composerPlus").getBoundingClientRect();
  const menu = $("composerMenu");
  menu.style.left = Math.max(10, Math.min(bounds.left, innerWidth - 270)) + "px";
  menu.style.bottom = Math.max(10, innerHeight - bounds.top + 10) + "px";
}
function localAvailable() { return false; }
// Start on the user's default model, else the first connection.
function applyDefaultModel() {
  const id = S.settings.default_connection_id;
  if (id != null && S.connections.some(c => c.id === id)) { S.connectionId = id; S.modelName = S.settings.default_model || null; }
  else if (S.connectionId === null && S.connections.length) { S.connectionId = S.connections[0].id; S.modelName = null; }
  renderModelMenu(); updateComposer();
  // No saved default, or its connection was removed: remember this pick.
  ensureModelPicked().then(ok => { if (ok && (S.settings.default_connection_id == null || connectionRemoved(S.settings.default_connection_id))) saveDefaultModel(); });
}
function saveDefaultModel() {
  if (S.connectionId === null || !S.modelName) return;
  api("/api/settings", { method: "PUT", body: { default_connection_id: S.connectionId, default_model: S.modelName } })
    .then(saved => { S.settings = saved; }).catch(() => {});
}
function selectedConnection() { return S.connections.find(connection => connection.id === S.connectionId); }
// Model for the selected connection (null for local).
function currentModel() { return selectedConnection() ? S.modelName || null : null; }
S.connectionModels = {}; // connection id -> { status: "loading" | "ok" | "error", models: [], loading, checked }
// An endpoint's models, plus one already in use.
// What different servers' names for one model share (as backend/pool.py model_key): LM Studio's
// "qwen/qwen3.5-9b" and Ollama's "qwen3.5:9b" are the same model.
const modelKey = name => name.trim().toLowerCase().split("/").pop().replace(/:latest$/, "").replace(/[\s:_]+/g, "-");
// A connection's models, across its pool, each model once (the first name seen for it wins).
function modelsFor(connection, extra) {
  const listed = [connection, ...poolMembers(connection).filter(m => m !== connection)].flatMap(m => S.connectionModels[m.id]?.models || []);
  const byKey = new Map();
  for (const name of [...(extra ? [extra] : []), ...listed]) if (!byKey.has(modelKey(name))) byKey.set(modelKey(name), name);
  return [...byKey.values()].sort((a, b) => a === extra ? -1 : b === extra ? 1 : a.localeCompare(b));
}
// The servers a connection's requests can go to: its pool, or just itself.
function poolMembers(connection) { return connection.pool ? S.connections.filter(c => poolKey(c) === poolKey(connection)) : [connection]; }
// Each server in the pool with its own name for the model, or null where it isn't listed.
function serversFor(connection, model) {
  return poolMembers(connection).map(m => ({ server: m, name: (S.connectionModels[m.id]?.models || []).find(x => modelKey(x) === modelKey(model)) || null }));
}
function serversWith(connection, model) { return serversFor(connection, model).filter(x => x.name).length; }
// Hover text: which servers in the pool have the model, and under what name.
function poolModelTip(connection, model) {
  const servers = serversFor(connection, model);
  const has = servers.filter(x => x.name), missing = servers.filter(x => !x.name);
  const unknown = x => S.connectionModels[x.server.id]?.status !== "ok";
  return [model, "On: " + (has.map(x => x.server.name + (x.name !== model ? ` (as ${x.name})` : "")).join(", ") || "none"),
    ...(missing.length ? ["Not on: " + missing.map(x => x.server.name + (unknown(x) ? " (couldn't list models)" : "")).join(", ")] : [])].join("\n");
}
// Ensure a connection has a model picked (default: first listed).
async function ensureModelPicked() {
  const connection = selectedConnection();
  if (!connection || S.modelName) return true;
  await ensureConnectionModels();
  if (selectedConnection() !== connection || S.modelName) return !!S.modelName;
  S.modelName = S.connectionModels[connection.id]?.models[0] || null;
  renderModelMenu(); updateComposer();
  return !!S.modelName;
}
// Embedding models can't chat; hide them from pickers.
const isEmbeddingModel = id => /embed/i.test(id);
function chatModels(models) { return models.filter(m => !isEmbeddingModel(m)); }
// A server can swap the model it runs at any time, so its list is asked for again once it's a few seconds old.
// The old list stays up while the new one loads.
const MODEL_LIST_FRESH_MS = 5000;
function ensureConnectionModels() {
  return Promise.all(S.connections.map(async connection => {
    const entry = S.connectionModels[connection.id] ||= { status: "loading", models: [], loading: false, checked: 0 };
    if (entry.loading || (entry.status === "ok" && Date.now() - entry.checked < MODEL_LIST_FRESH_MS)) return entry.promise;
    entry.loading = true;
    entry.promise = api(`/api/model-connections/${connection.id}/models`)
      .then(result => { entry.status = "ok"; entry.models = chatModels(result.models).sort((a, b) => a.localeCompare(b)); })
      .catch(() => { entry.status = "error"; })
      .finally(() => { entry.loading = false; entry.checked = Date.now(); });
    await entry.promise;
    if ($("modelSelectMenu").matches(":popover-open")) renderModelMenu();
  }));
}
async function loadModelConnections() {
  const [connections, policy] = await Promise.all([api("/api/model-connections").catch(() => []), api("/api/connection-policy").catch(() => null)]);
  S.connections = connections; if (policy) S.connPolicy = policy;
  S.connectionModels = {};
  renderModelMenu();
  loadConnStatus();
}
// Live status of each connection (ready / busy / offline), the same for every user of the server.
S.connStatus = {}; S.connPolicy = { admins_only: false, can_add: true };
async function loadConnStatus() {
  if (!S.connections.length) return;
  try { S.connStatus = await api("/api/model-connections/status"); } catch { return; }
  // A failed reply marks the connection unavailable until its server answers the status check again.
  const live = S.connStatus[S.connectionId];
  if (S.apiFailed && live && live.status !== "offline" && live.status !== "unknown" && !S.controller) S.apiFailed = false;
  paintConnStatus(); updateStatus();
}
const STATUS_LABEL = { ready: "Ready", busy: "Busy", offline: "Offline", unknown: "Checking" };
function connStatusText(st) {
  if (!st) return "";
  const parts = [STATUS_LABEL[st.status] || st.status];
  if (st.status !== "offline" && st.status !== "unknown" && (st.in_use || st.capacity > 1)) parts.push(`${st.in_use}/${st.capacity} in use`);
  if (st.members > 1) parts.push(`${st.members_up}/${st.members} servers up`);
  if (st.status === "offline" && st.error) parts.push(st.error);
  return parts.join(" · ");
}
function connStatusHtml(st) { return st ? `<span class="conn-status ${esc(st.status)}" title="${esc(connStatusText(st))}"><i></i>${esc(connStatusText(st))}</span>` : ""; }
function paintConnStatus() {
  const sel = $("modelSelector"), st = S.connStatus[S.connectionId];
  sel.dataset.status = st?.status || "";
  if (st && selectedConnection()) sel.title = `${sel.querySelector("span").textContent} · ${poolLabel(selectedConnection())} · ${connStatusText(st)}`;
  if ($("modelSelectMenu").matches(":popover-open")) renderModelMenu();
  document.querySelectorAll("[data-api-model]").forEach(card => {
    const slot = card.querySelector(".conn-status-slot"); if (slot) setHTML(slot, connStatusHtml(S.connStatus[card.dataset.apiModel]));
  });
}
// Connections in one pool share models, so the picker shows the pool once (its first member stands for it).
const poolKey = c => c.pool ? `${c.shared ? "shared" : "own"}:${c.pool}` : `id:${c.id}`;
const poolLabel = c => c.pool || c.name;
function pickerConnections() {
  const seen = new Set();
  return S.connections.filter(c => { const k = poolKey(c); if (seen.has(k)) return false; seen.add(k); return true; });
}
// Menu content for a model picker, given the current selection {connectionId, model} (connectionId null = the local model).
function modelMenuContent(sel) {
  const option = (connection, model, label, selected, note = "", tip = "") => `<button ${connection === "local" ? 'id="defaultModelOption"' : ""} data-connection="${connection}" ${model ? `data-model="${esc(model)}"` : ""} role="menuitemradio" aria-checked="${selected}" title="${esc(tip || label + (note ? " · " + note : ""))}"><span>${esc(label)}</span>${note ? `<small class="faint">${esc(note)}</small>` : ""}${selected ? icon("check") : ""}</button>`;
  const active = sel.model;
  const shown = pickerConnections();
  const picked = sel.connectionId != null ? S.connections.find(c => c.id === sel.connectionId) : null;
  const selectedKey = picked ? poolKey(picked) : null;
  return (localAvailable() ? option("local", null, "Qwen4-35B-A3B", sel.connectionId === null) : "") + shown.map(c => {
    // A pooled pick shows under its pool's entry, whichever member was saved.
    const connection = selectedKey && poolKey(c) === selectedKey ? picked : c;
    const members = poolMembers(connection);
    const states = members.map(m => S.connectionModels[m.id]?.status);
    const models = modelsFor(connection, connection.id === sel.connectionId ? active : null);
    const note = !models.length && states.includes("loading") ? "Loading models…" : states.every(x => x === "error") ? "Couldn't list models" : states.every(x => x === "ok") && !models.length ? "No models found" : "";
    const st = S.connStatus[connection.id];
    const servers = members.length > 1 ? `${members.length} servers` : "";
    return `<div class="model-menu-group" role="presentation">${st ? `<span class="conn-dot ${esc(st.status)}" title="${esc(connStatusText(st))}"></span>` : ""}${esc(poolLabel(connection))}${[servers, note || (st && st.status !== "ready" ? connStatusText(st) : "")].filter(Boolean).map(t => ` <small>· ${esc(t)}</small>`).join("")}</div>` +
      models.map(model => { const n = members.length > 1 ? serversWith(connection, model) : 0;
        return option(connection.id, model, model, connection.id === sel.connectionId && model === active, n ? `on ${n} of ${members.length}` : "", n ? poolModelTip(connection, model) : ""); }).join("");
  }).join("");
}
function modelPickerLabel(sel) {
  const connection = sel.connectionId != null ? S.connections.find(c => c.id === sel.connectionId) : null;
  return connection ? sel.model || "Choose model" : sel.connectionId ? "Unavailable" : localAvailable() ? "Qwen4" : "Choose model";
}
function updateModelAnchor(anchor, sel) {
  const label = modelPickerLabel(sel);
  const connection = sel.connectionId != null ? S.connections.find(c => c.id === sel.connectionId) : null;
  anchor.querySelector("span").textContent = label;
  anchor.title = connection ? `${label} · ${poolLabel(connection)}` : "Choose model";
  anchor.dataset.status = (connection && S.connStatus[connection.id]?.status) || "";
  anchor.setAttribute("aria-label", connection ? `Choose model: ${label}` : "Choose model");
}
function renderModelMenuFor(menu, sel, anchor) {
  menu.innerHTML = modelMenuContent(sel);
  updateModelAnchor(anchor, sel);
}
function renderModelMenu() {
  renderModelMenuFor($("modelSelectMenu"), { connectionId: S.connectionId, model: currentModel() }, $("modelSelector"));
}

// A model picker: a button that opens a popover menu listing connections and models. Shared by the chat
// composer and the coding-agent composer; `getSel`/`setSel` read and write the picker's selection.
function wireModelPicker(anchorId, menuId, getSel, setSel) {
  const anchor = $(anchorId), menu = $(menuId);
  if (!anchor || !menu) return;
  anchor.onclick = () => {
    const bounds = anchor.getBoundingClientRect();
    menu.style.left = Math.max(10, Math.min(bounds.right - 250, innerWidth - 260)) + "px";
    menu.style.bottom = Math.max(10, innerHeight - bounds.top + 10) + "px";
    menu.togglePopover();
    if (menu.matches(":popover-open")) {
      renderModelMenuFor(menu, getSel(), anchor);
      ensureConnectionModels().then(() => { if (menu.matches(":popover-open")) renderModelMenuFor(menu, getSel(), anchor); });
    }
  };
  menu.addEventListener("toggle", e => anchor.setAttribute("aria-expanded", String(e.newState === "open")));
  menu.onclick = e => {
    const button = e.target.closest("[data-connection]"); if (!button) return;
    setSel(button.dataset.connection === "local" ? null : Number(button.dataset.connection), button.dataset.model || null);
    menu.hidePopover();
  };
  menu.addEventListener("keydown", e => e.stopPropagation());
}
// The reasoning slider rail, shared by every reasoning picker.
function reasoningRailHtml() {
  return `<div class="reasoning-selection" aria-hidden="true"></div>
    <div class="reasoning-options" aria-hidden="true">
      <span class="reasoning-option" data-effort="0">${icon("power")}<span>Off</span></span>
      <span class="reasoning-option" data-effort="1"><span class="effort-bars"><i class="lit" style="height:6px"></i><i class="" style="height:9px"></i><i class="" style="height:12px"></i><i class="" style="height:15px"></i></span><span>Low</span></span>
      <span class="reasoning-option" data-effort="2"><span class="effort-bars"><i class="lit" style="height:6px"></i><i class="lit" style="height:9px"></i><i class="lit" style="height:12px"></i><i class="" style="height:15px"></i></span><span>High</span></span>
      <span class="reasoning-option" data-effort="3"><span class="effort-bars"><i class="lit" style="height:6px"></i><i class="lit" style="height:9px"></i><i class="lit" style="height:12px"></i><i class="lit" style="height:15px"></i></span><span>Extra High</span></span>
    </div>
    <input class="reasoning-slider" type="range" min="0" max="3" step="1" value="0" aria-label="Reasoning level" aria-valuetext="Off">`;
}
function reasoningMenuHtml(menuId) {
  return `<div id="${menuId}" class="reasoning-menu" popover="auto">
    <div class="reasoning-header"><span>${icon("bulb")}Reasoning</span><button class="icon-btn" data-close-reasoning aria-label="Close reasoning">${icon("x")}</button></div>
    <div class="reasoning-rail">${reasoningRailHtml()}</div>
  </div>`;
}
function modelMenuPopover(menuId) {
  return `<div id="${menuId}" class="composer-menu model-select-menu" popover="auto" role="menu" aria-label="Model"></div>`;
}
// A reasoning picker: a toggle button that opens a popover with the effort slider. `setLevel` writes the level.
function wireReasoningPicker(anchorId, menuId, setLevel) {
  const anchor = $(anchorId), menu = $(menuId);
  if (!anchor || !menu) return;
  const slider = menu.querySelector(".reasoning-slider");
  anchor.onclick = () => {
    const bounds = anchor.getBoundingClientRect();
    menu.style.left = Math.max(10, Math.min(bounds.right - 280, innerWidth - 290)) + "px";
    menu.style.bottom = Math.max(10, innerHeight - bounds.top + 10) + "px";
    menu.togglePopover();
  };
  menu.addEventListener("toggle", e => anchor.setAttribute("aria-expanded", String(e.newState === "open")));
  menu.addEventListener("keydown", e => e.stopPropagation());
  const selectAt = clientX => {
    const bounds = slider.getBoundingClientRect();
    setLevel(REASONING_LEVELS[Math.max(0, Math.min(3, Math.floor((clientX - bounds.left) / bounds.width * 4)))]);
  };
  slider.addEventListener("pointerdown", e => { if (e.button !== 0) return; e.preventDefault(); slider.focus(); slider.setPointerCapture(e.pointerId); selectAt(e.clientX); });
  slider.addEventListener("pointermove", e => { if (slider.hasPointerCapture(e.pointerId)) selectAt(e.clientX); });
  slider.addEventListener("pointerup", e => { if (slider.hasPointerCapture(e.pointerId)) slider.releasePointerCapture(e.pointerId); });
  menu.querySelector("[data-close-reasoning]").onclick = () => { menu.hidePopover(); anchor.focus(); };
}
// Paint a reasoning picker's toggle label and slider for the current level.
function renderReasoningPicker(anchorId, menuId, level, supportsReasoning) {
  const anchor = $(anchorId), menu = $(menuId);
  if (!anchor || !menu) return;
  const slider = menu.querySelector(".reasoning-slider"), rail = menu.querySelector(".reasoning-rail");
  const index = REASONING_LEVELS.indexOf(level);
  slider.value = index;
  slider.setAttribute("aria-valuetext", REASONING_NAMES[index]);
  rail.style.setProperty("--effort-index", index);
  menu.querySelectorAll("[data-effort]").forEach((o, i) => o.classList.toggle("selected", i === index));
  anchor.querySelector("span").textContent = supportsReasoning && level !== "off" ? REASONING_NAMES[index] : "Think";
  anchor.classList.toggle("on", supportsReasoning && level !== "off");
  anchor.title = supportsReasoning ? `Reasoning: ${REASONING_NAMES[index]}` : "The server decides how much this model thinks. To choose here, set Reasoning controls to Automatic in Settings → Models.";
  anchor.disabled = !supportsReasoning;
  slider.disabled = !supportsReasoning;
}
function selectConnection(id, model = null) {
  if (S.controller) return;
  S.connectionId = id === "local" ? null : Number(id); S.apiFailed = false;
  S.modelName = S.connectionId === null ? null : model;
  renderModelMenu(); updateComposer();
  if (S.view === "chat") renderChat();
  ensureModelPicked();
}
function openModelSelector(anchor = $("modelSelector")) {
  const bounds = anchor.getBoundingClientRect(), menu = $("modelSelectMenu");
  menu.style.left = Math.max(10, Math.min(bounds.right - 250, innerWidth - 260)) + "px";
  menu.style.bottom = Math.max(10, innerHeight - bounds.top + 10) + "px";
  menu.togglePopover();
  if (menu.matches(":popover-open")) { ensureConnectionModels(); renderModelMenu(); }
}
$("modelSelector").onclick = () => openModelSelector();
$("modelSelectMenu").addEventListener("toggle", event => $("modelSelector").setAttribute("aria-expanded", String(event.newState === "open")));
$("modelSelectMenu").onclick = event => {
  const button = event.target.closest("[data-connection]"); if (!button) return;
  selectConnection(button.dataset.connection, button.dataset.model || null); $("modelSelectMenu").hidePopover();
};
$("modelSelector").addEventListener("keydown", event => {
  if (event.key === "ArrowDown") { event.preventDefault(); if (!$("modelSelectMenu").matches(":popover-open")) openModelSelector(); $("modelSelectMenu").querySelector('[aria-checked="true"]')?.focus(); }
});
$("modelSelectMenu").addEventListener("keydown", event => event.stopPropagation());
window.addEventListener("resize", () => { if ($("modelSelectMenu").matches(":popover-open")) $("modelSelectMenu").hidePopover(); });
$("composerPlus").onclick = () => { positionComposerMenu(); $("composerMenu").togglePopover(); };
$("composerMenu").addEventListener("toggle", event => {
  $("composerPlus").setAttribute("aria-expanded", String(event.newState === "open"));
});
$("composerMenu").addEventListener("keydown", event => {
  event.stopPropagation();
  const buttons = Array.from(event.currentTarget.querySelectorAll("button")).filter(b => !b.hidden && !b.disabled);
  if (event.key === "ArrowDown" || event.key === "ArrowUp") {
    event.preventDefault();
    const step = event.key === "ArrowDown" ? 1 : -1;
    buttons[(buttons.indexOf(document.activeElement) + step + buttons.length) % buttons.length]?.focus();
  }
});
$("composerPlus").addEventListener("keydown", event => {
  if (event.key === "ArrowDown") { event.preventDefault(); positionComposerMenu(); $("composerMenu").showPopover(); $("attachImage").focus(); }
});
window.addEventListener("resize", () => { if ($("composerMenu").matches(":popover-open")) positionComposerMenu(); });
$("attachImage").onclick = () => { $("composerMenu").hidePopover(); $("imageInput").click(); };
async function readImages(files, list) {
  for (const file of files) {
    if (list.length >= 4) { toast("Attach up to 4 images per message."); break; }
    if (!/^image\/(png|jpeg|webp|gif)$/.test(file.type)) { toast("Choose PNG, JPEG, WebP, or GIF images."); continue; }
    if (file.size > 5 * 1024 * 1024) { toast("Each image must be 5 MB or smaller."); continue; }
    list.push(await new Promise((resolve, reject) => { const reader = new FileReader(); reader.onload = () => resolve(reader.result); reader.onerror = () => reject(new Error("Could not read image.")); reader.readAsDataURL(file); }));
  }
}
function pastedImages(event, input) {
  const files = Array.from(event.clipboardData?.items || [])
    .filter(item => item.kind === "file" && item.type.startsWith("image/"))
    .map(item => item.getAsFile()).filter(Boolean);
  if (!files.length) return files;
  event.preventDefault();
  const text = event.clipboardData.getData("text/plain");
  if (text) input.setRangeText(text, input.selectionStart, input.selectionEnd, "end");
  return files;
}
function imagePicker(input, box, changed = () => {}) {
  const pics = { list: [], reading: false };
  const draw = () => {
    box.hidden = !pics.list.length;
    box.replaceChildren(...pics.list.map((src, i) => {
      const card = document.createElement("div"); card.className = "attachment";
      const img = document.createElement("img"); img.src = src; img.alt = `Attachment ${i + 1}`;
      const remove = document.createElement("button"); remove.type = "button"; remove.textContent = "×"; remove.setAttribute("aria-label", `Remove image ${i + 1}`);
      remove.onclick = () => { pics.list = pics.list.filter(x => x !== src); draw(); };
      card.append(img, remove);
      return card;
    }));
    changed();
  };
  pics.add = async files => {
    if (pics.reading || !files.length) return;
    pics.reading = true; changed();
    const list = [...pics.list];
    try { await readImages(files, list); } catch (e) { toast(e.message); }
    pics.list = list; pics.reading = false; draw();
  };
  pics.sent = images => { pics.list = pics.list.filter(x => !images.includes(x)); draw(); };
  pics.choose = () => {
    const file = document.createElement("input");
    file.type = "file"; file.multiple = true; file.accept = "image/png,image/jpeg,image/webp,image/gif";
    file.onchange = () => pics.add(Array.from(file.files));
    file.click();
  };
  input.addEventListener("paste", event => pics.add(pastedImages(event, input)));
  return pics;
}
async function addImages(files) {
  if (S.controller || S.readingImages) return;
  S.readingImages = true; updateComposer();
  try {
    const before = S.images.length;
    await readImages(files, S.images);
    if (S.images.length > before) { prefs.bg = false; savePrefs(); }
  } catch (e) { toast(e.message); }
  finally { $("imageInput").value = ""; S.readingImages = false; renderAttachments(); updateComposer(); }
}
$("imageInput").onchange = () => addImages(Array.from($("imageInput").files));
$("attachDoc").onclick = () => { $("composerMenu").hidePopover(); $("docInput").click(); };
async function addDocuments(files) {
  if (S.controller || S.readingDocs) return;
  S.readingDocs = true; updateComposer();
  try {
    for (const file of files) {
      if (S.documents.length >= MAX_DOCS) { toast(`Attach up to ${MAX_DOCS} documents per message.`); break; }
      const isPdf = file.type === "application/pdf" || /\.pdf$/i.test(file.name);
      const isText = file.type.startsWith("text/") || TEXT_EXT.test(file.name);
      if (!isPdf && !isText) { toast("Attach text files or PDFs."); continue; }
      if (isPdf) {
        if (file.size > MAX_PDF_BYTES) { toast("PDFs must be 10 MB or smaller."); continue; }
        const buf = new Uint8Array(await file.arrayBuffer());
        let bin = "";
        for (let i = 0; i < buf.length; i += 0x8000) bin += String.fromCharCode(...buf.subarray(i, i + 0x8000));
        S.documents.push({ name: file.name, data: btoa(bin) });
      } else {
        if (file.size > MAX_DOC_BYTES) { toast("Text files must be 1 MB or smaller."); continue; }
        S.documents.push({ name: file.name, text: await file.text() });
      }
      prefs.bg = false; savePrefs();
    }
  } catch (e) { toast(e.message); }
  finally { $("docInput").value = ""; S.readingDocs = false; renderAttachments(); updateComposer(); }
}
$("docInput").onchange = () => addDocuments(Array.from($("docInput").files));
$("input").addEventListener("paste", (event) => {
  const files = pastedImages(event, $("input"));
  if (files.length) { addImages(files); autosize(); }
});
// Drag-and-drop images anywhere over the chat.
let imageDragDepth = 0;
function isFileDrag(event) { return Array.from(event.dataTransfer?.types || []).includes("Files"); }
function clearImageDrop() { imageDragDepth = 0; $("imageDropZone").hidden = true; }
document.addEventListener("dragenter", event => {
  if (!isFileDrag(event) || S.view !== "chat" || !S.user) return;
  event.preventDefault(); imageDragDepth++; $("imageDropZone").hidden = false;
});
document.addEventListener("dragover", event => {
  if (!isFileDrag(event)) return;
  event.preventDefault(); event.dataTransfer.dropEffect = S.view === "code" && S.code?.pics || S.view === "chat" && !S.controller && !S.readingImages ? "copy" : "none";
});
document.addEventListener("dragleave", event => {
  if (imageDragDepth > 0 && --imageDragDepth === 0) clearImageDrop();
});
document.addEventListener("drop", event => {
  if (!isFileDrag(event)) return;
  event.preventDefault(); clearImageDrop();
  if (S.view === "code" && S.code?.pics) { S.code.pics.add(Array.from(event.dataTransfer.files)); $("csInput").focus(); return; }
  if (S.view !== "chat" || !S.user) return;
  if (S.controller || S.readingImages) { toast("Wait for the current operation before adding images."); return; }
  addImages(Array.from(event.dataTransfer.files)); $("input").focus();
});
window.addEventListener("blur", clearImageDrop);

// composer
function paintGenerationLabel(phase) {
  const label = $("generationLabel");
  if (label.dataset.phase === phase) return;
  label.dataset.phase = phase;
  label.setAttribute("aria-label", phase);
  label.innerHTML = `<span class="letter-glow" aria-hidden="true">${Array.from(phase).map((ch, i) => `<span style="--letter-delay:${i * 0.065}s">${ch === " " ? "&nbsp;" : esc(ch)}</span>`).join("")}</span>`;
}
function setGenerationPhase(phase) {
  if (S.generationPhase === phase) return;
  S.generationPhase = phase; paintGenerationLabel(phase);
}
function updateStatus() {
  const control = S.health.model_control;
  const remote = S.connectionId !== null;
  const st = $("status"), unavailable = remote ? S.apiFailed || !selectedConnection() || S.connStatus[S.connectionId]?.status === "offline" : control?.state !== "loading" && (control?.desired_loaded === false || control?.state === "error" || S.health.model === "offline");
  const busy = remote ? !!S.controller : !!S.controller || S.health.busy || S.health.active_tasks > 0 || S.health.model !== "ready";
  st.className = "status " + (unavailable ? "bad" : busy ? "wait" : "ok");
  const label = unavailable ? "Unavailable" : busy ? "Busy" : "Ready";
  st.title = label; st.setAttribute("aria-label", label);
  const path = unavailable ? "M9 9l6 6M15 9l-6 6" : busy ? "M9 12h6" : "M8 12l3 3 5-6";
  if ($("statusMark").getAttribute("d") !== path) $("statusMark").setAttribute("d", path);
}
function updateComposer() {
  syncIncognitoUI();
  const busy = !!S.controller;
  $("composerWrap").hidden = S.view !== "chat" || (modelUnavailable() && !busy);
  $("composer").classList.toggle("is-generating", busy);
  $("composerProgress").hidden = !busy;
  paintGenerationLabel(S.generationPhase);
  $("send").setAttribute("aria-label", busy ? "Stop generating" : "Send message");
  const supportsReasoning = !selectedConnection() || selectedConnection().thinking !== false;
  $("thinkToggle").disabled = busy || !supportsReasoning;
  $("modelSelector").disabled = busy;
  updateStatus();
  $("send").innerHTML = busy ? '<span class="stopsq"></span>' : icon("up");
  $("send").disabled = !busy && (modelUnavailable() || S.readingImages || S.readingDocs || (!$("input").value.trim() && !S.images.length && !S.documents.length));
  $("send").title = busy ? "Stop generating" : prefs.bg ? "Start background task" : "Send";
  $("attachImage").disabled = busy || S.readingImages;
  $("attachDoc").disabled = busy || S.readingDocs;
  for (const [id, value] of [["webToggle", prefs.web], ["mcpToggle", prefs.mcp && !S.incognito], ["thinkToggle", prefs.think && supportsReasoning], ["bgToggle", prefs.bg]])
    $(id).setAttribute("aria-pressed", String(!!value));
  $("bgToggle").disabled = S.incognito || busy || S.images.length > 0 || S.documents.length > 0;
  $("bgTooltip").textContent = S.incognito ? "Background tasks are unavailable while using Incognito" : "Run as a background task";
  $("bgTooltipAnchor").tabIndex = $("bgToggle").disabled ? 0 : -1;
  $("mcpToggle").disabled = S.incognito;
  $("mcpToggle").title = S.incognito ? "Unavailable in incognito" : "Use connected apps";
  $("webToggle").classList.toggle("on", prefs.web);
  $("thinkToggle").classList.toggle("on", prefs.think && supportsReasoning);
  const levelIndex = REASONING_LEVELS.indexOf(prefs.reasoning_level);
  $("thinkLevelLabel").textContent = prefs.think && supportsReasoning ? REASONING_NAMES[levelIndex] : "Think";
  $("thinkToggle").title = supportsReasoning ? `Reasoning: ${REASONING_NAMES[levelIndex]}` : "The server decides how much this model thinks. To choose here, set Reasoning controls to Automatic in Settings → Models.";
  $("reasoningSlider").value = levelIndex;
  $("reasoningSlider").setAttribute("aria-valuetext", REASONING_NAMES[levelIndex]);
  $("reasoningRail").style.setProperty("--effort-index", levelIndex);
  $("reasoningMenu").querySelectorAll("[data-effort]").forEach((option, i) => option.classList.toggle("selected", i === levelIndex));
  $("mcpToggle").classList.toggle("on", prefs.mcp && !S.incognito);
  $("mcpToggle").hidden = !(S.health.mcp_tools > 0);
  $("bgToggle").classList.toggle("on", prefs.bg);
  $("input").placeholder = S.incognito ? "Ask anything privately" : busy ? "Draft your next message…" : prefs.bg ? "Describe a task to run in the background…" : "Ask anything";
}
for (const [id, k] of [["webToggle", "web"], ["mcpToggle", "mcp"], ["bgToggle", "bg"]])
  $(id).onclick = () => { prefs[k] = !prefs[k]; savePrefs(); updateComposer(); };
$("thinkToggle").onclick = () => {
  const bounds = $("thinkToggle").getBoundingClientRect(), menu = $("reasoningMenu");
  menu.style.left = Math.max(10, Math.min(bounds.right - 280, innerWidth - 290)) + "px";
  menu.style.bottom = Math.max(10, innerHeight - bounds.top + 10) + "px";
  menu.togglePopover();
};
$("reasoningMenu").addEventListener("toggle", event => {
  $("thinkToggle").setAttribute("aria-expanded", String(event.newState === "open"));
});
$("reasoningMenu").addEventListener("keydown", event => event.stopPropagation());
$("reasoningSlider").oninput = () => {
  prefs.reasoning_level = REASONING_LEVELS[Number($("reasoningSlider").value)];
  prefs.think = prefs.reasoning_level !== "off"; savePrefs(); updateComposer();
};
function selectReasoningAt(clientX) {
  const slider = $("reasoningSlider"), bounds = slider.getBoundingClientRect();
  slider.value = Math.max(0, Math.min(3, Math.floor((clientX - bounds.left) / bounds.width * 4)));
  slider.dispatchEvent(new Event("input"));
}
$("reasoningSlider").addEventListener("pointerdown", event => {
  if (event.button !== 0) return;
  event.preventDefault(); event.currentTarget.focus(); event.currentTarget.setPointerCapture(event.pointerId);
  selectReasoningAt(event.clientX);
});
$("reasoningSlider").addEventListener("pointermove", event => {
  if (event.currentTarget.hasPointerCapture(event.pointerId)) selectReasoningAt(event.clientX);
});
$("reasoningSlider").addEventListener("pointerup", event => {
  if (event.currentTarget.hasPointerCapture(event.pointerId)) event.currentTarget.releasePointerCapture(event.pointerId);
});
$("closeReasoning").onclick = () => { $("reasoningMenu").hidePopover(); $("thinkToggle").focus(); };
window.addEventListener("resize", () => { if ($("reasoningMenu").matches(":popover-open")) $("reasoningMenu").hidePopover(); });
function fitPrompt(el) {
  el.style.height = el.style.overflowY = "";
  if (!el.value || !el.clientWidth) return;
  el.style.height = el.scrollHeight + "px";
  el.style.overflowY = el.scrollHeight > el.clientHeight + 1 ? "auto" : "hidden";
}
const promptWidths = new WeakMap();
const promptObserver = new ResizeObserver(entries => {
  for (const { target, contentRect } of entries) {
    if (promptWidths.get(target) === contentRect.width) continue;
    promptWidths.set(target, contentRect.width);
    requestAnimationFrame(() => fitPrompt(target));
  }
});
promptObserver.observe($("input"));
function autosize() { fitPrompt($("input")); }
$("input").addEventListener("input", () => { autosize(); updateComposer(); warmChat(); });

// While you type, ask the model server to read the conversation so far, so the reply starts at once. The server
// decides whether it's worth it (local models only, not twice for the same conversation); this only says when.
const warmedAt = new Map();
function warmSoon(key, path, body) {
  const last = warmedAt.get(key) || 0;
  if (Date.now() - last < 60_000) return;
  warmedAt.set(key, Date.now());
  api(path, { body }).catch(() => {});
}
function warmChat() {
  if (!S.chatId || S.incognito || S.controller || prefs.bg || !$("input").value.trim()) return;
  if (S.chat?.messages?.at(-1)?.role !== "assistant") return;
  warmSoon("chat:" + S.chatId, `/api/chats/${S.chatId}/warm`, { connection_id: S.connectionId, model: currentModel(), web: prefs.web, think: prefs.think, reasoning_level: prefs.reasoning_level, mcp: prefs.mcp });
}
$("input").addEventListener("keydown", (e) => {
  if (e.key === "Enter" && !e.shiftKey && !e.isComposing) { e.preventDefault(); if (!S.controller) send(); }
});
$("send").onclick = () => S.controller ? stopReply() : send();
// Replies keep going on the server when the page closes, so stopping one has to tell the server.
function stopReply() {
  if (S.liveChatId) api(`/api/chats/${S.liveChatId}/stop`, { method: "POST" }).catch(() => {});
  S.controller?.abort();
}

async function send() {
  if (S.incognito) prefs.bg = false;
  if (modelUnavailable()) { toast("An admin must load encore before sending a message."); return; }
  if (!await ensureModelPicked()) { toast("This connection didn't list any models. Check it in Settings → API models."); return; }
  const text = $("input").value.trim();
  if ((!text && !S.images.length && !S.documents.length) || S.controller || S.readingImages || S.readingDocs) return;
  if (prefs.bg) {
    try {
      const { id } = await api("/api/tasks", { body: { prompt: text, web: prefs.web, think: prefs.think, reasoning_level: prefs.reasoning_level, mcp: prefs.mcp, connection_id: S.connectionId, model: currentModel() } });
      $("input").value = ""; autosize(); updateComposer();
      askNotify();
      toast("Task started — you can leave this page and check back later.");
      go("#task/" + id);
    } catch (e) { toast(e.message); }
    return;
  }
  $("input").value = ""; autosize();
  const images = S.images; S.images = [];
  const documents = S.documents; S.documents = [];
  renderAttachments();
  streamReply({ chat_id: S.chatId, content: text, images, documents }, () => {
    S.chat ??= { id: null, title: S.incognito ? "Incognito" : text, messages: [] };
    S.chat.messages.push({ role: "user", content: text, images, documents });
  });
}

function watchReplySilence(onStall, onText) {
  let timer;
  const arm = () => { clearTimeout(timer); timer = setTimeout(onStall, 30_000); };
  arm();
  return {
    text() { onText(); arm(); },
    stop() { clearTimeout(timer); },
  };
}

async function streamReply(body, applyLocal, resumeId = null) {
  const privateMode = S.incognito, session = S.chatSession, connectionId = S.connectionId, modelName = currentModel();
  S.apiFailed = false;
  applyLocal();
  PV.dismissed = false; PV.auto = "";
  const privateHistory = privateMode ? S.chat.messages.map(message => ({ role: message.role, content: message.content || "", images: message.role === "user" ? message.images || [] : [],
    documents: message.role === "user" ? message.documents || [] : [],
    image_prompts: message.role === "assistant" ? (message.steps || []).filter(s => s.type === "image" && s.url).map(s => s.prompt || "").slice(0, 4) : [] })) : [];
  renderChat();
  const view = $("view");
  view.style.height = "";
  view.querySelector(".last")?.classList.remove("last");
  const wrap = assistantEl(); wrap.classList.add("last");
  view.appendChild(wrap);
  const m = { role: "assistant", content: "", reasoning: "", steps: [], ...(modelName ? { model: modelName } : {}) };
  fillAssistant(wrap, m, true);
  scrollDown(true);

  S.generationPhase = prefs.think && (!selectedConnection() || selectedConnection().thinking !== false) ? "Thinking it through…" : "Working on it…";
  const ctrl = S.controller = new AbortController(); updateComposer();
  S.liveContext = null;
  S.livePlan = { session, plan: null }; renderChatPlan();
  let retryRequested = false;
  const retry = document.createElement("button");
  retry.className = "icon-btn retry-reply";
  retry.title = "No text for 30 seconds. Retry reply";
  retry.setAttribute("aria-label", "Retry reply");
  retry.innerHTML = icon("redo"); retry.hidden = true;
  wrap.appendChild(retry);
  retry.onclick = () => { retryRequested = true; retry.disabled = true; stopReply(); };
  const stall = watchReplySilence(() => {
    if (S.controller === ctrl && !ctrl.signal.aborted) retry.hidden = false;
  }, () => { retry.hidden = true; });
  let pending = false;
  const refresh = () => { if (!pending) { pending = true; requestAnimationFrame(() => { pending = false; fillAssistant(wrap, m, true); preview(); scrollDown(); }); } };
  const preview = () => { if (S.controller === ctrl && !ctrl.signal.aborted && session === S.chatSession && S.view === "chat") autoPreviewReply(m.content); };
  let chatId = resumeId || S.chatId;
  S.liveChatId = privateMode ? null : chatId;
  let accepted = false;
  try {
    const res = resumeId ? await fetch(`/api/chats/${resumeId}/live`, { signal: ctrl.signal }) : await fetch(privateMode ? "/api/incognito/chat" : "/api/chat", {
      method: "POST", signal: ctrl.signal, headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ ...(!privateMode ? body : {}), web: prefs.web, think: prefs.think, reasoning_level: prefs.reasoning_level, mcp: prefs.mcp && !privateMode, connection_id: connectionId, model: modelName, ...(privateMode ? { incognito: true, incognito_personalization: S.incognitoPersonalization, chat_id: null, incognito_history: privateHistory } : {}) }),
    });
    if (res.status === 401) { showAuth(false); throw new Error("Please log in again"); }
    if (resumeId && res.status === 404) throw Object.assign(new Error("finished"), { name: "AbortError" });
    if (!res.ok) throw new Error((await res.json().catch(() => ({}))).detail || `Error ${res.status}`);
    accepted = true;
    const reader = res.body.getReader(), dec = new TextDecoder();
    let buf = "";
    while (true) {
      const { value, done } = await reader.read();
      if (done) break;
      buf += dec.decode(value, { stream: true });
      const parts = buf.split("\n\n"); buf = parts.pop();
      for (const p of parts) {
        if (!p.startsWith("data:")) continue;
        const ev = JSON.parse(p.slice(5));
        if (ev.t === "chat" && !privateMode) {
          chatId = ev.id; S.liveChatId = ev.id;
          if (!S.chatId) {
            S.chatId = ev.id; S.chat.id = ev.id;
            history.replaceState(null, "", "#c/" + ev.id);
            S.chats.unshift({ id: ev.id, title: ev.title, updated: Date.now() / 1000 }); renderSidebar();
          }
        } else if (ev.t === "snapshot") {
          Object.assign(m, ev.v);
          if (ev.v.plan) { S.livePlan = { session, plan: ev.v.plan }; renderChatPlan(); }
          if (ev.v.context) { S.liveContext = { session, v: ev.v.context }; renderContext(); }
          const waiting = (m.steps || []).some(st => st.type === "question" && st.status === "waiting");
          setGenerationPhase(waiting ? "Waiting for your answer…" : m.content ? "Writing a reply…" : m.steps?.length ? "Working with tools…" : m.reasoning ? "Thinking it through…" : "Working on it…");
        } else if (ev.t === "content") { setGenerationPhase("Writing a reply…"); m.content += ev.d; if (ev.d) stall.text(); }
        else if (ev.t === "content_set") { m.content = ev.v; if (ev.v) stall.text(); }
        else if (ev.t === "reasoning") { m.reasoning += ev.d; if (ev.d) stall.text(); setGenerationPhase("Thinking it through…"); }
        else if (ev.t === "steps") {
          m.steps = ev.v;
          if (m.steps.some(st => st.type === "question" && st.status === "waiting")) { stall.stop(); setGenerationPhase("Waiting for your answer…"); }
          else { stall.text(); setGenerationPhase("Working with tools…"); }
        }
        else if (ev.t === "plan") { m.plan = ev.v; S.livePlan = { session, plan: ev.v }; if (session === S.chatSession) renderChatPlan(); }
        else if (ev.t === "model") m.model = ev.v;
        else if (ev.t === "context") { if (session === S.chatSession) { S.liveContext = { session, v: ev.v }; renderContext(); } }
        // Model still loading; no "retry" yet.
        else if (ev.t === "loading") { stall.stop(); setGenerationPhase(`Loading ${String(ev.model || "model").split("/").pop()}…`); }
        else if (ev.t === "loaded") { stall.text(); setGenerationPhase(prefs.think ? "Thinking it through…" : "Working on it…"); }
        else if (ev.t === "done") Object.assign(m, ev.message);
        else if (ev.t === "error") { if (connectionId) S.apiFailed = true; m.error = ev.error; }
      }
      refresh();
    }
  } catch (err) {
    if (err.name !== "AbortError") { if (connectionId) S.apiFailed = true; m.error = err.message; }
  }
  stall.stop(); retry.remove();
  preview();
  if (S.controller === ctrl) S.liveChatId = null;
  if (!accepted && (body.images?.length || body.documents?.length) && !retryRequested && session === S.chatSession) {
    S.images = body.images || []; S.documents = body.documents || []; $("input").value = body.content || "";
    renderAttachments(); autosize();
    toast("Message was not sent. Your attachments are ready to retry.");
  }
  if (S.controller === ctrl) S.controller = null;
  if (S.livePlan?.session === session) S.livePlan = null;
  if (S.liveContext?.session === session) { if (m.context) S.liveContext.v = m.context; }
  updateComposer();
  if (privateMode && S.incognito && session === S.chatSession && S.view === "chat") {
    m.content ||= ctrl.signal.aborted ? "Stopped." : "No reply received.";
    S.chat.messages.push(m); renderChat();
  } else if (!privateMode && session === S.chatSession && chatId && S.view === "chat" && S.chatId === chatId) {
    await new Promise(r => setTimeout(r, 150));   // let the server save the stopped reply
    S.chat = await api(`/api/chats/${chatId}`).catch(() => S.chat);
    renderChat();
  }
  loadChats().catch(() => {});
  if (retryRequested && session === S.chatSession && S.view === "chat" && S.chatId === chatId) {
    if (privateMode || chatId) { await new Promise(r => setTimeout(r, 300)); retryReply(); }
    else streamReply(body, () => {});
  }
}

// ---- GPU time, energy and cost (local models), and how much of each prompt the server had cached
function fmtDuration(s) {
  if (s < 60) return `${Math.round(s)} s`;
  if (s < 3600) return `${Math.round(s / 60)} min`;
  return `${(s / 3600).toFixed(s < 36000 ? 1 : 0)} h`;
}
function fmtEnergy(wh) { return wh >= 1000 ? `${(wh / 1000).toFixed(wh >= 1e4 ? 1 : 2)} kWh` : `${wh >= 10 ? Math.round(wh) : wh.toFixed(1)} Wh`; }
function fmtMoney(v, cur) { return v > 0 && v < 0.01 ? `<${cur}0.01` : `${cur}${v < 10 ? v.toFixed(2) : Math.round(v).toLocaleString()}`; }

function usagePowerHtml(p, pw, nf) {
  if (!p) return "";
  const st = p.settings, cur = st.currency || "$";
  const devName = id => (p.devices.find(d => d.id === id) || {}).name || "a paired computer";
  const where = !p.source ? null : p.source === "fixed" ? `a fixed ${nf(st.watts)} W` : p.source === "host" ? "this server's GPU" : `${devName(Number(p.source.split(":")[1]))}'s GPU`;
  const now = p.reading && p.reading.watts != null ? ` · ${Math.round(p.reading.watts)} W now` : "";
  const status = where ? `Measuring ${esc(where)}${now}` : st.source === "off" ? "Not measuring power" : "Can't read a GPU's power yet: pick where your models run below";
  const cost = st.price_kwh != null ? pw.wh / 1000 * st.price_kwh : null;
  const cloud = (pw.localIn * (st.cloud_input || 0) + pw.localOut * (st.cloud_output || 0)) / 1e6;
  const cachePct = pw.prompt ? Math.round(pw.cached / pw.prompt * 100) : null;
  const opt = (v, label) => `<option value="${v}" ${st.source === v ? "selected" : ""}>${label}</option>`;
  return `<section class="usage-section usage-power"><div class="usage-section-head"><div><h2>Power & cost</h2><p class="sub">${status}. Local models only.</p></div></div>
    <div class="usage-cards power-cards">
      <div><span>GPU time</span><strong>${fmtDuration(pw.seconds)}</strong><small>${pw.warmups ? `Includes ${nf(pw.warmups)} cache warm-up${pw.warmups === 1 ? "" : "s"}` : "Answering on your own hardware"}</small></div>
      <div><span>Energy</span><strong>${pw.metered ? fmtEnergy(pw.wh) : "–"}</strong><small>${pw.metered ? `${nf(pw.metered)} metered request${pw.metered === 1 ? "" : "s"}` : "Nothing metered yet"}</small></div>
      <div><span>Electricity</span><strong>${cost != null ? fmtMoney(cost, esc(cur)) : "–"}</strong><small>${cost != null ? `At ${esc(cur)}${st.price_kwh}/kWh` : "Set your price per kWh below"}</small></div>
      <div><span>Same tokens on a cloud API</span><strong>${fmtMoney(cloud, esc(cur))}</strong><small>At ${esc(cur)}${st.cloud_input} in / ${esc(cur)}${st.cloud_output} out per 1M</small></div>
      <div><span>Prompt cache</span><strong>${cachePct != null ? cachePct + "%" : "–"}</strong><small>${cachePct != null ? `${nf(pw.cached)} of ${nf(pw.prompt)} prompt tokens reused` : "Your server doesn't report it"}</small></div>
    </div>
    <details class="power-settings"><summary>Measuring & prices</summary>
      <div class="power-form">
        <label>Where your models run<select class="field" id="pwSource">${opt("auto", "Automatic")}${opt("host", "This server's GPU" + (p.host ? "" : " (none found)"))}${opt("device", "A paired computer")}${opt("fixed", "A fixed number of watts")}${opt("off", "Don't measure")}</select></label>
        <label id="pwDeviceRow" ${st.source === "device" ? "" : "hidden"}>Computer<select class="field" id="pwDevice">${p.devices.map(d => `<option value="${d.id}" ${d.id === st.device ? "selected" : ""}>${esc(d.name)}</option>`).join("") || '<option value="">No paired computers</option>'}</select></label>
        <label id="pwWattsRow" ${st.source === "fixed" ? "" : "hidden"}>Watts while answering<input class="field" id="pwWatts" type="number" min="1" max="10000" step="1" value="${st.watts ?? ""}" placeholder="e.g. 250"></label>
        <label>Electricity per kWh<span class="power-money"><input class="field" id="pwCurrency" value="${esc(cur)}" maxlength="4" aria-label="Currency symbol"><input class="field" id="pwPrice" type="number" min="0" max="100" step="0.01" value="${st.price_kwh ?? ""}" placeholder="e.g. 0.15"></span></label>
        <label>Cloud price per 1M input tokens<input class="field" id="pwCloudIn" type="number" min="0" max="1000" step="0.01" value="${st.cloud_input ?? ""}"></label>
        <label>Cloud price per 1M output tokens<input class="field" id="pwCloudOut" type="number" min="0" max="1000" step="0.01" value="${st.cloud_output ?? ""}"></label>
      </div>
      <p class="sub">Automatic reads the computer chosen under GPU sharing, or else this server's own GPU. A paired computer needs encore agent 1.2 or newer. Energy is the whole GPU's draw while it answers, shared between replies that run at once.</p>
      <div class="power-actions"><span id="pwMsg" class="sub" role="status"></span><button class="btn primary" id="pwSave">Save</button></div>
    </details></section>`;
}

function wireUsagePower(p) {
  if (!p || !$("pwSave")) return;
  $("pwSource").onchange = () => {
    $("pwDeviceRow").hidden = $("pwSource").value !== "device";
    $("pwWattsRow").hidden = $("pwSource").value !== "fixed";
  };
  const num = id => $(id).value.trim() === "" ? null : Number($(id).value);
  $("pwSave").onclick = async () => {
    const power = { source: $("pwSource").value, device: $("pwSource").value === "device" && $("pwDevice").value ? Number($("pwDevice").value) : null,
      watts: num("pwWatts"), price_kwh: num("pwPrice"), currency: $("pwCurrency").value.trim() || "$",
      cloud_input: num("pwCloudIn"), cloud_output: num("pwCloudOut") };
    $("pwSave").disabled = true; $("pwMsg").textContent = "";
    try {
      S.settings = await api("/api/settings", { method: "PUT", body: { power } });
      showUsage();
    } catch (e) { $("pwMsg").textContent = e.message; $("pwSave").disabled = false; }
  };
}

let usageRange = 30;
async function showUsage() {
  setView("usage");
  const view = $("view"); view.style.height = "";
  view.innerHTML = '<div class="usage-loading"><span class="empty-kaomoji" aria-hidden="true">(=･ω･=)</span><p>Loading usage…</p></div>';
  try {
    const data = await api("/api/usage");
    if (S.view !== "usage") return;
    const draw = () => {
      const { totals } = data, nf = n => Number(n || 0).toLocaleString();
      const dayKey = d => { const p = zonedParts(d); return `${p.year}-${p.month}-${p.day}`; };
      const days = Array.from({ length: usageRange }, (_, i) => {
        const date = new Date(Date.now() - (usageRange - 1 - i) * 864e5);
        return { key: dayKey(date), date, label: date.toLocaleDateString(undefined, { month: "short", day: "numeric", timeZone: userTz() }), input: 0, output: 0 };
      });
      const byDay = new Map(days.map(d => [d.key, d])), hours = Array(24).fill(0), kinds = {}, models = {};
      let input = 0, output = 0, requests = 0;
      const pw = { seconds: 0, wh: 0, metered: 0, localIn: 0, localOut: 0, prompt: 0, cached: 0, reported: 0, warmups: 0 };
      for (const e of data.events) {
        const date = new Date(e.created * 1000), day = byDay.get(dayKey(date));
        if (!day) continue;
        if (e.local) {
          pw.seconds += e.seconds || 0; pw.localIn += e.prompt_tokens; pw.localOut += e.completion_tokens;
          if (e.energy_wh != null) { pw.wh += e.energy_wh; pw.metered++; }
          day.wh = (day.wh || 0) + (e.energy_wh || 0);
        }
        if (e.cached_tokens != null) { pw.prompt += e.prompt_tokens; pw.cached += e.cached_tokens; pw.reported++; }
        if (e.kind === "warmup") { pw.warmups++; continue; }     // GPU time and energy only: the reply counts its tokens
        day.input += e.prompt_tokens; day.output += e.completion_tokens;
        input += e.prompt_tokens; output += e.completion_tokens; requests++;
        hours[zonedParts(date).hour] += e.prompt_tokens + e.completion_tokens;
        const k = kinds[e.kind] ||= { input: 0, output: 0, requests: 0 };
        k.input += e.prompt_tokens; k.output += e.completion_tokens; k.requests++;
        const m = models[e.model || ""] ||= { input: 0, output: 0, requests: 0, kinds: {} };
        m.input += e.prompt_tokens; m.output += e.completion_tokens; m.requests++;
        m.kinds[e.kind] = (m.kinds[e.kind] || 0) + e.prompt_tokens + e.completion_tokens;
      }
      const total = input + output, max = Math.max(1, ...days.map(d => d.input + d.output)), maxHour = Math.max(1, ...hours);
      const activeDays = days.filter(d => d.input + d.output > 0).length;
      const peak = hours.indexOf(Math.max(...hours));
      const activity = Object.entries(kinds).sort((a,b) => b[1].input+b[1].output-a[1].input-a[1].output);
      const names = { chat:"Chats", task:"Tasks", title:"Chat titles", suggestions:"Suggestions", memory:"Memories", incognito:"Incognito", code:"Code" };
      const perModel = Object.entries(models).sort((a,b) => (!a[0]) - (!b[0]) || b[1].input+b[1].output-a[1].input-a[1].output);
      const modelLabel = id => id ? id.split("/").pop() : "Not recorded";
      const modelRows = perModel.map(([id,n]) => {
        const share = (n.input+n.output)/Math.max(1,total)*100;
        const top = Object.entries(n.kinds).sort((a,b) => b[1]-a[1]).slice(0,3).map(([k]) => names[k]||k).join(", ");
        return `<div class="usage-activity"><div><span title="${esc(id || "Usage from before models were recorded")}">${esc(modelLabel(id))}</span><strong>${nf(n.input+n.output)} <small>${Math.round(share)}%</small></strong></div><div class="usage-track"><i style="width:${share}%"></i></div><small>${nf(n.requests)} request${n.requests===1?"":"s"} · ${nf(n.input)} in / ${nf(n.output)} out${top ? ` · ${esc(top)}` : ""}</small></div>`;
      }).join("");
      const bars = days.map(d => `<div class="usage-stack" tabindex="0" title="${esc(d.label)} · Input ${nf(d.input)} · Output ${nf(d.output)}" aria-label="${esc(d.label)}: ${nf(d.input)} input, ${nf(d.output)} output tokens"><i class="bar-output" style="height:${d.output/max*100}%"></i><i class="bar-input" style="height:${d.input/max*100}%"></i></div>`).join("");
      const powerHtml = usagePowerHtml(data.power, pw, nf);
      view.innerHTML = `<div class="usage-page"><div class="usage-heading"><div><h1>Usage</h1></div><button class="icon-btn usage-refresh" id="refreshUsage" title="Refresh usage" aria-label="Refresh usage">${icon("redo")}</button></div>
        <div class="usage-toolbar"><div class="seg" aria-label="Usage period"><button id="usage7" class="${usageRange===7?"on":""}" aria-pressed="${usageRange===7}">7 days</button><button id="usage30" class="${usageRange===30?"on":""}" aria-pressed="${usageRange===30}">30 days</button></div><span>${nf(totals.input_tokens+totals.output_tokens)} lifetime tokens</span></div>
        <div class="usage-cards"><div class="usage-hero"><span>Total tokens</span><strong>${nf(total)}</strong><small>Over the last ${usageRange} days</small></div><div><span><i class="legend-dot input"></i>Input tokens</span><strong>${nf(input)}</strong><small>Prompts & conversation context</small></div><div><span><i class="legend-dot output"></i>Output tokens</span><strong>${nf(output)}</strong><small>Replies & reasoning</small></div><div><span>Model requests</span><strong>${nf(requests)}</strong><small>${nf(activeDays)} active day${activeDays===1?"":"s"}</small></div></div>
        ${powerHtml}
        ${!requests ? '<div class="usage-zero"><span class="kaomoji" aria-hidden="true">(=^･ω･^=)</span><div><strong>No usage yet</strong></div></div>' : ""}
        <section class="usage-section"><div class="usage-section-head"><div><h2>Token activity</h2></div><div class="usage-legend"><span><i class="legend-dot input"></i>Input</span><span><i class="legend-dot output"></i>Output</span></div></div><div class="usage-chart"><div class="chart-scale"><span>${nf(max===1?0:max)}</span><span>${nf(Math.round((max===1?0:max)/2))}</span><span>0</span></div><div class="usage-bars">${bars}</div></div><div class="usage-axis"><span>${esc(days[0].label)}</span><span>${esc(days[Math.floor(days.length/2)].label)}</span><span>${esc(days.at(-1).label)}</span></div></section>
        <div class="usage-bottom"><section class="usage-section"><div class="usage-section-head"><div><h2>When you use encore</h2></div></div><div class="usage-bars hourly">${hours.map((n,h)=>`<div tabindex="0" title="${esc(fmtClock(`${h}:00`))} · ${nf(n)} tokens" aria-label="${esc(fmtClock(`${h}:00`))}: ${nf(n)} tokens"><i style="height:${n/maxHour*100}%"></i></div>`).join("")}</div><div class="usage-axis"><span>${esc(fmtClock("00:00"))}</span><span>${esc(fmtClock("12:00"))}</span><span>${esc(fmtClock("23:00"))}</span></div><p class="usage-footnote">${esc(userTz() || deviceTz())}</p></section>
        <section class="usage-section"><div class="usage-section-head"><div><h2>Where tokens go</h2></div></div><div class="usage-activities">${activity.map(([kind,n])=>`<div class="usage-activity"><div><span>${esc(names[kind]||kind)}</span><strong>${nf(n.input+n.output)} <small>${Math.round((n.input+n.output)/Math.max(1,total)*100)}%</small></strong></div><div class="usage-track"><i style="width:${(n.input+n.output)/Math.max(1,total)*100}%"></i></div><small>${nf(n.requests)} requests · ${nf(n.input)} in / ${nf(n.output)} out</small></div>`).join("") || '<p class="sub">No activity in this period.</p>'}</div></section></div>
        <section class="usage-section"><div class="usage-section-head"><div><h2>By model</h2></div></div><div class="usage-activities usage-models">${modelRows || '<p class="sub">No activity in this period.</p>'}</div></section>
        </div>`;
      $("refreshUsage").onclick = showUsage;
      wireUsagePower(data.power);
      $("usage7").onclick = () => { usageRange=7; draw(); };
      $("usage30").onclick = () => { usageRange=30; draw(); };
    };
    draw();
  } catch (e) { if (S.view === "usage") view.textContent = e.message; }
}

// =====================================================================
//  Tasks
// =====================================================================
const STATUS = { queued: "Queued", running: "Running", done: "Done", error: "Failed", cancelled: "Cancelled" };
const stPill = (st) => `<span class="st ${st}">${st === "running" ? '<span class="spin"></span>' : ""}${STATUS[st] || st}</span>`;
let taskPoll = null;

async function showTasks() {
  setView("tasks");
  clearTimeout(taskPoll);
  const view = $("view"); view.style.height = "";
  view.innerHTML = `<div class="page-head"><h1>Tasks</h1><div class="row">
      <button class="btn ghost sm" id="newReminderBtn">New reminder</button>
      <button class="btn ghost sm" id="newSchedBtn">New schedule</button>
      <button class="btn sm" id="newTaskBtn">${S.showTaskForm ? "Close" : "New task"}</button></div></div>

    <div id="taskForm"></div><div id="schedForm"></div><div id="reminderForm" hidden></div>
    <div id="taskList"></div>
    <section class="reminder-section"><h2>Reminders</h2><div id="reminderList"></div></section>`;
  $("newTaskBtn").onclick = () => { S.showTaskForm = !S.showTaskForm; if (S.showTaskForm) S.schedEditing = null; showTasks(); };
  $("newSchedBtn").onclick = () => { S.schedEditing = S.schedEditing === "new" ? null : "new"; if (S.schedEditing) S.showTaskForm = false; showTasks(); };
  $("newReminderBtn").onclick = renderReminderForm;
  if (S.showTaskForm) renderTaskForm($("taskForm"));
  await refreshTaskList();
  renderSchedForm();
  refreshReminders();
}

function optionToggles(o) {
  if (!("connection_id" in o)) { o.connection_id = S.connectionId; o.model = currentModel(); }
  o.reasoning_level ??= o.think ? "high" : "off";
  o.think = o.reasoning_level !== "off";
  const index = REASONING_LEVELS.indexOf(o.reasoning_level);
  return `<button type="button" class="toggle ${o.web ? "on" : ""}" data-o="web">${icon("globe")}Search</button>
    <button type="button" class="toggle ${o.mcp ? "on" : ""}" data-o="mcp">${icon("plug")}Apps</button>
    <select class="field form-model-select" data-model-connection aria-label="Model">${modelSelectOptions(o)}</select>
    <label class="form-reasoning"><span>Reasoning <output data-reasoning-name>${REASONING_NAMES[index]}</output></span><input data-reasoning type="range" min="0" max="3" step="1" value="${index}" aria-label="Reasoning level" aria-valuetext="${REASONING_NAMES[index]}"></label>`;
}
function connectionRemoved(id) { return id != null && S.connections.length > 0 && !S.connections.some(c => c.id === id); }
// <option>s grouped by connection, a pool once; values are "local" or JSON [connectionId, model].
function modelSelectOptions(o) {
  const picked = S.connections.find(c => c.id === o.connection_id);
  // Without this, the browser would show the first model as if it were the saved one.
  const removed = connectionRemoved(o.connection_id) ? `<option value="removed" selected disabled>Removed · pick a model</option>` : "";
  return removed + (localAvailable() || o.connection_id == null ? `<option value="local" ${o.connection_id == null ? "selected" : ""}>${localAvailable() ? "Qwen4 (local)" : "Choose a model"}</option>` : "") + pickerConnections().map(first => {
    // A pooled pick stays under its pool's group, whichever member was saved.
    const c = picked && poolKey(picked) === poolKey(first) ? picked : first;
    const members = poolMembers(c);
    const label = members.length > 1 ? `${poolLabel(c)} (pool of ${members.length})` : poolLabel(c);
    return `<optgroup label="${esc(label)}">${modelsFor(c, c.id === o.connection_id ? o.model : null).map(model => {
      const n = members.length > 1 ? serversWith(c, model) : 0;
      return `<option value="${esc(JSON.stringify([c.id, model]))}" ${n ? `title="${esc(poolModelTip(c, model))}"` : ""} ${c.id === o.connection_id && model === o.model ? "selected" : ""}>${esc(model)}${n ? ` · on ${n} of ${members.length}` : ""}</option>`;
    }).join("")}</optgroup>`;
  }).join("");
}
function wireToggles(root, o) {
  const model = root.querySelector("[data-model-connection]");
  if (model) {
    model.onchange = () => {
      if (model.value === "local") { o.connection_id = null; o.model = null; }
      else [o.connection_id, o.model] = JSON.parse(model.value);
      syncReasoning();
    };
    ensureConnectionModels().then(() => {
      const picked = S.connections.find(c => c.id === o.connection_id);
      if (picked && !o.model) o.model = modelsFor(picked)[0] || null;
      if (model.isConnected) model.innerHTML = modelSelectOptions(o);
    });
  }
  root.querySelectorAll("[data-o]").forEach(b => b.onclick = () => { o[b.dataset.o] = !o[b.dataset.o]; b.classList.toggle("on", o[b.dataset.o]); });
  const slider = root.querySelector("[data-reasoning]"), levelSelect = root.querySelector("[data-reasoning-select]");
  function syncReasoning() {
    const connection = S.connections.find(c => c.id === o.connection_id);
    if (levelSelect) {
      // "Provider default": encore sends no thinking switch, so the server decides (llama.cpp: its --reasoning flag).
      const fixed = !!connection && connection.thinking === false;
      levelSelect.disabled = fixed;
      levelSelect.closest("label").title = fixed ? `Thinking is set by the server for ${connection.name}. To control it here, set Reasoning controls on this connection in Settings → Models.` : "Thinking";
      levelSelect.options[0].textContent = fixed ? "Default" : "Off";
      if (fixed) levelSelect.value = "off"; else levelSelect.value = o.reasoning_level || "off";
    }
    if (!slider) return;
    slider.disabled = !!connection && connection.thinking === false;
    root.querySelector("[data-reasoning-name]").textContent = slider.disabled ? "Provider default" : REASONING_NAMES[Number(slider.value)];
  }
  syncReasoning();
  if (levelSelect) levelSelect.onchange = () => { o.reasoning_level = levelSelect.value; o.think = o.reasoning_level !== "off"; };
  if (slider) slider.oninput = () => {
    const index = Number(slider.value);
    o.reasoning_level = REASONING_LEVELS[index]; o.think = index > 0;
    slider.setAttribute("aria-valuetext", REASONING_NAMES[index]);
    root.querySelector("[data-reasoning-name]").textContent = REASONING_NAMES[index];
  };
}

function renderTaskForm(el) {
  const o = defaultComposerOptions();
  el.innerHTML = `<div class="card"><div class="form-grid">
    <textarea class="field" id="tfPrompt" placeholder="e.g. Research the top 5 open-source note-taking apps, compare features and pricing, and recommend one for a student."></textarea>
    <div class="comp-row">${optionToggles(o)}<button class="btn sm" id="tfRun" style="margin-left:auto">${icon("play")} Start task</button></div>
    <div class="err" id="tfErr"></div></div></div>`;
  wireToggles(el, o);
  $("tfPrompt").focus();
  $("tfRun").onclick = async () => {
    const prompt = $("tfPrompt").value.trim(); if (!prompt) return;
    try {
      const { id } = await api("/api/tasks", { body: { prompt, ...o } });
      S.showTaskForm = false; askNotify(); go("#task/" + id);
    } catch (e) { $("tfErr").textContent = e.message; }
  };
}

async function refreshTaskList() {
  if (S.view !== "tasks") return;
  const list = await api("/api/tasks").catch(() => null);
  if (!list || S.view !== "tasks") return;
  S.tasks = list;
  const el = $("taskList");
  el.innerHTML = list.length ? list.map(t => t.kind ? recurringCard(t) : runCard(t)).join("") : `<div class="empty-note">No tasks yet.</div>`;
  el.querySelectorAll("[data-a]").forEach(b => b.onclick = async ev => {
    ev.stopPropagation();
    const t = list.find(x => x.id == b.closest(".card").dataset.id);
    if (!t) return;
    try {
      if (b.dataset.a === "toggle") { await api(`/api/tasks/${t.id}`, { method: "PUT", body: taskBody(t, { enabled: !t.enabled }) }); refreshTaskList(); }
      if (b.dataset.a === "run") { const r = await api(`/api/tasks/${t.id}/run`, { body: {} }); toast("Started — click to view", () => go("#task/" + r.id)); refreshTaskList(); }
      if (b.dataset.a === "edit") { S.schedEditing = t.id; S.showTaskForm = false; showTasks(); }
      if (b.dataset.a === "del" && await confirmAction(`Delete "${t.title}"?`)) { await api(`/api/tasks/${t.id}`, { method: "DELETE" }); refreshTaskList(); }
    } catch (e) { toast(e.message); }
  });
  el.querySelectorAll(".card.click").forEach(c => c.onclick = () => go("#task/" + c.dataset.id));
  el.querySelectorAll(".meta svg.i").forEach(s => { s.style.width = s.style.height = "13px"; s.style.verticalAlign = "-2px"; });
  if (list.some(t => t.status === "running" || t.status === "queued")) taskPoll = setTimeout(refreshTaskList, 3000);
}

function recurringCard(t) {
  return `<div class="card" data-id="${t.id}"><div class="row">
    <button class="switch ${t.enabled ? "on" : ""}" data-a="toggle" title="${t.enabled ? "Pause" : "Resume"}"></button>
    <div class="grow"><div class="ttl">${esc(t.title)}</div>
      <div class="meta">${esc(describeSchedule(t))}${t.enabled && t.next_run ? ` · next ${fmtTime(t.next_run)}` : t.enabled ? "" : " · paused"}${t.last_run ? ` · last run ${ago(t.last_run)}` : ""}${connectionRemoved(t.options?.connection_id) ? " · its model was removed, so it uses your default" : ""}${t.options?.notify === "changes" ? " · notifies when something's new" : t.options?.notify === "never" ? " · never notifies" : ""}</div></div>
    <button class="icon-btn" data-a="run" title="Run now">${icon("play")}</button>
    <button class="icon-btn" data-a="edit" title="Edit">${icon("edit")}</button>
    <button class="icon-btn" data-a="del" title="Delete">${icon("trash")}</button>
  </div></div>`;
}

function runCard(t) {
  return `<div class="card click" data-id="${t.id}"><div class="row">
    ${!t.seen && (t.status === "done" || t.status === "error") ? '<span class="newdot" title="New"></span>' : ""}
    <div class="grow"><div class="ttl">${esc(t.title)}</div>
      <div class="meta">${t.status === "running" ? `running for ${dur(t.started)}${t.progress ? ` · ${t.progress} step${t.progress > 1 ? "s" : ""}` : ""}` :
        t.status === "queued" ? `queued ${ago(t.created)}` : `${ago(t.finished || t.created)}${t.started && t.finished ? ` · took ${dur(t.started, t.finished)}` : ""}${t.status === "done" && t.summary ? ` · ${esc(t.summary)}` : ""}`}</div></div>
    ${t.waiting ? `<span class="st waiting">Needs approval</span>` : t.status === "done" && t.quiet ? `<span class="st">Nothing new</span>` : stPill(t.status)}</div></div>`;
}

// The full NewTask body for an existing recurring task, so a pause/resume or edit resends everything.
function taskBody(t, overrides = {}) {
  const o = t.options || {};
  return { title: t.title, prompt: t.prompt, kind: t.kind, spec: t.spec || {},
    web: o.web ?? true, think: o.think ?? false, reasoning_level: o.reasoning_level ?? null, mcp: o.mcp ?? true,
    connection_id: o.connection_id ?? null, model: o.model ?? null, remember: !!o.remember, notify: o.notify || "always",
    enabled: !!t.enabled, ...overrides };
}

async function showTask(id) {
  setView("task");
  clearTimeout(taskPoll);
  S.taskId = id;
  const view = $("view"); view.style.height = "";
  view.innerHTML = `<div class="page-head"><a href="#tasks" class="btn ghost sm">← All tasks</a><span id="tkStatus"></span></div>
    <h1 id="tkTitle" style="font-size:22px;margin:14px 0 2px"></h1><div class="meta" id="tkMeta"></div>
    <div class="task-bar" id="tkBar"></div><div id="tkBody"></div>`;
  let wrap = null;
  const tick = async () => {
    if (S.view !== "task" || S.taskId !== id) return;
    let t;
    try { t = await api(`/api/tasks/${id}`); } catch (e) { $("tkBody").innerHTML = `<div class="empty-note">${esc(e.message)}</div>`; return; }
    if (S.view !== "task" || S.taskId !== id) return;
    const active = t.status === "running" || t.status === "queued";
    $("tkStatus").innerHTML = stPill(t.status);
    $("tkTitle").textContent = t.title;
    $("tkMeta").textContent = `Started ${fmtTime(t.created)}` + (t.started ? ` · ${active ? "running for" : "took"} ${dur(t.started, t.finished)}` : "")
      + (t.status !== "done" ? "" : (t.quiet ? " · Nothing new, so you weren't notified" : "") + (t.summary ? ` · ${t.summary}` : ""));
    const bar = $("tkBar");
    if (bar.dataset.st !== t.status) {
      bar.dataset.st = t.status;
      bar.innerHTML = (active ? `<button class="btn danger sm" data-a="cancel">Stop task</button>` : "") +
        (!active && t.result ? `<button class="btn ghost sm" data-a="chat">${icon("chat")} Continue in chat</button>` : "") +
        (!active ? `<button class="btn ghost sm" data-a="rerun">${icon("redo")} Run again</button>` : "") +
        `<button class="btn ghost sm" data-a="delete">${icon("trash")} Delete</button>`;
      bar.querySelectorAll("svg.i").forEach(s => { s.style.width = s.style.height = "15px"; s.style.verticalAlign = "-3px"; });
      bar.querySelectorAll("[data-a]").forEach(b => b.onclick = async () => {
        const a = b.dataset.a;
        try {
          if (a === "cancel") { await api(`/api/tasks/${id}/cancel`, { body: {} }); tick(); }
          if (a === "rerun") { const r = await api(`/api/tasks/${id}/rerun`, { body: {} }); go("#task/" + r.id); }
          if (a === "chat") { const r = await api(`/api/tasks/${id}/to-chat`, { body: {} }); await loadChats(); go("#c/" + r.id); }
          if (a === "delete" && await confirmAction("Delete this task?")) { await api(`/api/tasks/${id}`, { method: "DELETE" }); go("#tasks"); }
        } catch (e) { toast(e.message); }
      });
    }
    const body = $("tkBody");
    if (!wrap) {
      body.innerHTML = "";
      body.appendChild(userEl(t.prompt));
      wrap = assistantEl(); body.appendChild(wrap);
      body.insertAdjacentHTML("beforeend", `<div id="tkErr"></div>`);
    }
    const m = { content: t.result || "", reasoning: t.reasoning || "", steps: t.steps || [], stats: t.stats, model: t.options?.model || undefined };
    if (t.status === "queued") wrap.querySelector(".content").innerHTML = `<span class="meta">Waiting in line — another task is running…</span>`;
    else fillAssistant(wrap, m, active, { taskMode: true });
    $("tkErr").innerHTML = t.error ? `<div class="reply-error" role="alert">${icon("alert")}<span>${esc(t.error)}</span></div>` :
      t.status === "cancelled" && !t.result ? `<div class="empty-note">This task was stopped.</div>` : "";
    if (!active && !t.seen) { api(`/api/tasks/${id}/seen`, { body: {} }).then(health).catch(() => {}); }
    if (active) taskPoll = setTimeout(tick, 1500);
  };
  await tick();
}

// =====================================================================
//  Schedules
// =====================================================================
const DAYS = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"];
function describeSchedule(s) {
  const sp = s.spec;
  if (s.kind === "once") {
    const [d, t = "00:00"] = String(sp.at).split("T"), [y, mo, day] = d.split("-").map(Number), [h, mi] = t.split(":").map(Number);
    return `Once, on ${new Date(Date.UTC(y, mo - 1, day, h, mi)).toLocaleString(undefined, { dateStyle: "medium", timeStyle: "short", ...hourOptions(), timeZone: "UTC" })}`;
  }
  if (s.kind === "interval") {
    const m = +sp.minutes;
    return m % 1440 === 0 ? `Every ${m / 1440 === 1 ? "day" : m / 1440 + " days"}` : m % 60 === 0 ? `Every ${m / 60 === 1 ? "hour" : m / 60 + " hours"}` : `Every ${m} minutes`;
  }
  if (s.kind === "daily") return `Every day at ${fmtClock(sp.time)}`;
  const d = (sp.days || []).slice().sort();
  if (d.join() === "0,1,2,3,4") return `Weekdays at ${fmtClock(sp.time)}`;
  if (d.join() === "5,6") return `Weekends at ${fmtClock(sp.time)}`;
  return `Every ${d.map(i => DAYS[i]).join(", ")} at ${fmtClock(sp.time)}`;
}

function renderReminderForm() {
  const panel = $("reminderForm"); panel.hidden = !panel.hidden;
  if (panel.hidden) return;
  panel.innerHTML = `<form id="reminderCreateForm" class="card reminder-form"><label for="reminderMessage">Remind me to</label><textarea class="field" id="reminderMessage" maxlength="1000" rows="2" placeholder="Check the oven" required></textarea><div class="row" style="margin-top:12px"><select class="field" id="reminderMode" aria-label="Reminder timing"><option value="delay">After a delay</option><option value="at">At a date and time</option></select><input class="field" id="reminderDelay" type="number" min="1" step="any" value="20" aria-label="Delay"><select class="field" id="reminderUnit" aria-label="Delay unit"><option value="1">Seconds</option><option value="60" selected>Minutes</option><option value="3600">Hours</option><option value="86400">Days</option></select><input class="field" id="reminderAt" type="datetime-local" aria-label="Reminder date and local time" hidden></div><div class="row"><button class="btn sm" id="reminderSave">Set reminder</button><button class="btn ghost sm" type="button" id="reminderClose">Cancel</button></div><div class="err" id="reminderError" role="status"></div></form>`;
  $("reminderMode").onchange = () => {
    const at = $("reminderMode").value === "at";
    $("reminderDelay").hidden = $("reminderUnit").hidden = at;
    $("reminderDelay").disabled = at;
    $("reminderAt").hidden = !at; $("reminderAt").required = at;
  };
  $("reminderClose").onclick = () => { panel.hidden = true; };
  $("reminderCreateForm").onsubmit = async event => {
    event.preventDefault(); $("reminderSave").disabled = true;
    try {
      const body = { message: $("reminderMessage").value.trim() };
      if ($("reminderMode").value === "at") body.at = userTz() ? $("reminderAt").value : new Date($("reminderAt").value).toISOString();
      else body.delay_seconds = Number($("reminderDelay").value) * Number($("reminderUnit").value);
      const reminder = await api("/api/reminders", { body });
      panel.hidden = true; toast(`Reminder set for ${fmtTime(reminder.due)}`); await refreshReminders();
    } catch (err) { $("reminderError").textContent = err.message; }
    finally { const button = $("reminderSave"); if (button) button.disabled = false; }
  };
  $("reminderMessage").focus();
}
async function refreshReminders() {
  const panel = $("reminderList"); if (!panel) return;
  try {
    const list = await api("/api/reminders"); if (!panel.isConnected) return;
    panel.innerHTML = list.length ? list.map(r => `<div class="card reminder-card"><div class="row"><div class="grow"><strong>${esc(r.message)}</strong><div class="meta">${esc(fmtTime(r.due))} · ${r.status === "sent" ? "Sent to ntfy" : r.status === "sending" ? "Sending…" : r.status === "cancelled" ? "Cancelled" : r.last_error ? "Retrying delivery" : "Pending"}</div>${r.last_error && r.status === "pending" ? `<div class="err">${esc(r.last_error)}</div>` : ""}</div>${r.status === "pending" ? `<button class="icon-btn" data-cancel-reminder="${r.id}" title="Cancel reminder" aria-label="Cancel reminder">${icon("x")}</button>` : ""}</div></div>`).join("") : '<div class="empty-note">No reminders yet.</div>';
    panel.querySelectorAll("[data-cancel-reminder]").forEach(button => button.onclick = async () => {
      if (!await confirmAction("Cancel this reminder?")) return;
      try { await api(`/api/reminders/${button.dataset.cancelReminder}`, { method:"DELETE" }); await refreshReminders(); }
      catch (err) { toast(err.message); }
    });
  } catch (err) { if (panel.isConnected) panel.textContent = err.message; }
}

function renderSchedForm() {
  const el = $("schedForm"); if (!el) return;
  if (!S.schedEditing) { el.innerHTML = ""; return; }
  const ex = S.schedEditing === "new" ? null : (S.tasks || []).find(t => t.id === S.schedEditing && t.kind);
  const o = { ...defaultComposerOptions(), ...(ex?.options || {}) };
  o.remember = !!o.remember; o.notify ||= "always";
  const kind = ex?.kind || "daily", sp = ex?.spec || {};
  const days = new Set(sp.days || [0, 1, 2, 3, 4]);
  const pad = n => String(n).padStart(2, "0"), t = zonedParts(new Date(Date.now() + 864e5));
  const tomorrowAt9 = `${t.year}-${pad(t.month)}-${pad(t.day)}T09:00`;
  const iv = +(sp.minutes || 60), ivUnit = iv % 1440 === 0 ? 1440 : iv % 60 === 0 ? 60 : 1;
  el.innerHTML = `<div class="card"><div class="form-grid">
    <div><label>Name</label><input class="field" id="sfName" placeholder="Morning briefing" value="${esc(ex?.title || "")}"></div>
    <div><label>What should encore do?</label><textarea class="field" id="sfPrompt" placeholder="Search for today's top tech and world news and give me a short briefing with links.">${esc(ex?.prompt || "")}</textarea></div>
    <div class="inline">
      <div><label>Repeat</label><select class="field" id="sfKind">
        <option value="daily">Every day</option><option value="weekly">On certain days</option>
        <option value="interval">Every N minutes / hours</option><option value="once">Once</option></select></div>
      <div id="sfTimeBox"><label>Time</label><input class="field" type="time" id="sfTime" value="${esc(sp.time || "08:00")}"></div>
      <div id="sfAtBox"><label>Date & time</label><input class="field" type="datetime-local" id="sfAt" value="${esc(sp.at || tomorrowAt9)}"></div>
      <div id="sfIvBox"><label>Every</label><div class="row"><input class="field" type="number" min="1" id="sfIv" value="${iv / ivUnit}" style="width:90px">
        <select class="field" id="sfIvUnit"><option value="1">minutes</option><option value="60">hours</option><option value="1440">days</option></select></div></div>
    </div>
    <div id="sfDaysBox"><label>Days</label><div class="days" id="sfDays">${DAYS.map((d, i) => `<button type="button" data-d="${i}" class="${days.has(i) ? "on" : ""}">${d}</button>`).join("")}</div></div>
    <div id="sfRunsBox"><div class="inline">
      <div><label for="sfNotify">Notify me</label><select class="field" id="sfNotify">
        <option value="always">After every run</option><option value="changes">Only when something's new</option><option value="never">Never</option></select></div>
      <div><button type="button" class="toggle ${o.remember ? "on" : ""}" id="sfRemember" aria-pressed="${o.remember}">${icon("clock")}Compare with the last run</button></div>
    </div><div class="meta" id="sfRunsHint" style="margin-top:6px"></div></div>
    <div class="comp-row">${optionToggles(o)}
      <span style="margin-left:auto;display:flex;gap:8px"><button class="btn ghost sm" id="sfCancel">Cancel</button><button class="btn sm" id="sfSave">${ex ? "Save" : "Create schedule"}</button></span></div>
    <div class="err" id="sfErr"></div></div></div>`;
  wireToggles(el, o);
  $("sfKind").value = kind; $("sfIvUnit").value = String(ivUnit);
  const sync = () => {
    const k = $("sfKind").value;
    $("sfTimeBox").hidden = !(k === "daily" || k === "weekly"); $("sfAtBox").hidden = k !== "once";
    $("sfIvBox").hidden = k !== "interval"; $("sfDaysBox").hidden = k !== "weekly"; $("sfRunsBox").hidden = k === "once";
  };
  const syncRuns = () => {
    $("sfNotify").value = o.notify;
    $("sfRemember").classList.toggle("on", o.remember); $("sfRemember").setAttribute("aria-pressed", String(o.remember));
    $("sfRunsHint").textContent = (o.remember ? "Each run sees the last result and starts with what's new. " : "Each run starts fresh. ") +
      (o.notify === "changes" ? "The model decides what counts as new. Failed runs still notify you." :
        o.notify === "never" ? "You won't hear about failed runs either, only actions that need your approval." : "");
  };
  $("sfNotify").onchange = () => { o.notify = $("sfNotify").value; if (o.notify === "changes") o.remember = true; syncRuns(); };
  $("sfRemember").onclick = () => { o.remember = !o.remember; syncRuns(); };
  syncRuns();
  $("sfKind").onchange = sync; sync();
  $("sfDays").querySelectorAll("button").forEach(b => b.onclick = () => {
    const d = +b.dataset.d; days.has(d) ? days.delete(d) : days.add(d); b.classList.toggle("on", days.has(d));
  });
  $("sfCancel").onclick = () => { S.schedEditing = null; renderSchedForm(); };
  $("sfSave").onclick = async () => {
    const k = $("sfKind").value;
    const spec = k === "once" ? { at: $("sfAt").value } : k === "interval" ? { minutes: Math.round(+$("sfIv").value * +$("sfIvUnit").value) }
      : k === "daily" ? { time: $("sfTime").value } : { time: $("sfTime").value, days: [...days].sort() };
    const body = { title: $("sfName").value.trim(), prompt: $("sfPrompt").value.trim(), kind: k, spec, ...o, enabled: ex ? !!ex.enabled : true };
    if (k === "once") Object.assign(body, { remember: false, notify: "always" });
    if (!body.title) body.title = body.prompt.slice(0, 40);
    try {
      if (ex) await api(`/api/tasks/${ex.id}`, { method: "PUT", body }); else await api("/api/tasks", { body });
      S.schedEditing = null; renderSchedForm(); refreshTaskList(); askNotify();
    } catch (e) { $("sfErr").textContent = e.message; }
  };
  $("sfName").focus();
}

// =====================================================================
//  Settings
// =====================================================================
const modal = $("settingsModal");
let curTab = "general";
$("openSettings").onclick = () => { if (innerWidth < 800) setSidebar(false); modal.classList.add("show"); showTab(curTab); };
modal.onclick = (e) => { if (e.target === modal || e.target.closest("[data-close]")) closeSettings(); };
function closeSettings() { modal.classList.remove("show"); }
$("setTabs").querySelectorAll("button").forEach(b => b.onclick = () => showTab(b.dataset.tab));

function showTab(tab) {
  curTab = tab;
  $("setTabs").querySelectorAll("button").forEach(b => b.classList.toggle("on", b.dataset.tab === tab));
  const p = $("tabPane");
  if (tab === "general") return generalTab(p);
  if (tab === "connectors") return connectorsTab(p);
  if (tab === "memory") return memoryTab(p);
  if (tab === "account") return accountTab(p);
  if (tab === "about") return aboutTab(p);
  if (tab === "models") return modelsTab(p);
  if (tab === "share") return shareTab(p);
}
function openSettingsTab(tab) { modal.classList.add("show"); showTab(tab); }

// =====================================================================
//  Settings → Sharing: lend your GPU to buddies and borrow theirs
// =====================================================================
const DAY_NAMES = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"];
const shareWait = s => s < 60 ? `${s} seconds` : s < 3600 ? `${s / 60} minute${s === 60 ? "" : "s"}` : `${s / 3600} hour${s === 3600 ? "" : "s"}`;
const shareWhen = ts => new Date(ts * 1000).toLocaleString([], { weekday: "short", hour: "2-digit", minute: "2-digit" });
function shareAgentOld(version) {
  const [a, b] = String(version || "0").split(".").map(Number);
  return !version || a < 1 || (a === 1 && (b || 0) < 1);
}
function sharePresenceText(pr) {
  if (!pr) return "";
  const name = `<strong>${esc(pr.device_name)}</strong>`;
  if (!pr.online) return `${name} is offline, so encore can't tell whether you're there. Away hours still work.`;
  if (pr.error) return `${name}: ${esc(pr.error)}.`;
  if (!pr.at) return `Checking ${name}…`;
  const idle = pr.locked ? "screen locked" : pr.idle_seconds == null ? "idle time unknown on this system" :
    pr.idle_seconds < 60 ? "in use now" : `no input for ${pr.idle_seconds < 3600 ? `${Math.floor(pr.idle_seconds / 60)} min` : `${(pr.idle_seconds / 3600).toFixed(1)} h`}`;
  const load = [["CPU", pr.cpu], ["GPU", pr.gpu], ["disk", pr.disk]].filter(([, v]) => v != null).map(([k, v]) => `${k} ${Math.round(v)}%`).join(" · ");
  const verdict = pr.busy ? `it's busy (${esc(pr.busy)}), so automatic approvals wait` : !pr.idle_used ? "" : pr.away ? "you count as away" : "you count as at the computer";
  return `${name}: ${esc(idle)}${load ? ` · ${esc(load)}` : ""}.${verdict ? ` Right now ${verdict}.` : ""}`;
}
function shareLeaseText(lease, pending) {
  if (lease) return lease.expires ? `Approved until ${shareWhen(lease.expires)}` : "Approved";
  if (pending) return pending.decide_by ? `Asked · approves itself at ${shareWhen(pending.decide_by)}` : "Asked · waiting for an answer";
  return "No access right now";
}
async function shareTab(p) {
  p.innerHTML = `<div class="empty-note"><span class="spin"></span></div>`;
  let o;
  try { o = await api("/api/share"); } catch (e) { p.innerHTML = `<div class="err">${esc(e.message)}</div>`; return; }
  renderShare(p, o);
}
function renderShare(p, o) {
  const st = o.settings, away = st.away || [{ start: "22:00", end: "08:00", days: [0, 1, 2, 3, 4, 5, 6] }];
  const net = o.network || {};
  const netText = o.address ? `Buddies reach you at <span class="mono">${esc(o.address)}</span>` :
    net.state === "NeedsLogin" ? `The sharing network needs a sign-in${net.auth_url ? `: <a href="${esc(net.auth_url)}" target="_blank" rel="noopener">open the Tailscale login</a>` : ""}.` :
    net.state === "none" ? "The sharing network isn't set up. Start encore's Tailscale sidecar (see the README), or enter an address buddies can reach below." :
    `The sharing network is ${esc(String(net.state || "starting").toLowerCase())}.`;
  const waitOptions = (values, current, never) => [...new Set([...values, current])].sort((a, b) => (a || Infinity) - (b || Infinity))
    .map(v => `<option value="${v}" ${v === current ? "selected" : ""}>${v ? shareWait(v) : never}</option>`).join("");
  p.innerHTML = `
    <div class="sec"><div class="line"><div><span class="lbl" id="shareOnLabel">Share my GPU with buddies</span><div class="sub" style="margin:0">Buddies ask before using it and only get the chat API for the models you pick. They can't see your chats, files, devices or coding agents, and encore keeps none of their prompts.</div></div><button class="switch ${st.enabled ? "on" : ""}" id="shareOn" role="switch" aria-checked="${st.enabled}" aria-labelledby="shareOnLabel"></button></div></div>
    ${o.pending.length ? `<div class="sec"><span class="lbl">Requests</span>${o.pending.map(r => `<div class="card share-req"><div class="line"><div><strong>${esc(r.buddy)}</strong> wants to use your GPU<div class="meta">${r.held ? `${esc(r.held)} · approval on hold` : r.decide_by ? `Approves itself at ${shareWhen(r.decide_by)} unless you deny it` : "Waiting for you"}</div></div><div class="row" style="gap:6px"><button class="pill primary" data-decide="${r.id}" data-approve="1">Approve</button><button class="pill" data-decide="${r.id}" data-approve="0">Deny</button></div></div></div>`).join("")}</div>` : ""}
    <div class="sec"><span class="lbl">Network</span><div class="sub">${netText}</div>
      ${o.gateway ? "" : `<div class="sub err">The sharing gateway isn't running on this server (set ENCORE_SHARE_PORT), so buddies can't reach your GPU yet.</div>`}
      <label for="shareUrl" class="sub" style="display:block;margin:8px 0 4px">Address buddies reach you at <span class="faint">optional, overrides the network's</span></label>
      <input class="field mono" id="shareUrl" placeholder="${esc(o.address && !st.url ? o.address : "http://encore-share.your-tailnet.ts.net")}" value="${esc(st.url || "")}" spellcheck="false" autocomplete="off"></div>
    <div class="sec"><label for="shareName">Name buddies see</label><input class="field" id="shareName" maxlength="40" placeholder="${esc(st.name_shown)}" value="${esc(st.name || "")}"></div>
    <div class="sec"><span class="lbl">Models to share</span><div class="sub">Each connection's models are listed for your buddies automatically.</div>
      ${o.connections.length ? o.connections.map(c => `<label class="share-conn"><input type="checkbox" data-conn="${c.id}" ${st.connections.includes(c.id) ? "checked" : ""}> ${esc(c.name)} <span class="meta mono">${esc(c.base_url || "")}</span></label>`).join("") : `<div class="sub">Add a model connection in Settings → Models first. Claude API connections and buddies' GPUs can't be shared.</div>`}</div>
    <div class="sec"><span class="lbl">Away hours</span><div class="sub">Buddies can ask any time, and an approval lasts until you end it. During these hours (${esc(o.hours)}, your time zone) their requests are approved quickly; outside them they wait for you. ${o.window.open ? (o.window.closes ? `Open now until ${shareWhen(o.window.closes)}.` : "Open now.") : o.window.opens ? `Next from ${shareWhen(o.window.opens)}.` : ""}</div>
      <div class="line preference-line"><span id="shareAnyLabel">Any time</span><button class="switch ${st.away ? "" : "on"}" id="shareAny" role="switch" aria-checked="${!st.away}" aria-labelledby="shareAnyLabel"></button></div>
      <div id="shareHours" ${st.away ? "" : "hidden"}>${away.map((w, i) => `<div class="share-window" data-window="${i}"><div class="row share-hours"><input class="field" type="time" data-start value="${esc(w.start)}" aria-label="From"><span>to</span><input class="field" type="time" data-end value="${esc(w.end)}" aria-label="Until">${away.length > 1 ? `<button type="button" class="icon-btn" data-drop title="Remove these hours" aria-label="Remove these hours">${icon("trash")}</button>` : ""}</div>
      <div class="seg share-days">${DAY_NAMES.map((d, j) => `<button type="button" data-day="${j}" class="${w.days.includes(j) ? "on" : ""}">${d}</button>`).join("")}</div></div>`).join("")}
      <button type="button" class="btn ghost sm" id="shareAddHours">${icon("plus")} Add hours</button></div></div>
    <div class="sec"><span class="lbl">Approve unanswered requests</span><div class="sub">You get a notification for each request. If you don't answer in time, it's approved.</div>
      <div class="line preference-line"><label for="shareAuto" style="font-weight:400">${st.away ? "During away hours, after" : "After"}</label><select class="field preference-select" id="shareAuto">${waitOptions([0, 10, 30, 60, 120, 300, 600, 1800], st.auto_seconds, "Never")}</select></div>
      ${st.away ? `<div class="line preference-line"><label for="shareOutside" style="font-weight:400">Outside away hours, after</label><select class="field preference-select" id="shareOutside">${waitOptions([0, 300, 900, 1800, 3600, 7200], st.outside_seconds, "Never: wait for me")}</select></div>` : ""}</div>
    <div class="sec"><span class="lbl">Token limit</span><div class="sub">Stop lending your GPU to a buddy once they've used this many tokens in total. 0 = no limit.</div>
      <div class="line preference-line"><label for="shareQuota" style="font-weight:400">Limit each buddy to</label><input class="field" type="number" id="shareQuota" min="0" step="1000" value="${st.quota_tokens || 0}"><span class="faint">tokens</span></div></div>
    <div class="sec"><span class="lbl">Away from your computer</span><div class="sub">While a request waits, encore can ask one of your computers how long it's been since you last used its keyboard or mouse, and how busy it is. It reads the system's idle timer and load, never what you type or do, and only checks while a request waits or this page is open. ${st.away ? "No input for a while counts like away hours." : "With no away hours set, requests then approve themselves only while you're away from it."} The computer needs the encore agent (Coding agents → Add a device).</div>
      <div class="line preference-line"><label for="shareWatch" style="font-weight:400">Computer</label><select class="field preference-select" id="shareWatch"><option value="0">Don't check</option>${(o.devices || []).map(d => `<option value="${d.id}" ${d.id === st.watch_device ? "selected" : ""}>${esc(d.name)}${d.online ? "" : " (offline)"}${shareAgentOld(d.version) ? " (update agent)" : ""}</option>`).join("")}</select></div>
      ${st.watch_device ? `<div class="line preference-line"><label for="shareIdle" style="font-weight:400">Away after no input for</label><select class="field preference-select" id="shareIdle">${[...new Set([0, 5, 10, 15, 30, 60, st.idle_minutes])].sort((a, b) => (a || Infinity) - (b || Infinity)).map(v => `<option value="${v}" ${v === st.idle_minutes ? "selected" : ""}>${v ? `${v} min` : "Don't use"}</option>`).join("")}</select></div>
      <div class="line preference-line"><label for="shareBusy" style="font-weight:400">Hold approvals while CPU, GPU or disk use is over</label><select class="field preference-select" id="shareBusy">${[...new Set([0, 30, 50, 70, 90, st.busy_percent])].sort((a, b) => (a || Infinity) - (b || Infinity)).map(v => `<option value="${v}" ${v === st.busy_percent ? "selected" : ""}>${v ? `${v}%` : "Don't check"}</option>`).join("")}</select></div>
      <div class="sub" id="sharePresence">${sharePresenceText(o.presence)}</div>` : ""}</div>
    <div class="sec"><span class="lbl">Buddies</span>
      <div class="row" style="gap:8px;flex-wrap:wrap"><button class="btn sm" id="shareInvite" ${st.enabled ? "" : "disabled title=\"Turn on sharing first\""}>${icon("plus")} Invite a buddy</button><button class="btn ghost sm" id="shareAdd">Add a buddy's invite</button></div>
      <div id="shareInviteOut"></div>
      <div id="sharePair" hidden><textarea class="field mono" id="sharePairText" rows="3" placeholder="Paste the encore-buddy:… invite your buddy sent you"></textarea><div class="row" style="gap:8px;margin-top:8px"><button class="btn sm" id="sharePairGo">Add buddy</button></div><div class="err" id="sharePairErr"></div></div>
      <div id="shareBuddies">${o.buddies.length ? "" : `<div class="sub" style="margin-top:12px">No buddies yet. Send someone an invite, or paste theirs.</div>`}</div></div>`;
  const save = async changes => {
    try { renderShare(p, await api("/api/share/settings", { method: "PUT", body: changes })); }
    catch (e) { toast(e.message); shareTab(p); }
  };
  $("shareOn").onclick = () => save({ enabled: !st.enabled });
  $("shareUrl").onchange = () => save({ url: $("shareUrl").value.trim() });
  $("shareName").onchange = () => save({ name: $("shareName").value.trim() });
  p.querySelectorAll("[data-conn]").forEach(box => box.onchange = () =>
    save({ connections: [...p.querySelectorAll("[data-conn]:checked")].map(b => Number(b.dataset.conn)) }));
  const awayNow = () => [...p.querySelectorAll(".share-window")].map(w => ({ start: w.querySelector("[data-start]").value, end: w.querySelector("[data-end]").value,
    days: [...w.querySelectorAll(".share-days .on")].map(b => Number(b.dataset.day)) }));
  $("shareAny").onclick = () => st.away ? save({ any_time: true }) : save({ away: awayNow() });
  p.querySelectorAll(".share-window [data-start], .share-window [data-end]").forEach(input => input.onchange = () => save({ away: awayNow() }));
  p.querySelectorAll(".share-window .share-days button").forEach(b => b.onclick = () => { b.classList.toggle("on"); save({ away: awayNow() }); });
  p.querySelectorAll(".share-window [data-drop]").forEach(b => b.onclick = () => { b.closest(".share-window").remove(); save({ away: awayNow() }); });
  $("shareAddHours").onclick = () => save({ away: [...awayNow(), { start: "12:00", end: "20:00", days: [5, 6] }] });
  $("shareAuto").onchange = () => save({ auto_seconds: Number($("shareAuto").value) });
  if ($("shareOutside")) $("shareOutside").onchange = () => save({ outside_seconds: Number($("shareOutside").value) });
  $("shareQuota").onchange = () => save({ quota_tokens: Number($("shareQuota").value) });
  $("shareWatch").onchange = () => save({ watch_device: Number($("shareWatch").value) });
  if ($("shareIdle")) $("shareIdle").onchange = () => save({ idle_minutes: Number($("shareIdle").value) });
  if ($("shareBusy")) $("shareBusy").onchange = () => save({ busy_percent: Number($("shareBusy").value) });
  if (o.presence && !o.presence.at && !o.presence.error && o.presence.online) {
    // The first check takes a few seconds: show it when it's in.
    setTimeout(async () => { const el = $("sharePresence"); if (!el) return; try { el.innerHTML = sharePresenceText((await api("/api/share")).presence); } catch {} }, 4000);
  }
  p.querySelectorAll("[data-decide]").forEach(b => b.onclick = async () => {
    b.disabled = true;
    try { await api(`/api/share/requests/${b.dataset.decide}/decide`, { body: { approve: b.dataset.approve === "1" } }); }
    catch (e) { toast(e.message); }
    shareTab(p); health();
  });
  $("shareInvite").onclick = async () => {
    const out = $("shareInviteOut");
    try {
      const { invite, expires } = await api("/api/share/invites", { body: {} });
      out.innerHTML = `<div class="card share-invite"><div class="sub">Send this to your buddy. It works once, until ${new Date(expires * 1000).toLocaleString([], { month: "short", day: "numeric", hour: "2-digit", minute: "2-digit" })}. Anyone holding it can pair with you, so send it privately.</div><div class="cmd-row"><input class="field mono" readonly value="${esc(invite)}"><button class="btn ghost sm" type="button" id="shareCopy">${icon("copy")} Copy</button></div></div>`;
      $("shareCopy").onclick = () => copyCommand($("shareCopy"), invite, "Copied");
    } catch (e) { out.innerHTML = `<div class="err">${esc(e.message)}</div>`; }
  };
  $("shareAdd").onclick = () => { $("sharePair").hidden = !$("sharePair").hidden; $("sharePairText").focus(); };
  $("sharePairGo").onclick = async () => {
    const btn = $("sharePairGo"); btn.disabled = true; $("sharePairErr").textContent = "";
    try {
      const { connection, overview } = await api("/api/share/pair", { body: { invite: $("sharePairText").value.trim() } });
      toast(`Added ${connection.name}. Its models are in your model picker.`);
      S.connections = await api("/api/model-connections").catch(() => S.connections);
      renderShare(p, overview);
    } catch (e) { $("sharePairErr").textContent = e.message; btn.disabled = false; }
  };
  const list = $("shareBuddies");
  o.buddies.forEach(b => {
    const el = document.createElement("div"); el.className = "card share-buddy";
    const mine = b.theirs_on_mine, theirs = b.mine_on_theirs;
    el.innerHTML = `<div class="line"><strong>${esc(b.name)}</strong><button class="icon-btn" data-remove title="Remove buddy" aria-label="Remove buddy">${icon("trash")}</button></div>
      ${mine ? `<div class="line share-dir"><div><div>Uses your GPU</div><div class="meta">${esc(shareLeaseText(mine.lease, mine.pending))}${mine.tokens ? ` · ${mine.tokens.toLocaleString()}${st.quota_tokens ? ` / ${st.quota_tokens.toLocaleString()}` : ""} tokens so far` : ""}${mine.last_used ? ` · last ${shareWhen(mine.last_used)}` : ""}</div></div>${mine.lease ? `<button class="pill" data-end="${mine.lease.id}">End access</button>` : ""}</div>` : ""}
      ${theirs ? `<div class="line share-dir"><div><div>You can use their GPU <span class="meta">(${esc(theirs.name)} in your model picker)</span></div><div class="meta" data-their-status><span class="spin"></span></div></div><button class="pill" data-ask hidden>Ask for 2 h</button></div>` : `<div class="meta share-dir">They haven't shared their GPU with you.</div>`}`;
    list.appendChild(el);
    el.querySelector("[data-remove]").onclick = async () => {
      if (!(await confirmAction(`Remove ${b.name}? Neither of you will be able to use the other's GPU until you pair again.`))) return;
      try { renderShare(p, await api(`/api/share/buddies/${encodeURIComponent(b.peer)}`, { method: "DELETE" })); S.connections = await api("/api/model-connections").catch(() => S.connections); }
      catch (e) { toast(e.message); }
    };
    el.querySelector("[data-end]")?.addEventListener("click", async () => {
      try { await api(`/api/share/leases/${mine.lease.id}/end`, { body: {} }); } catch (e) { toast(e.message); }
      shareTab(p);
    });
    if (!theirs) return;
    const statusEl = el.querySelector("[data-their-status]"), ask = el.querySelector("[data-ask]");
    const show = s => {
      const speed = s.auto_seconds ? `requests approve themselves after ${shareWait(s.auto_seconds)}` : `${s.name} approves requests by hand`;
      statusEl.textContent = !s.enabled ? `${s.name} has paused sharing` :
        `${s.hours === "any time" ? "" : s.open ? "Their away hours now · " : `Outside their away hours (${s.hours}, ${s.timezone}) · `}${s.lease || s.pending ? shareLeaseText(s.lease, s.pending) : speed}`;
      ask.hidden = !(s.enabled && !s.lease && !s.pending);
    };
    api(`/api/share/buddies/${encodeURIComponent(b.peer)}/status`).then(show).catch(e => { statusEl.textContent = e.message; });
    ask.onclick = async () => {
      ask.disabled = true;
      try { show(await api(`/api/share/buddies/${encodeURIComponent(b.peer)}/request`, { body: { hours: 2 } })); toast(`Asked ${b.name}`); }
      catch (e) { toast(e.message); ask.disabled = false; }
    };
  });
}

// Settings → Models → Image generation: a ComfyUI address and the workflow to run there.
async function imageSettings() {
  const st = { workflow: S.settings.image_workflow || null, name: S.settings.image_workflow_name || "", templates: [], uploaded: null };
  const status = (text, bad) => { const el = $("comfyStatus"); if (el) { el.textContent = text; el.classList.toggle("bad", !!bad); } };
  const select = $("comfyWorkflow");
  const options = () => {
    const opts = [];
    if (S.settings.image_workflow) opts.push(`<option value="saved">${esc(S.settings.image_workflow_name || "Saved workflow")} (saved)</option>`);
    if (st.uploaded) opts.push(`<option value="uploaded">${esc(st.uploaded.name)} (uploaded)</option>`);
    st.templates.forEach(tp => opts.push(`<option value="t:${esc(tp.id)}">${esc(tp.name)}</option>`));
    select.innerHTML = opts.join("") || '<option value="">No workflows</option>';
  };
  const choose = value => {
    if (value === "saved") { st.workflow = structuredClone(S.settings.image_workflow); st.name = S.settings.image_workflow_name; }
    else if (value === "uploaded") { st.workflow = structuredClone(st.uploaded.workflow); st.name = st.uploaded.name; }
    else { const tp = st.templates.find(x => "t:" + x.id === value); if (tp) { st.workflow = structuredClone(tp.workflow); st.name = tp.name; status(tp.description); } }
    $("comfyFiles").innerHTML = "";
  };
  const check = async () => {
    const url = $("comfyUrl").value.trim();
    if (!url) return status("Enter the ComfyUI address first.", true);
    if (!st.workflow) return status("Pick or upload a workflow first.", true);
    status("Checking…");
    try {
      const r = await api("/api/images/inspect", { body: { url, workflow: st.workflow } });
      $("comfyFiles").innerHTML = r.files.map((f, i) => `<label class="img-file"><span>${esc(f.title)}<small>${esc(f.input)}</small></span>
        <select class="field" data-i="${i}">${f.missing ? `<option value="" selected disabled>${esc(f.value)} (not installed)</option>` : ""}${f.options.map(o => `<option${o === f.value ? " selected" : ""}>${esc(o)}</option>`).join("")}</select></label>`).join("");
      $("comfyFiles").querySelectorAll("select").forEach(sel => sel.onchange = () => { const f = r.files[sel.dataset.i]; st.workflow[f.node].inputs[f.input] = sel.value; f.missing = false; });
      const missing = r.files.filter(f => f.missing).length;
      const found = [r.prompt ? "prompt" : "", r.size ? "size" : "", r.seed ? "seed" : ""].filter(Boolean).join(", ");
      if (!r.prompt) status("Couldn't tell where the prompt goes. In ComfyUI, type {{prompt}} into the prompt box, export the workflow again and upload it.", true);
      else if (missing) status(`Connected${r.device ? ` · ${r.device}` : ""}. Choose ${missing > 1 ? `the ${missing} files` : "the file"} marked not installed: ComfyUI doesn't have ${missing > 1 ? "them" : "it"}.`, true);
      else status(`Connected${r.device ? ` · ${r.device}` : ""} · Encore fills in: ${found}.`);
      return r;
    } catch (err) { status(err.message, true); }
  };
  try { st.templates = await api("/api/images/templates"); } catch { st.templates = []; }
  if (curTab !== "models" || !select) return;
  options();
  choose(select.value);
  select.onchange = () => { choose(select.value); if ($("comfyUrl").value.trim()) check(); };
  $("comfyUpload").onclick = () => $("comfyFile").click();
  $("comfyFile").onchange = async () => {
    const file = $("comfyFile").files[0]; if (!file) return;
    try {
      const data = JSON.parse(await file.text());
      st.uploaded = { name: file.name.replace(/\.json$/i, ""), workflow: data.workflow && !data.workflow.class_type ? data.workflow : data };
      options(); select.value = "uploaded"; choose("uploaded"); check();
    } catch { status("That file isn't valid JSON.", true); }
    $("comfyFile").value = "";
  };
  $("comfyTest").onclick = check;
  $("comfySave").onclick = async () => {
    const url = $("comfyUrl").value.trim();
    if (url) {
      if ($("comfyFiles").querySelector("option[disabled]:checked")) return status("Choose a file for each setting marked not installed first.", true);
      if (!$("comfyFiles").children.length && !(await check())) return;
    }
    try {
      S.settings = await api("/api/settings", { method: "PUT", body: { comfyui_url: url, image_workflow: url ? st.workflow : S.settings.image_workflow, image_workflow_name: st.name } });
      status(S.settings.comfyui_url ? "Saved. Chats can create images now." : "Saved. Image generation is off.");
    } catch (err) { status(err.message, true); }
  };
  if ($("comfyOff")) $("comfyOff").onclick = async () => {
    try { S.settings = await api("/api/settings", { method: "PUT", body: { comfyui_url: "" } }); $("comfyUrl").value = ""; status("Image generation is off."); }
    catch (err) { status(err.message, true); }
  };
  if ($("comfyUrl").value.trim()) check();
}

async function modelsTab(panel) {
  panel.innerHTML = `<div class="sec"><div class="line"><span class="lbl">API models</span><button class="btn sm" id="addApiModel" hidden>Add connection</button></div><div class="sub" id="apiModelPolicyNote"></div></div><div id="apiModelPolicy"></div><div id="apiModelForm"></div><div id="apiModelList"></div>
    <div class="sec image-gen"><label class="lbl" for="comfyUrl">Image generation</label>
      <div class="meta">Create images in chats with ComfyUI. Use a starter workflow or upload one from Workflow → Export (API).</div>
      <div class="row"><input class="field grow" id="comfyUrl" type="url" placeholder="ComfyUI address, e.g. http://192.168.1.20:8188" value="${esc(S.settings.comfyui_url || "")}"></div>
      <div class="row"><select class="field grow" id="comfyWorkflow" aria-label="Workflow"></select><button class="pill" id="comfyUpload">Upload workflow</button><input type="file" id="comfyFile" accept=".json,application/json" hidden></div>
      <div id="comfyFiles"></div>
      <div class="row"><button class="pill" id="comfyTest">Check</button><button class="pill primary" id="comfySave">Save</button>${S.settings.comfyui_url ? '<button class="pill" id="comfyOff">Turn off</button>' : ""}</div>
      <div class="meta" id="comfyStatus" role="status"></div></div>`;
  $("addApiModel").onclick = () => apiModelForm();
  imageSettings();
  await loadModelConnections();
  if (curTab !== "models") return;
  renderModelPolicy();
  renderApiModelList();
}
// A labelled on/off switch row, for grouping in a .toggle-list.
function toggleRow(id, label, on) {
  return `<div class="toggle-row"><span id="${id}Label">${esc(label)}</span><button type="button" class="switch ${on ? "on" : ""}" id="${id}" role="switch" aria-checked="${!!on}" aria-labelledby="${id}Label"></button></div>`;
}
function wireToggleRows(root) {
  root.querySelectorAll(".toggle-row").forEach(row => {
    const sw = row.querySelector(".switch");
    row.onclick = () => { const on = !sw.classList.contains("on"); sw.classList.toggle("on", on); sw.setAttribute("aria-checked", String(on)); };
  });
}
const isOn = id => !!$(id)?.classList.contains("on");
function renderModelPolicy() {
  const admin = !!S.user?.is_admin, policy = S.connPolicy;
  $("addApiModel").hidden = !policy.can_add;
  $("apiModelPolicyNote").textContent = policy.admins_only && !admin ? "Your admin manages the models on this server."
    : "Put connections that serve the same models in one pool, such as one per GPU or computer, and requests go to whichever is least busy.";
  if (!admin) { $("apiModelPolicy").replaceChildren(); return; }
  $("apiModelPolicy").innerHTML = `<div class="model-policy"><div class="model-policy-text"><div class="lbl" id="policyLabel">Only admins can add models</div><div class="meta">${policy.admins_only ? "Everyone else uses your shared models" : "Everyone can add their own models"}</div></div><button type="button" class="switch ${policy.admins_only ? "on" : ""}" role="switch" aria-checked="${policy.admins_only}" aria-labelledby="policyLabel" id="policySwitch"></button></div>`;
  $("policySwitch").onclick = async () => {
    $("policySwitch").disabled = true;
    try { S.connPolicy = await api("/api/connection-policy", { method: "PUT", body: { admins_only: !policy.admins_only } }); await loadModelConnections(); }
    catch (err) { toast(err.message); }
    if (curTab === "models") { renderModelPolicy(); renderApiModelList(); }
  };
}
function renderApiModelList() {
  const list = $("apiModelList"); if (!list) return;
  const names = { openai:"OpenAI-compatible", llama:"llama.cpp / Ollama", anthropic:"Anthropic Messages" };
  list.innerHTML = S.connections.map(connection => `<div class="card api-model-card" data-api-model="${connection.id}"><div class="row"><div class="grow"><strong>${esc(connection.name)}</strong>${connection.shared ? ' <span class="tag">Shared</span>' : ""}${connection.pool ? ` <span class="tag" title="Pool">${esc(connection.pool)}</span>` : ""}<div class="meta">${esc(names[connection.kind])}${connection.base_url ? ` · ${esc(connection.base_url)}` : ""}</div><div class="meta conn-status-slot">${connStatusHtml(S.connStatus[connection.id])}</div></div></div><div class="api-model-actions"><button class="pill" data-action="use" ${S.controller ? "disabled" : ""}>${S.connectionId === connection.id ? "Selected" : "Use"}</button><button class="pill" data-action="test">Test</button>${connection.editable ? `<button class="icon-btn" data-action="edit" title="Edit connection" aria-label="Edit connection">${icon("edit")}</button><button class="icon-btn" data-action="delete" title="Remove connection" aria-label="Remove connection" ${S.controller && S.connectionId === connection.id ? "disabled" : ""}>${icon("trash")}</button>` : ""}</div><div class="meta api-model-status" role="status"></div></div>`).join("") || `<div class="empty-note">${S.connPolicy.can_add ? "No API connections yet." : "Your admin hasn't added any models yet."}</div>`;
  list.querySelectorAll("[data-action]").forEach(button => button.onclick = async () => {
    const card = button.closest("[data-api-model]"), connection = S.connections.find(c => c.id === Number(card.dataset.apiModel));
    const action = button.dataset.action;
    if (action === "edit") return apiModelForm(connection);
    if (action === "use") { selectConnection(connection.id); closeSettings(); if (S.view !== "chat") go("#"); return; }
    button.disabled = true;
    try {
      if (action === "test") {
        const result = await api(`/api/model-connections/${connection.id}/models`);
        card.querySelector(".api-model-status").textContent = `Connected · ${result.models.length} models available`;
      } else {
        if (!await confirmAction(`Remove connection "${connection.name}"? Schedules using it will need another model.`)) return;
        await api(`/api/model-connections/${connection.id}`, { method:"DELETE" });
        if (S.connectionId === connection.id) S.connectionId = null;
        await loadModelConnections(); renderApiModelList(); updateComposer(); if (S.view === "chat") renderChat();
      }
    } catch (err) { card.querySelector(".api-model-status").textContent = err.message; }
    finally { button.disabled = false; }
  });
}
// Close any open add/edit form.
function closeApiModelForms() {
  $("apiModelForm")?.replaceChildren();
  document.querySelectorAll(".api-model-edit").forEach(el => el.remove());
  document.querySelectorAll(".api-model-card.editing").forEach(card => card.classList.remove("editing"));
}
// Add opens above the list; edit expands the card in place.
function apiModelForm(connection = null) {
  closeApiModelForms();
  let panel = $("apiModelForm");
  const card = connection && $("apiModelList").querySelector(`[data-api-model="${connection.id}"]`);
  if (card) {
    panel = document.createElement("div"); panel.className = "api-model-edit";
    card.classList.add("editing"); card.appendChild(panel);
  }
  panel.innerHTML = `<form class="${card ? "" : "card "}api-model-form" id="apiModelSaveForm"><label for="apiModelName">Name</label><input class="field" id="apiModelName" maxlength="80" value="${esc(connection?.name || "")}" placeholder="My API model" required><label for="apiModelKind">API type</label><select class="field" id="apiModelKind"><option value="openai">OpenAI-compatible</option><option value="llama">llama.cpp / Ollama</option><option value="anthropic">Anthropic Messages</option></select><label for="apiModelBase">Base URL</label><input class="field" id="apiModelBase" value="${esc(connection?.base_url || "https://api.openai.com/v1")}" type="url" required><label for="apiModelKey">API key</label><input class="field" id="apiModelKey" type="password" autocomplete="new-password" placeholder="${connection?.has_key ? "Saved key · leave blank to keep" : "Optional for local endpoints"}"><div class="api-model-grid"><div><label for="apiModelReasoning">Reasoning controls</label><select class="field" id="apiModelReasoning"><option value="auto">Automatic</option><option value="none">Server decides (no control here)</option><option value="openai">OpenAI effort (LM Studio, Ollama)</option><option value="llama">llama.cpp thinking</option><option value="anthropic_adaptive">Claude adaptive</option><option value="anthropic_budget">Claude thinking budget</option></select></div><div><label for="apiModelTokens">Max output tokens</label><input class="field" id="apiModelTokens" type="number" min="128" max="131072" value="${connection?.max_tokens || 4096}" required></div></div><div class="api-model-grid"><div><label for="apiModelPool">Pool <small class="faint">optional</small></label><input class="field" id="apiModelPool" maxlength="60" value="${esc(connection?.pool || "")}" placeholder="e.g. my-gpus" list="apiModelPools" autocomplete="off"><datalist id="apiModelPools">${[...new Set(S.connections.filter(c => c.editable && c.pool).map(c => c.pool))].map(n => `<option value="${esc(n)}">`).join("")}</datalist></div><div><label for="apiModelSlots">Parallel requests</label><input class="field" id="apiModelSlots" type="number" min="1" max="256" value="${connection?.slots || 1}" required></div></div><small class="faint field-help">Give connections to different machines or GPUs the same pool name to use them as one: each request goes to the least busy server that has the chosen model. Parallel requests is how many the server runs at once (llama.cpp reports this itself).</small><div class="toggle-list">${toggleRow("apiModelKeepLoaded", "Keep model loaded", connection?.keep_loaded)}${S.user?.is_admin ? toggleRow("apiModelShared", "Share with everyone", connection ? connection.shared : S.connPolicy.admins_only) : ""}</div><div class="row" style="margin-top:16px"><button class="btn sm" id="saveApiModel">Save</button><button class="btn ghost sm" type="button" id="cancelApiModel">Cancel</button></div><div class="err" id="apiModelError" role="status"></div></form>`;
  $("apiModelKind").value = connection?.kind || "openai";
  $("apiModelReasoning").value = connection?.reasoning_mode || ((connection?.kind || "openai") === "anthropic" ? "none" : "auto");
  const defaults = { openai:"https://api.openai.com/v1", llama:"http://127.0.0.1:11434/v1", anthropic:"https://api.anthropic.com/v1" };
  $("apiModelKind").onchange = () => {
    if (!connection || Object.values(defaults).includes($("apiModelBase").value)) $("apiModelBase").value = defaults[$("apiModelKind").value];
    $("apiModelReasoning").value = $("apiModelKind").value === "anthropic" ? "none" : "auto";
  };
  wireToggleRows(panel);
  $("cancelApiModel").onclick = closeApiModelForms;
  $("apiModelSaveForm").onsubmit = async event => {
    event.preventDefault(); $("saveApiModel").disabled = true;
    try {
      const body = { name:$("apiModelName").value.trim(), kind:$("apiModelKind").value, base_url:$("apiModelBase").value.trim(), api_key:$("apiModelKey").value || null, reasoning_mode:$("apiModelReasoning").value, max_tokens:Number($("apiModelTokens").value), keep_loaded:isOn("apiModelKeepLoaded"), pool:$("apiModelPool").value.trim(), slots:Number($("apiModelSlots").value) || 1, shared:isOn("apiModelShared") };
      await api("/api/model-connections" + (connection ? "/"+connection.id : ""), { method:connection ? "PUT" : "POST", body });
      if (!panel.isConnected) { await loadModelConnections(); return; }
      closeApiModelForms(); await loadModelConnections(); renderApiModelList(); updateComposer();
    } catch (err) { const error = $("apiModelError"); if (error) error.textContent = err.message; const save = $("saveApiModel"); if (save) save.disabled = false; }
  };
  $("apiModelName").focus();
}

async function aboutTab(panel) {
  panel.innerHTML = `<section class="about-project"><div class="about-title"><h3>encore</h3><button class="icon-btn" id="refreshAbout" title="Refresh system information" aria-label="Refresh system information">${icon("redo")}</button></div><a href="https://encore.auri.lol/" target="_blank" rel="noopener noreferrer">Encore is open source.</a><p class="about-copyright">Copyright 2026 auri &amp; contributors</p></section><div id="aboutDetails" role="status">Loading system information…</div>`;
  $("refreshAbout").onclick = () => aboutTab(panel);
  try {
    const data = await api("/api/about");
    if (curTab !== "about" || !panel.isConnected) return;
    const { system, server } = data;
    const connection = selectedConnection();
    const nf = n => Number(n || 0).toLocaleString();
    const row = (label, value) => `<dt>${esc(label)}</dt><dd>${esc(value ?? "Unavailable")}</dd>`;
    const age = server.uptime_seconds;
    const uptime = age >= 86400 ? `${Math.floor(age/86400)}d ${Math.floor(age%86400/3600)}h` : age >= 3600 ? `${Math.floor(age/3600)}h ${Math.floor(age%3600/60)}m` : `${Math.floor(age/60)}m ${age%60}s`;
    $("aboutDetails").innerHTML = `<section class="about-section"><h3>Model</h3><dl class="about-rows">${row("Model", currentModel() || "None selected")}${row("Connection", connection?.name || "None")}${connection?.base_url ? row("Endpoint", connection.base_url) : ""}${connection?.pool ? row("Pool", connection.pool) : ""}${row("Saved connections", nf(S.connections.length))}</dl></section><section class="about-section"><h3>System</h3><dl class="about-rows">${row("Operating system", system.os)}${row("Architecture", system.architecture)}${row("Processor", system.processor)}${row("CPU cores", `${system.physical_cores ?? "—"} physical / ${system.logical_cores ?? "—"} logical`)}${row("Memory", `${Number(system.ram_total).toFixed(1)} GB`)}${row("GPU", system.gpu?.name)}${system.gpu ? row("GPU memory", `${Number(system.gpu.mem_total).toFixed(1)} GB`) : ""}</dl></section><section class="about-section"><h3>Runtime</h3><dl class="about-rows">${row("Python", server.python)}${row("FastAPI", server.fastapi)}${row("Server uptime", uptime)}${row("App mode", matchMedia("(display-mode: standalone)").matches || navigator.standalone === true ? "Installed app" : "Browser")}${row("Connection", window.isSecureContext ? "Secure context" : "HTTP")}</dl></section>`;
  } catch (err) { if (curTab === "about") $("aboutDetails").textContent = err.message; }
}

async function memoryTab(p) {
  const on = S.settings.memory !== false;
  const auto = S.settings.auto_memory !== false;
  p.innerHTML = `
    <div class="sec"><div class="line"><div><span class="lbl">Memory</span>
      <div class="sub" style="margin:0">Save facts and preferences across conversations.</div></div>
      <button class="switch ${on ? "on" : ""}" id="memSwitch" title="${on ? "Turn memory off" : "Turn memory on"}"></button></div>
      <div class="line" style="margin-top:10px"><div><span class="lbl">Save automatically</span>
      <div class="sub" style="margin:0">Add and update useful facts from your chats without being asked. ${S.settings.system_tasks === false ? "Turn on System tasks in General to also check each chat after you finish." : "Each chat is checked a few minutes after your last message."}</div></div>
      <button class="switch ${auto && on ? "on" : ""}" id="memAutoSwitch" title="${auto ? "Turn automatic saving off" : "Turn automatic saving on"}" ${on ? "" : "disabled"}></button></div></div>
    <div class="sec"><div class="row" style="gap:8px"><input class="field" id="memNew" placeholder="Add a memory, e.g. Lives in Ashburn, Virginia" maxlength="500">
      <button class="btn sm" id="memAdd">Add</button></div><div class="err" id="memErr"></div>
      <div id="memList"><div class="empty-note"><span class="spin"></span></div></div></div>`;
  $("memSwitch").onclick = async () => {
    S.settings.memory = !on;
    S.settings = await api("/api/settings", { method: "PUT", body: S.settings }).catch(e => { toast(e.message); return S.settings; });
    memoryTab(p);
  };
  $("memAutoSwitch").onclick = async () => {
    S.settings.auto_memory = !auto;
    S.settings = await api("/api/settings", { method: "PUT", body: S.settings }).catch(e => { toast(e.message); return S.settings; });
    memoryTab(p);
  };
  const add = async () => {
    const v = $("memNew").value.trim(); if (!v) return;
    try { await api("/api/memories", { body: { content: v } }); $("memNew").value = ""; $("memErr").textContent = ""; load(); }
    catch (e) { $("memErr").textContent = e.message; }
  };
  $("memAdd").onclick = add;
  $("memNew").onkeydown = (e) => { if (e.key === "Enter") add(); };
  const load = async () => {
    const list = await api("/api/memories").catch(e => { toast(e.message); return []; });
    const el = $("memList"); if (!el) return;
    el.innerHTML = list.length ? `<div class="meta" style="margin:14px 0 6px">${list.length} saved memor${list.length === 1 ? "y" : "ies"}</div>` +
      list.map(m => `<div class="conn row mem-row" data-id="${m.id}" style="padding:8px 12px;margin-bottom:6px">
        <div class="grow"><div class="mem-text">${esc(m.content)}</div><div class="meta">${ago(m.created)}</div></div>
        <button class="icon-btn" data-a="edit" title="Edit">${icon("edit")}</button>
        <button class="icon-btn" data-a="del" title="Forget">${icon("trash")}</button></div>`).join("") +
      `<div style="margin-top:10px"><button class="btn danger sm" id="memClear">Forget everything</button></div>`
      : `<div class="empty-note">Nothing remembered yet.</div>`;
    el.querySelectorAll("[data-a]").forEach(b => b.onclick = async () => {
      const row = b.closest(".mem-row"), id = row.dataset.id, m = list.find(x => x.id == id);
      if (b.dataset.a === "del") { await api(`/api/memories/${id}`, { method: "DELETE" }).catch(e => toast(e.message)); return load(); }
      const txt = row.querySelector(".mem-text");
      txt.innerHTML = `<input class="field" style="padding:6px 10px" maxlength="500">`;
      const inp = txt.querySelector("input"); inp.value = m.content; inp.focus();
      let done = false;
      const finish = async (ok) => {
        if (done) return; done = true;
        if (ok && inp.value.trim() && inp.value.trim() !== m.content)
          await api(`/api/memories/${id}`, { method: "PUT", body: { content: inp.value.trim() } }).catch(e => toast(e.message));
        load();
      };
      inp.onkeydown = (e) => { if (e.key === "Enter") finish(true); if (e.key === "Escape") finish(false); };
      inp.onblur = () => finish(true);
    });
    const clr = $("memClear");
    if (clr) clr.onclick = async () => {
      if (!await confirmAction("Forget everything encore remembers about you? This can't be undone.")) return;
      await api("/api/memories", { method: "DELETE" }); load();
    };
  };
  load();
}

let generalPreferenceQueue = Promise.resolve();
function generalPreferenceEffects(key) {
  if (key === "display_name") $("userName").textContent = S.settings.display_name || S.user.username;
  if (["default_reasoning", "default_web", "default_apps"].includes(key) && !S.incognito && S.view === "chat" && !S.chat?.messages?.length && !$("input").value.trim()) {
    Object.assign(prefs, defaultComposerOptions()); savePrefs(); updateComposer();
  }
  if (key === "auto_scroll" && S.settings.auto_scroll !== false) { stick = true; scrollDown(true); }
  if (key === "show_metrics") { applyMetricsVisibility(); if (S.settings.show_metrics !== false) stats(); }
  if (key === "suggestions_enabled") {
    S.suggestions = [];
    if (S.settings.suggestions_enabled !== false) loadSuggestions();
  }
  if (["display_name", "suggestions_enabled", "time_format", "timezone"].includes(key)) {
    if (S.view === "chat" && !S.controller) renderChat();
    else if (S.view === "tasks") { refreshTaskList(); refreshReminders(); }
    else if (S.view === "usage") showUsage();
    else if (S.view === "task") showTask(S.taskId);
  }
}
function persistGeneralPreference(key, value) {
  const previous = S.settings[key]; S.settings[key] = value; generalPreferenceEffects(key);
  const request = generalPreferenceQueue.catch(() => {}).then(async () => {
    try {
      const saved = await api("/api/settings", { method: "PUT", body: { [key]: value } });
      S.settings[key] = saved[key]; generalPreferenceEffects(key);
    } catch (err) {
      if (S.settings[key] === value) S.settings[key] = previous;
      generalPreferenceEffects(key); throw err;
    }
  });
  generalPreferenceQueue = request;
  return request;
}

function timezoneOptions() {
  const current = S.settings.timezone || "", here = deviceTz();
  let zones = typeof Intl.supportedValuesOf === "function" ? Intl.supportedValuesOf("timeZone") : [];
  zones = [...new Set([...zones, here, "UTC", current].filter(Boolean))].sort();
  return `<option value="" ${!current ? "selected" : ""}>Server default (${esc(S.settings.server_timezone || "UTC")})</option>`
    + zones.map(z => `<option value="${esc(z)}" ${z === current ? "selected" : ""}>${esc(z.replace(/_/g, " "))}</option>`).join("");
}

function generalTab(p) {
  p.innerHTML = `
    <div class="sec"><div class="line"><span class="lbl">Theme</span>
      <div class="seg" id="themeSeg">${["system", "dark", "light"].map(v => `<button data-v="${v}" class="${prefs.theme === v ? "on" : ""}">${v[0].toUpperCase() + v.slice(1)}</button>`).join("")}</div></div></div>
    <div class="sec"><label for="displayNamePref">Display name</label><input class="field" id="displayNamePref" maxlength="64" placeholder="${esc(S.user.username)}" value="${esc(S.settings.display_name || "")}" autocomplete="nickname"></div>
    <div class="sec"><div class="line"><label for="defaultModelPref">Default model</label><select class="field preference-select form-model-select" id="defaultModelPref">${modelSelectOptions({ connection_id: S.settings.default_connection_id, model: S.settings.default_model })}</select></div></div>
    <div class="sec"><div class="line"><div><span class="lbl" id="systemTasksPrefLabel">System tasks</span><div class="sub" style="margin:0">Let a model write chat titles and suggestions, and save memories, in the background. When off, chats are named after your first message.</div></div><button class="switch ${S.settings.system_tasks !== false ? "on" : ""}" id="systemTasksPref" role="switch" aria-checked="${S.settings.system_tasks !== false}" aria-labelledby="systemTasksPrefLabel"></button></div></div>
    <div class="sec" id="systemModelSec" ${S.settings.system_tasks === false ? "hidden" : ""}><div class="line"><div><label for="systemModelPref">System model</label><div class="sub" style="margin:0">Writes chat titles, suggestions and automatic memories</div></div><select class="field preference-select form-model-select" id="systemModelPref"></select></div></div>
    <div class="sec"><div class="line"><div><label for="helperModelPref">Helper model</label><div class="sub" style="margin:0">Runs the helpers coding agents start to read and search. Falls back to the session's model when it can't be reached.</div></div><select class="field preference-select form-model-select" id="helperModelPref"></select></div></div>
    <div class="sec"><div class="line"><div><label for="backupModelPref">Backup model</label><div class="sub" style="margin:0">Takes over in chats, tasks and coding sessions when your model can't be reached or fails before it starts replying. If you pick a cloud model, those conversations are sent to it. Not used in incognito.</div></div><select class="field preference-select form-model-select" id="backupModelPref"></select></div></div>
    <div class="sec"><div class="line"><label for="defaultReasoningPref">Default reasoning</label><select class="field preference-select" id="defaultReasoningPref">${REASONING_LEVELS.map((level,i) => `<option value="${level}" ${level === (S.settings.default_reasoning || "off") ? "selected" : ""}>${REASONING_NAMES[i]}</option>`).join("")}</select></div></div>
    <div class="sec"><span class="lbl">Default tools</span>${[["defaultWebPref","default_web","Search"],["defaultAppsPref","default_apps","Apps"]].map(([id,key,label]) => `<div class="line preference-line"><span id="${id}Label">${label}</span><button class="switch ${S.settings[key] !== false ? "on" : ""}" id="${id}" role="switch" aria-checked="${S.settings[key] !== false}" aria-labelledby="${id}Label"></button></div>`).join("")}</div>
    ${[["autoScrollPref","auto_scroll","Auto-scroll to new messages"],["autoPreviewPref","auto_preview","Open web page previews automatically"],["suggestionsPref","suggestions_enabled","Personalized suggestions"],["metricsPref","show_metrics","Show system metrics (CPU, RAM, GPU)"]].map(([id,key,label]) => `<div class="sec"><div class="line"><span class="lbl" id="${id}Label">${label}</span><button class="switch ${S.settings[key] !== false ? "on" : ""}" id="${id}" role="switch" aria-checked="${S.settings[key] !== false}" aria-labelledby="${id}Label"></button></div></div>`).join("")}
    <div class="sec"><div class="line"><label for="timeFormatPref">Time format</label><select class="field preference-select" id="timeFormatPref">${[["system","Automatic"],["12h","12-hour"],["24h","24-hour"]].map(([value,label]) => `<option value="${value}" ${value === (S.settings.time_format || "system") ? "selected" : ""}>${label}</option>`).join("")}</select></div></div>
    <div class="sec"><div class="line"><div><label for="timezonePref">Time zone</label>${!S.settings.timezone && S.settings.server_timezone !== deviceTz() ? `<div class="sub" style="margin:0">This device is in ${esc(deviceTz())}</div>` : ""}</div><select class="field preference-select" id="timezonePref">${timezoneOptions()}</select></div></div>
    <div class="sec"><div class="line"><span class="lbl" id="tokenSpeedLabel">Show token speed (tok/s)</span><button class="switch ${prefs.showTokenSpeed ? "on" : ""}" id="tokenSpeedToggle" role="switch" aria-checked="${!!prefs.showTokenSpeed}" aria-labelledby="tokenSpeedLabel"></button></div></div>
    <div class="sec"><label for="customInstr">Custom instructions</label>
      
      <textarea class="field" id="customInstr" placeholder="e.g. I'm a software developer in Ashburn. Keep answers short and use bullet points."></textarea></div>
    <div class="sec"><div class="line"><div><span class="lbl">Creativity</span><div class="sub" style="margin:0">Temperature: <span id="tempVal"></span></div></div>
      <input type="range" id="temp" min="0" max="1.5" step="0.05"></div></div>
    <div class="sec"><details class="device-notifications"><summary>${icon("bell")}<span>Phone & laptop notifications</span><svg class="i chev"><use href="#i-chev"/></svg></summary><div id="deviceNotifPanel" style="padding-top:14px">Loading…</div></details></div>
    <div class="sec"><div class="line"><div><span class="lbl">Delete all chats</span></div>
      <button class="btn danger sm" id="clearAll">Delete all</button></div></div>`;
  const defaultModel = $("defaultModelPref");
  ensureConnectionModels().then(() => { if (defaultModel.isConnected) defaultModel.innerHTML = modelSelectOptions({ connection_id: S.settings.default_connection_id, model: S.settings.default_model }); });
  defaultModel.onchange = async () => {
    const [connection_id, model] = defaultModel.value === "local" ? [null, ""] : JSON.parse(defaultModel.value);
    defaultModel.disabled = true;
    try { S.settings = await api("/api/settings", { method: "PUT", body: { default_connection_id: connection_id, default_model: model } }); }
    catch (err) { toast(err.message); defaultModel.innerHTML = modelSelectOptions({ connection_id: S.settings.default_connection_id, model: S.settings.default_model }); }
    finally { defaultModel.disabled = false; }
  };
  // Model for titles and suggestions; "Automatic" uses each chat's model.
  const systemModel = $("systemModelPref");
  const systemOptions = () => `<option value="auto" ${S.settings.system_connection_id == null ? "selected" : ""}>Automatic (same as the chat)</option>` +
    modelSelectOptions({ connection_id: S.settings.system_connection_id, model: S.settings.system_model }).replace(/^<option value="local"[^]*?<\/option>/, "");
  systemModel.innerHTML = systemOptions();
  ensureConnectionModels().then(() => { if (systemModel.isConnected) systemModel.innerHTML = systemOptions(); });
  systemModel.onchange = async () => {
    const [connection_id, model] = systemModel.value === "auto" ? [null, ""] : JSON.parse(systemModel.value);
    systemModel.disabled = true;
    try { S.settings = await api("/api/settings", { method: "PUT", body: { system_connection_id: connection_id, system_model: model } }); }
    catch (err) { toast(err.message); }
    finally { systemModel.innerHTML = systemOptions(); systemModel.disabled = false; }
  };
  // Model for coding agents' helpers; "Same as the session" uses the session's model.
  const helperModel = $("helperModelPref");
  const helperOptions = () => `<option value="auto" ${S.settings.helper_connection_id == null ? "selected" : ""}>Same as the session</option>` +
    modelSelectOptions({ connection_id: S.settings.helper_connection_id, model: S.settings.helper_model }).replace(/^<option value="local"[^]*?<\/option>/, "");
  helperModel.innerHTML = helperOptions();
  ensureConnectionModels().then(() => { if (helperModel.isConnected) helperModel.innerHTML = helperOptions(); });
  helperModel.onchange = async () => {
    const [connection_id, model] = helperModel.value === "auto" ? [null, ""] : JSON.parse(helperModel.value);
    helperModel.disabled = true;
    try { S.settings = await api("/api/settings", { method: "PUT", body: { helper_connection_id: connection_id, helper_model: model } }); }
    catch (err) { toast(err.message); }
    finally { helperModel.innerHTML = helperOptions(); helperModel.disabled = false; }
  };
  const backupModel = $("backupModelPref");
  const backupOptions = () => `<option value="none" ${S.settings.backup_connection_id == null ? "selected" : ""}>None</option>` +
    modelSelectOptions({ connection_id: S.settings.backup_connection_id, model: S.settings.backup_model }).replace(/^<option value="local"[^]*?<\/option>/, "");
  backupModel.innerHTML = backupOptions();
  ensureConnectionModels().then(() => { if (backupModel.isConnected) backupModel.innerHTML = backupOptions(); });
  backupModel.onchange = async () => {
    const [connection_id, model] = backupModel.value === "none" ? [null, ""] : JSON.parse(backupModel.value);
    backupModel.disabled = true;
    try { S.settings = await api("/api/settings", { method: "PUT", body: { backup_connection_id: connection_id, backup_model: model } }); }
    catch (err) { toast(err.message); }
    finally { backupModel.innerHTML = backupOptions(); backupModel.disabled = false; }
  };
  for (const [id, key] of [["displayNamePref","display_name"],["defaultReasoningPref","default_reasoning"],["timeFormatPref","time_format"],["timezonePref","timezone"]]) {
    const input = $(id);
    input.onchange = async () => {
      input.disabled = true;
      try { await persistGeneralPreference(key, key === "display_name" ? input.value.trim() : input.value); }
      catch (err) { toast(err.message); }
      finally { input.value = S.settings[key] || (key === "time_format" ? "system" : key === "default_reasoning" ? "off" : ""); input.disabled = false; }
    };
  }
  for (const [id, key] of [["defaultWebPref","default_web"],["defaultAppsPref","default_apps"],["autoScrollPref","auto_scroll"],["autoPreviewPref","auto_preview"],["suggestionsPref","suggestions_enabled"],["metricsPref","show_metrics"],["systemTasksPref","system_tasks"]]) {
    const button = $(id);
    button.onclick = async () => {
      button.disabled = true;
      const enabled = S.settings[key] === false;
      button.classList.toggle("on", enabled); button.setAttribute("aria-checked", String(enabled));
      try { await persistGeneralPreference(key, enabled); }
      catch (err) { toast(err.message); }
      finally { button.classList.toggle("on", S.settings[key] !== false); button.setAttribute("aria-checked", String(S.settings[key] !== false)); button.disabled = false; paintSystemTasks(); }
    };
  }
  // Suggestions and the System model only matter while system tasks are on.
  function paintSystemTasks() {
    const on = S.settings.system_tasks !== false;
    $("systemModelSec").hidden = !on;
    $("suggestionsPref").disabled = !on;
    $("suggestionsPref").title = on ? "" : "Turn on system tasks to get suggestions";
  }
  paintSystemTasks();
  const save = () => api("/api/settings", { method: "PUT", body: S.settings }).then(s => S.settings = s).catch(e => toast(e.message));
  $("customInstr").value = S.settings.custom || "";
  $("customInstr").onchange = () => { S.settings.custom = $("customInstr").value; save(); };
  $("temp").value = S.settings.temp; $("tempVal").textContent = S.settings.temp;
  $("temp").oninput = (e) => { S.settings.temp = parseFloat(e.target.value); $("tempVal").textContent = S.settings.temp; };
  $("temp").onchange = save;
  p.querySelectorAll("#themeSeg button").forEach(b => b.onclick = () => { prefs.theme = b.dataset.v; savePrefs(); applyTheme(); generalTab(p); });
  $("tokenSpeedToggle").onclick = () => {
    prefs.showTokenSpeed = !prefs.showTokenSpeed; savePrefs();
    document.documentElement.classList.toggle("show-token-speed", prefs.showTokenSpeed);
    $("tokenSpeedToggle").classList.toggle("on", prefs.showTokenSpeed);
    $("tokenSpeedToggle").setAttribute("aria-checked", String(prefs.showTokenSpeed));
  };
  deviceNotificationPanel($("deviceNotifPanel"));
  $("clearAll").onclick = async () => {
    if (!await confirmAction("Delete all chats? This can't be undone.")) return;
    await api("/api/chats", { method: "DELETE" }); closeSettings(); await loadChats(); go("#");
  };
}

async function deviceNotificationPanel(panel) {
  try {
    let config = await api("/api/notifications/devices");
    if (!panel.isConnected) return;
    panel.innerHTML = `<ol class="device-steps"><li>Install <a href="https://docs.ntfy.sh/subscribe/phone/" target="_blank" rel="noopener">ntfy on your phone</a> and allow notifications.</li><li>Subscribe using server <strong>https://ntfy.sh</strong> and this topic:<div class="row" style="margin-top:8px"><input class="field" id="deviceTopic" aria-label="Notification topic" readonly value="${esc(config.topic)}"><button class="btn ghost sm" id="copyDeviceTopic">Copy</button></div></li><li>On your laptop, <a href="https://ntfy.sh/${encodeURIComponent(config.topic)}" target="_blank" rel="noopener noreferrer">open this topic</a>, allow notifications, and enable background notifications. Keep your browser or the installed ntfy web app running.</li></ol>
      <p class="sub">Sent through ntfy.sh. Anyone with this topic can read or publish notifications. Keep it secret and keep encore running.</p>
      <label class="device-check"><input type="checkbox" id="deviceEnabled" ${config.enabled ? "checked" : ""}> Enable phone & laptop notifications</label>
      <label class="device-check"><input type="checkbox" id="devicePreview" ${config.include_preview ? "checked" : ""}> Include a short task-result preview</label>
      <label for="deviceBase" style="margin-top:14px;display:block">encore address (optional)</label><input class="field" id="deviceBase" value="${esc(config.base_url)}" placeholder="https://your-encore-address"><p class="sub">Use an address your devices can reach.</p>
      <div class="row"><button class="btn sm" id="saveDeviceNotif">Save</button><button class="btn ghost sm" id="testDeviceNotif" ${config.enabled ? "" : "disabled"}>Send test</button></div><div class="meta" id="deviceNotifStatus" role="status" style="margin-top:10px"></div>`;
    $("copyDeviceTopic").onclick = async () => {
      try { await copyText(config.topic); $("deviceNotifStatus").textContent = "Topic copied."; }
      catch { $("deviceTopic").select(); $("deviceNotifStatus").textContent = "Press Ctrl+C to copy the selected topic."; }
    };
    $("saveDeviceNotif").onclick = async () => {
      const button = $("saveDeviceNotif"); button.disabled = true;
      try {
        config = await api("/api/notifications/devices", { method:"PUT", body: { enabled:$("deviceEnabled").checked, include_preview:$("devicePreview").checked, base_url:$("deviceBase").value.trim() } });
        $("testDeviceNotif").disabled = !config.enabled;
        $("deviceNotifStatus").textContent = config.enabled ? "Enabled. Send a test after subscribing on your devices." : "Device notifications disabled.";
      } catch (err) { $("deviceNotifStatus").textContent = err.message; }
      finally { button.disabled = false; }
    };
    $("testDeviceNotif").onclick = async () => {
      const button = $("testDeviceNotif"); button.disabled = true;
      try { await api("/api/notifications/devices/test", { body:{} }); $("deviceNotifStatus").textContent = "ntfy accepted the test. Check your subscribed devices."; }
      catch (err) { $("deviceNotifStatus").textContent = err.message; }
      finally { button.disabled = !config.enabled; }
    };
  } catch (err) { if (panel.isConnected) panel.textContent = err.message; }
}

const MCP_EXAMPLES = `Examples (stdio — needs Node.js for npx):
  npx -y @modelcontextprotocol/server-filesystem C:\\Users\\you\\Documents
  npx -y @modelcontextprotocol/server-memory
Remote (http): https://your-server.example.com/mcp`;

async function connectorsTab(p) {
  const admin = !!S.user.is_admin;
  p.innerHTML = `<div class="sec"><span class="lbl">Connectors (MCP)</span>
    <div class="sub">${admin ? "Tools from connected apps. On Automatic, most run right away, and ones that delete, interrupt or send something ask first. Encore also checks what each call does, so a tool that usually runs may still ask." : "Only admins can manage connectors."}</div>
    ${admin ? `<div class="row" style="gap:8px"><button class="btn sm" id="addConn">${icon("plus")} Add connector</button><button class="btn ghost sm" id="importConn">Import JSON</button></div>` : ""}
    <div id="connForm"></div></div><div id="connList"><div class="empty-note"><span class="spin"></span></div></div>`;
  p.querySelectorAll(".btn svg.i").forEach(s => { s.style.width = s.style.height = "15px"; s.style.verticalAlign = "-3px"; });
  if (admin) {
    $("addConn").onclick = () => connForm(null);
    $("importConn").onclick = importForm;
  }
  await refreshConns();
}

const openPermissions = new Set();
function permissionSummary(c) {
  const count = f => c.tools.filter(f).length;
  const asks = count(t => t.mode === "ask" || (t.mode === "auto" && t.asks)), blocked = count(t => t.mode === "block");
  return `Tool permissions <span class="faint">· ${asks} ask first${blocked ? ` · ${blocked} blocked` : ""}</span>`;
}
function toolPermissions(c) {
  const rank = t => t.mode !== "auto" ? 0 : t.asks ? 1 : 2;
  const rows = [...c.tools].sort((a, b) => rank(a) - rank(b) || a.name.localeCompare(b.name));
  return `<details class="tool-perms" ${openPermissions.has(c.id) ? "open" : ""}><summary>${icon("chev", "chev")}<span data-perm-summary>${permissionSummary(c)}</span></summary>
    ${rows.length > 10 ? `<input class="field" data-perm-filter placeholder="Filter tools" aria-label="Filter tools">` : ""}
    <div class="perm-list">${rows.map(t => `<label class="perm-row" title="${esc(t.description)}"><span>${esc(t.name)}</span>
      <select class="field" data-perm="${esc(t.name)}">${[["auto", `Automatic (${t.asks ? "asks" : "runs"})`], ["allow", "Always allow"], ["ask", "Always ask"], ["block", "Block"]]
        .map(([v, label]) => `<option value="${v}" ${t.mode === v ? "selected" : ""}>${label}</option>`).join("")}</select></label>`).join("")}</div></details>`;
}
function wireToolPermissions(root, list) {
  root.querySelectorAll(".tool-perms").forEach(det => {
    const c = list.find(x => x.id == det.closest(".conn").dataset.id);
    det.addEventListener("toggle", () => openPermissions[det.open ? "add" : "delete"](c.id));
    const filter = det.querySelector("[data-perm-filter]");
    if (filter) filter.oninput = () => {
      const q = filter.value.trim().toLowerCase();
      det.querySelectorAll(".perm-row").forEach(r => r.hidden = !r.querySelector("select").dataset.perm.toLowerCase().includes(q));
    };
    det.querySelectorAll("[data-perm]").forEach(select => select.onchange = async () => {
      const tool = c.tools.find(t => t.name === select.dataset.perm);
      select.disabled = true;
      try {
        await api(`/api/mcp/${c.id}/permissions`, { method: "PUT", body: { tool: tool.name, mode: select.value } });
        tool.mode = select.value;
        det.querySelector("[data-perm-summary]").innerHTML = permissionSummary(c);
      } catch (e) { select.value = tool.mode; toast(e.message); }
      select.disabled = false;
    });
  });
}

async function refreshConns() {
  const el = $("connList"); if (!el) return;
  const list = await api("/api/mcp").catch(e => { toast(e.message); return []; });
  const admin = !!S.user.is_admin;
  S.conns = list;
  el.innerHTML = list.length ? list.map(c => `
    <div class="conn" data-id="${c.id}"><div class="row">
      ${admin ? `<button class="switch ${c.enabled ? "on" : ""}" data-a="toggle" title="${c.enabled ? "Disable" : "Enable"}"></button>` : ""}
      <div class="grow"><div class="ttl">${esc(c.name)} <span class="meta">· ${esc(c.transport)}</span></div>
        <div class="meta">${c.status === "connected" ? `<span style="color:var(--green)">● Connected</span> · ${c.tools.length} tool${c.tools.length === 1 ? "" : "s"}` :
          c.status === "error" ? `<span style="color:var(--red)">● Error</span>` : c.status === "starting" ? `<span class="spin"></span> Connecting…` : "○ Disabled"}</div>
        ${admin ? `<div class="mono">${esc(c.transport === "stdio" ? c.command : c.url)}</div>` : ""}</div>
      ${admin ? `<button class="icon-btn" data-a="restart" title="Reconnect">${icon("redo")}</button>
        <button class="icon-btn" data-a="edit" title="Edit">${icon("edit")}</button>
        <button class="icon-btn" data-a="del" title="Remove">${icon("trash")}</button>` : ""}</div>
      ${c.error ? `<div class="cerr">${esc(c.error)}</div>` : ""}
      ${!c.tools.length ? "" : admin ? toolPermissions(c) : `<div class="tools">${c.tools.map(t => `<span title="${esc(t.description)}">${esc(t.name)}</span>`).join("")}</div>`}
    </div>`).join("") : `<div class="empty-note">No connectors yet.</div>`;
  wireToolPermissions(el, list);
  el.querySelectorAll("[data-a]").forEach(b => b.onclick = async () => {
    const c = list.find(x => x.id == b.closest(".conn").dataset.id);
    const a = b.dataset.a;
    try {
      if (a === "edit") return connForm(c);
      b.disabled = true;
      if (a === "restart") { b.innerHTML = '<span class="spin"></span>'; await api(`/api/mcp/${c.id}/restart`, { body: {} }); }
      if (a === "toggle") { await api(`/api/mcp/${c.id}`, { method: "PUT", body: connBody(c, { enabled: !c.enabled }) }); }
      if (a === "del") { if (!await confirmAction(`Remove connector "${c.name}"?`)) { b.disabled = false; return; } await api(`/api/mcp/${c.id}`, { method: "DELETE" }); }
    } catch (e) { toast(e.message); }
    refreshConns(); health();
  });
}
function connBody(c, over = {}) {
  return { name: c.name, transport: c.transport, command: c.command, url: c.url, env: c.env || {}, headers: c.headers || {}, enabled: !!c.enabled, ...over };
}
const kvText = (o, sep) => Object.entries(o || {}).map(([k, v]) => `${k}${sep}${v}`).join("\n");
function parseKv(text, sep) {
  const o = {};
  for (const line of text.split("\n")) { const i = line.indexOf(sep); if (i > 0) o[line.slice(0, i).trim()] = line.slice(i + 1).trim(); }
  return o;
}
function connForm(c) {
  const el = $("connForm");
  el.innerHTML = `<div class="card" style="margin-top:12px"><div class="form-grid">
    <div class="inline"><div><label>Name</label><input class="field" id="cfName" value="${esc(c?.name || "")}" placeholder="files"></div>
      <div><label>Type</label><select class="field" id="cfType"><option value="stdio">Local command (stdio)</option><option value="http">Remote URL (HTTP)</option><option value="sse">Remote URL (SSE, legacy)</option></select></div></div>
    <div id="cfCmdBox"><label>Command</label><input class="field mono" id="cfCmd" value="${esc(c?.command || "")}" placeholder="npx -y @modelcontextprotocol/server-memory">
      <label style="margin-top:10px">Environment variables <span class="meta">(optional, KEY=value per line)</span></label><textarea class="field mono" id="cfEnv" style="min-height:60px">${esc(kvText(c?.env, "="))}</textarea></div>
    <div id="cfUrlBox"><label>URL</label><input class="field mono" id="cfUrl" value="${esc(c?.url || "")}" placeholder="https://example.com/mcp">
      <label style="margin-top:10px">Headers <span class="meta">(optional, e.g. Authorization: Bearer …)</span></label><textarea class="field mono" id="cfHdr" style="min-height:60px">${esc(kvText(c?.headers, ": "))}</textarea></div>
    <div class="meta" style="white-space:pre-wrap">${esc(MCP_EXAMPLES)}</div>
    <div class="row" style="justify-content:flex-end;gap:8px"><button class="btn ghost sm" id="cfCancel">Cancel</button><button class="btn sm" id="cfSave">${c ? "Save & reconnect" : "Add & connect"}</button></div>
    <div class="err" id="cfErr"></div></div></div>`;
  $("cfType").value = c?.transport || "stdio";
  const sync = () => { const t = $("cfType").value; $("cfCmdBox").hidden = t !== "stdio"; $("cfUrlBox").hidden = t === "stdio"; };
  $("cfType").onchange = sync; sync();
  $("cfCancel").onclick = () => el.innerHTML = "";
  $("cfSave").onclick = async () => {
    const body = { name: $("cfName").value.trim(), transport: $("cfType").value, command: $("cfCmd").value.trim(),
      env: parseKv($("cfEnv").value, "="), url: $("cfUrl").value.trim(), headers: parseKv($("cfHdr").value, ":"), enabled: true };
    $("cfSave").disabled = true; $("cfSave").innerHTML = '<span class="spin"></span> Connecting…';
    try {
      const r = c ? await api(`/api/mcp/${c.id}`, { method: "PUT", body }) : await api("/api/mcp", { body });
      el.innerHTML = "";
      toast(r.status === "connected" ? `${r.name} connected — ${r.tools.length} tools` : `${r.name}: ${r.error || r.status}`);
    } catch (e) { $("cfErr").textContent = e.message; $("cfSave").disabled = false; $("cfSave").textContent = "Try again"; return; }
    refreshConns(); health();
  };
  $("cfName").focus();
}
function importForm() {
  const el = $("connForm");
  el.innerHTML = `<div class="card" style="margin-top:12px"><div class="form-grid">
    <div><label>Paste an <span class="mono">mcpServers</span> config (the format used by Claude Desktop, Cursor, VS Code…)</label>
    <textarea class="field mono" id="imJson" style="min-height:160px" placeholder='{
  "mcpServers": {
    "memory": { "command": "npx", "args": ["-y", "@modelcontextprotocol/server-memory"] },
    "remote": { "url": "https://example.com/mcp" }
  }
}'></textarea></div>
    <div class="row" style="justify-content:flex-end;gap:8px"><button class="btn ghost sm" id="imCancel">Cancel</button><button class="btn sm" id="imGo">Import</button></div>
    <div class="err" id="imErr"></div></div></div>`;
  $("imCancel").onclick = () => el.innerHTML = "";
  $("imGo").onclick = async () => {
    let data; try { data = JSON.parse($("imJson").value); } catch { $("imErr").textContent = "That isn't valid JSON"; return; }
    $("imGo").disabled = true; $("imGo").innerHTML = '<span class="spin"></span> Connecting…';
    try {
      const r = await api("/api/mcp/import", { body: data });
      el.innerHTML = "";
      toast(`Imported ${r.added.length}${r.skipped.length ? `, skipped ${r.skipped.length} (${r.skipped.join(", ")})` : ""}`);
    } catch (e) { $("imErr").textContent = e.message; $("imGo").disabled = false; $("imGo").textContent = "Import"; return; }
    refreshConns(); health();
  };
}

function qrSvg(rows) {
  const size = rows.length + 8;
  const path = rows.map((row, y) => [...row].map((c, x) => c === "1" ? `M${x + 4} ${y + 4}h1v1h-1z` : "").join("")).join("");
  return `<svg class="qr" viewBox="0 0 ${size} ${size}" role="img" aria-label="QR code for your authenticator app" shape-rendering="crispEdges"><path fill="#fff" d="M0 0h${size}v${size}H0z"/><path fill="#000" d="${path}"/></svg>`;
}

async function twoFactorSection() {
  const el = $("twoFactor"); if (!el) return;
  let state;
  try { state = await api("/api/auth/2fa"); } catch (e) { el.textContent = e.message; return; }
  const run = async (button, action) => {
    button.disabled = true; $("tfErr").textContent = "";
    try { await action(); } catch (e) { if ($("tfErr")) $("tfErr").textContent = e.message; }
    finally { button.disabled = false; }
  };
  const showCodes = (codes, title) => {
    el.innerHTML = `<div class="sub">${title} Save these recovery codes somewhere other than your phone. Each one works once in place of a code from your app, and they won't be shown again.</div>
      <div class="codes">${codes.map(c => `<span>${esc(c)}</span>`).join("")}</div>
      <div class="row" style="gap:8px;margin-top:10px"><button class="btn ghost sm" id="tfCopy">Copy</button><button class="btn sm" id="tfDone">I've saved them</button></div>`;
    $("tfCopy").onclick = () => copyCommand($("tfCopy"), codes.join("\n"), "Copied");
    $("tfDone").onclick = twoFactorSection;
  };
  if (state.enabled) {
    el.innerHTML = `<div class="sub">On. Logging in needs your password and a code from your authenticator app. ${state.codes_left} recovery code${state.codes_left === 1 ? "" : "s"} left.</div>
      <form class="form-grid" id="tfForm" style="max-width:360px">
        <input class="field" type="password" id="tfPass" placeholder="Current password" autocomplete="current-password" required>
        <input class="field" id="tfCode" placeholder="Code from your app" autocomplete="one-time-code" autocapitalize="off" maxlength="60" required>
        <div class="row" style="gap:8px"><button class="btn sm" id="tfNew">New recovery codes</button><button class="btn danger sm" id="tfOff">Turn off</button></div>
        <div class="err" id="tfErr" role="status"></div></form>`;
    $("tfForm").onsubmit = event => {
      event.preventDefault();
      const off = event.submitter === $("tfOff"), body = { password: $("tfPass").value, code: $("tfCode").value };
      run(event.submitter || $("tfNew"), async () => {
        const res = await api(`/api/auth/2fa/${off ? "disable" : "codes"}`, { body });
        if (off) { toast("Two-factor login is off"); twoFactorSection(); } else showCodes(res.codes, "Your old recovery codes no longer work.");
      });
    };
    return;
  }
  el.innerHTML = `<div class="sub">Ask for a code from an authenticator app as well as your password, so a stolen password isn't enough to get in.</div>
    <form class="form-grid" id="tfForm" style="max-width:360px">
      <input class="field" type="password" id="tfPass" placeholder="Current password" autocomplete="current-password" required>
      <div><button class="btn sm" id="tfStart">Set up</button></div><div class="err" id="tfErr" role="status"></div></form>`;
  $("tfForm").onsubmit = event => {
    event.preventDefault();
    run($("tfStart"), async () => {
      const setup = await api("/api/auth/2fa/start", { body: { password: $("tfPass").value } });
      el.innerHTML = `<div class="sub">Scan this with an authenticator app, or type in the key. Then enter the code it shows.</div>
        <form class="form-grid" id="tfForm" style="max-width:360px">${qrSvg(setup.qr)}
          <div class="key-text">${esc(setup.secret.match(/.{1,4}/g).join(" "))}</div>
          <input class="field" id="tfCode" placeholder="6-digit code" inputmode="numeric" autocomplete="one-time-code" maxlength="10" required>
          <div class="row" style="gap:8px"><button class="btn sm" id="tfOn">Turn on</button><button class="btn ghost sm" type="button" id="tfCancel">Cancel</button></div>
          <div class="err" id="tfErr" role="status"></div></form>`;
      $("tfCancel").onclick = twoFactorSection;
      $("tfForm").onsubmit = e => {
        e.preventDefault();
        run($("tfOn"), async () => {
          showCodes((await api("/api/auth/2fa/enable", { body: { code: $("tfCode").value } })).codes, "Two-factor login is on, and your other devices were logged out.");
          sessionsSection();
        });
      };
      $("tfCode").focus();
    });
  };
}

function deviceName(agent) {
  const pick = pairs => pairs.find(([, test]) => test.test(agent))?.[0];
  const browser = pick([["Edge", /Edg(e|A|iOS)?\//], ["Opera", /OPR\//], ["Samsung Internet", /SamsungBrowser/], ["Firefox", /Firefox\/|FxiOS/], ["Chrome", /Chrome\/|CriOS/], ["Safari", /Safari\//]]);
  const system = pick([["iPhone", /iPhone/], ["iPad", /iPad/], ["Android", /Android/], ["Windows", /Windows/], ["Mac", /Macintosh/], ["ChromeOS", /CrOS/], ["Linux", /Linux/]]);
  return browser && system ? `${browser} on ${system}` : browser || system || "Unknown device";
}

async function sessionsSection() {
  const el = $("sessions"); if (!el) return;
  let list;
  try { list = await api("/api/auth/sessions"); } catch (e) { el.textContent = e.message; return; }
  el.innerHTML = list.map(s => `<div class="conn row" style="padding:8px 12px"><div class="grow"><div>${esc(deviceName(s.agent))}</div>
      <div class="meta">${s.current ? "This device" : `Last used ${ago(s.last_seen)}`}${s.ip ? ` · ${esc(s.ip)}` : ""} · logged in ${fmtTime(s.created)}</div></div>
      ${s.current ? "" : `<button class="btn ghost sm" data-end="${esc(s.id)}">Log out</button>`}</div>`).join("") +
    (list.length > 2 ? `<button class="btn ghost sm" id="endOthers">Log out all other devices</button>` : "");
  const end = async path => { try { await api(path, { method: "DELETE" }); } catch (e) { toast(e.message); } sessionsSection(); };
  el.querySelectorAll("[data-end]").forEach(b => b.onclick = () => { b.disabled = true; end(`/api/auth/sessions/${b.dataset.end}`); });
  if ($("endOthers")) $("endOthers").onclick = async () => { if (await confirmAction("Log out all other devices? They'll need your password to get back in.")) end("/api/auth/sessions"); };
}

const fileSize = n => n < 1e6 ? `${Math.max(1, Math.round(n / 1e3))} KB` : n < 1e9 ? `${(n / 1e6).toFixed(1)} MB` : `${(n / 1e9).toFixed(2)} GB`;

async function backupsSection() {
  const el = $("backups"); if (!el) return;
  let state;
  try { state = await api("/api/backups"); } catch (e) { el.textContent = e.message; return; }
  const { backups, pending, errors, confirmed } = state;
  el.innerHTML = `<div class="sub">Encore saves a copy of its database every night and keeps the last 7 on this server. Download one now and then too, in case the server's disk fails: a download also includes generated images.</div>
    ${errors.backup ? `<div class="err">The last nightly backup failed: ${esc(errors.backup)}</div>` : ""}
    ${errors.restore ? `<div class="err">The restore didn't work, so nothing was changed: ${esc(errors.restore)}</div>` : ""}
    ${pending ? `<div class="conn row"><div class="grow"><div>Restart Encore to finish restoring</div><div class="meta">From ${esc(pending.source || "a backup")}. Anything you do before restarting will be replaced.</div></div><button class="btn ghost sm" id="bkCancel">Cancel</button></div>` : ""}
    <div>${backups.map(b => `<div class="conn row" style="padding:8px 12px"><div class="grow"><div>${fmtTime(b.created)}</div>
      <div class="meta">${b.kind === "nightly" ? "Nightly" : "Before a restore"} · ${fileSize(b.size)}</div></div>
      ${confirmed ? `<button class="btn ghost sm" data-restore="${esc(b.name)}">Restore</button>` : ""}</div>`).join("") || `<div class="sub">No backups yet. The first one is made after 3 AM.</div>`}</div>
    ${confirmed ? `<div class="row" style="gap:8px;margin-top:10px"><button class="btn sm" id="bkDownload">Download a backup</button><button class="btn ghost sm" id="bkUpload">Restore from a file</button><input type="file" id="bkFile" accept=".zip,application/zip" hidden></div>
      <div class="meta" style="margin-top:8px">A backup holds everyone's chats and saved API keys, so keep it private.</div>`
      : `<form class="row" id="bkForm" style="gap:8px;max-width:420px;margin-top:10px"><input class="field" type="password" id="bkPass" placeholder="Enter your password to download or restore" autocomplete="current-password" required><button class="btn sm" id="bkGo">Continue</button></form>`}
    <div class="err" id="bkErr" role="status"></div>`;
  const run = async (button, label, action) => {
    const text = button.textContent; button.disabled = true; button.textContent = label; $("bkErr").textContent = "";
    try { await action(); } catch (e) { if ($("bkErr")) $("bkErr").textContent = e.message; }
    finally { button.disabled = false; button.textContent = text; }
  };
  const warning = "Everything goes back to how it was then, for every user: chats, tasks, passwords, two-factor settings and paired devices. Encore saves a copy of the current data first, and everyone has to log in again.";
  if (pending) $("bkCancel").onclick = () => run($("bkCancel"), "Cancelling…", async () => { await api("/api/backups/restore", { method: "DELETE" }); backupsSection(); });
  if (!confirmed) {
    $("bkForm").onsubmit = event => {
      event.preventDefault();
      run($("bkGo"), "Checking…", async () => { await api("/api/backups/confirm", { body: { password: $("bkPass").value } }); backupsSection(); });
    };
    return;
  }
  $("bkDownload").onclick = () => run($("bkDownload"), "Preparing…", async () => {
    await api("/api/backups/download", { body: {} });
    const a = document.createElement("a"); a.href = "/api/backups/download"; a.download = "";
    document.body.appendChild(a); a.click(); a.remove();
  });
  $("bkUpload").onclick = () => $("bkFile").click();
  $("bkFile").onchange = async () => {
    const file = $("bkFile").files[0]; $("bkFile").value = "";
    if (!file || !await confirmAction(`Restore ${file.name}? ${warning}`)) return;
    run($("bkUpload"), "Checking the file…", async () => {
      const r = await fetch("/api/backups/upload", { method: "POST", headers: { "Content-Type": "application/zip" }, body: file });
      if (!r.ok) throw new Error((await r.json().catch(() => ({}))).detail || `Error ${r.status}`);
      backupsSection();
    });
  };
  el.querySelectorAll("[data-restore]").forEach(b => b.onclick = async () => {
    const when = fmtTime(backups.find(x => x.name === b.dataset.restore).created);
    if (!await confirmAction(`Restore the backup from ${when}? ${warning}`)) return;
    run(b, "Checking…", async () => { await api(`/api/backups/${b.dataset.restore}/restore`, { body: {} }); backupsSection(); });
  });
}

async function accountTab(p) {
  const admin = !!S.user.is_admin;
  p.innerHTML = `
    <div class="sec"><div class="row"><span class="avatar" id="acctAvatar" style="width:44px;height:44px"></span><div><div class="ttl">${esc(S.user.username)}</div>
      <div class="meta">${admin ? "Admin" : "User"}</div></div></div></div>
    <div class="sec"><span class="lbl">Profile picture</span>
      <div class="row" style="gap:8px"><input class="field" id="avUrl" placeholder="https://few.bio/pfp-api?username=${esc(S.user.username)}">
      <button class="btn sm" id="avSave">Save</button></div><div class="err" id="avErr"></div></div>
    <div class="sec"><span class="lbl">Change password</span><div class="form-grid" style="max-width:360px;margin-top:8px">
      <input class="field" type="password" id="pwOld" placeholder="Current password" autocomplete="current-password">
      <input class="field" type="password" id="pwNew" placeholder="New password (8+ characters)" autocomplete="new-password">
      <input class="field" type="password" id="pwNew2" placeholder="Confirm new password" autocomplete="new-password">
      <div><button class="btn sm" id="pwSave">Update password</button></div><div class="err" id="pwErr"></div></div></div>
    <div class="sec"><span class="lbl">Two-factor login</span><div id="twoFactor"><span class="spin"></span></div></div>
    <div class="sec"><span class="lbl">Where you're logged in</span><div id="sessions"><span class="spin"></span></div></div>
    <div class="sec"><span class="lbl">Recent activity</span><div class="sub">Sign-ins, device pairing, app approvals and GPU-sharing decisions.</div><div id="auditList" class="audit-list"><span class="spin"></span></div></div>
    ${admin ? `<div class="sec"><span class="lbl">Users</span><div class="sub">Chats are private; connectors are shared.</div>
      <div id="userList"></div>
      <form class="add-user-form" id="addUserForm">
        <label class="add-user-field" for="nuName">Username<input class="field" id="nuName" placeholder="Username" autocomplete="off" required></label>
        <label class="add-user-field" for="nuPass">Password<input class="field" type="password" id="nuPass" placeholder="Password" autocomplete="new-password" required></label>
        <div class="add-user-actions"><label class="user-admin-option" for="nuAdmin"><input type="checkbox" id="nuAdmin"><span>Admin</span></label><button class="btn sm" id="nuAdd" type="submit">Add user</button></div></form><div class="err" id="nuErr"></div></div>
    <div class="sec"><span class="lbl">Backups</span><div id="backups"><span class="spin"></span></div></div>
    <div class="sec"><span class="lbl">Tool limits</span><div class="sub">The most tool calls (searches, page reads, connector and file actions) one reply can make. Applies to everyone.</div>
      <form class="form-grid" id="toolLimitsForm" style="max-width:480px;margin-top:8px"><div class="inline">
        <div><label for="tlChat">Chat messages</label><input class="field" type="number" id="tlChat" min="1" required></div>
        <div><label for="tlTask">Background tasks</label><input class="field" type="number" id="tlTask" min="1" required></div>
        <div><label for="tlCoding">Coding agents</label><input class="field" type="number" id="tlCoding" min="1" required></div></div>
        <div class="row" style="gap:8px"><button class="btn sm" id="tlSave" type="submit">Save limits</button><button class="btn ghost sm" id="tlReset" type="button">Reset to defaults</button></div>
        <div class="err" id="tlErr" role="status"></div></form></div>` : ""}`;
  paintAvatar($("acctAvatar"));
  $("avUrl").value = S.settings.avatar || "";
  $("avSave").onclick = async () => {
    try {
      S.settings = await api("/api/settings", { method: "PUT", body: { ...S.settings, avatar: $("avUrl").value.trim() } });
      $("avErr").textContent = ""; paintAvatar($("acctAvatar")); paintAvatar($("avatar")); toast("Profile picture updated");
    } catch (e) { $("avErr").textContent = e.message; }
  };
  $("pwSave").onclick = async () => {
    if ($("pwNew").value !== $("pwNew2").value) { $("pwErr").textContent = "New passwords don't match"; return; }
    try {
      await api("/api/auth/password", { body: { old: $("pwOld").value, new: $("pwNew").value } });
      $("pwErr").textContent = ""; ["pwOld", "pwNew", "pwNew2"].forEach(i => $(i).value = ""); toast("Password updated. Other devices were logged out."); sessionsSection();
    } catch (e) { $("pwErr").textContent = e.message; }
  };
  twoFactorSection();
  sessionsSection();
  api("/api/audit").then(events => {
    const el = $("auditList");
    el.innerHTML = events.length ? events.map(e => `<div class="audit-row"><span class="audit-action">${esc(e.action)}</span>${e.detail ? `<span class="audit-detail">${esc(e.detail)}</span>` : ""}<span class="audit-when">${new Date(e.created * 1000).toLocaleString([], { month: "short", day: "numeric", hour: "2-digit", minute: "2-digit" })}</span></div>`).join("") : `<div class="sub">Nothing yet.</div>`;
  }).catch(() => { const el = $("auditList"); if (el) el.textContent = "Couldn't load activity."; });
  if (!admin) return;
  backupsSection();
  const limitFields = { chat: "tlChat", task: "tlTask", coding: "tlCoding" };
  let limitDefaults = {};
  const showLimits = limits => {
    limitDefaults = limits.defaults || limitDefaults;
    for (const [key, id] of Object.entries(limitFields)) { $(id).value = limits[key]; $(id).max = limits.max; $(id).placeholder = limitDefaults[key] ?? ""; }
  };
  api("/api/tool-limits").then(showLimits).catch(e => { $("tlErr").textContent = e.message; });
  const saveLimits = async body => {
    $("tlSave").disabled = true;
    try { showLimits(await api("/api/tool-limits", { method: "PUT", body })); $("tlErr").textContent = ""; toast("Tool limits saved"); }
    catch (e) { $("tlErr").textContent = e.message; }
    finally { const button = $("tlSave"); if (button) button.disabled = false; }
  };
  $("toolLimitsForm").onsubmit = event => {
    event.preventDefault();
    saveLimits(Object.fromEntries(Object.entries(limitFields).map(([key, id]) => [key, Number($(id).value)])));
  };
  $("tlReset").onclick = () => saveLimits({ ...limitDefaults });
  const loadUsers = async () => {
    const users = await api("/api/users");
    $("userList").innerHTML = users.map(u => `<div class="conn row" style="padding:8px 12px"><span class="avatar">${esc(u.username[0])}</span>
      <div class="grow"><div>${esc(u.username)}</div><div class="meta">${u.is_admin ? "Admin" : "User"} · added ${ago(u.created)}${u.two_factor ? " · two-factor on" : ""}</div></div>
      ${u.id !== S.user.id && u.two_factor ? `<button class="btn ghost sm" data-reset="${u.id}">Turn off two-factor</button>` : ""}
      ${u.id !== S.user.id ? `<button class="icon-btn" data-del="${u.id}" title="Delete user">${icon("trash")}</button>` : ""}</div>`).join("");
    $("userList").querySelectorAll("[data-reset]").forEach(b => b.onclick = async () => {
      const u = users.find(x => x.id == b.dataset.reset);
      if (!await confirmAction(`Turn off two-factor login for ${u.username}? Only do this if they've lost their phone and recovery codes. They'll log in with just their password.`)) return;
      await api(`/api/users/${u.id}/2fa`, { method: "DELETE" }).catch(e => toast(e.message)); loadUsers();
    });
    $("userList").querySelectorAll("[data-del]").forEach(b => b.onclick = async () => {
      const u = users.find(x => x.id == b.dataset.del);
      if (!await confirmAction(`Delete ${u.username} and all their chats and tasks?`)) return;
      await api(`/api/users/${u.id}`, { method: "DELETE" }).catch(e => toast(e.message)); loadUsers();
    });
  };
  $("addUserForm").onsubmit = async event => {
    event.preventDefault();
    $("nuAdd").disabled = true;
    try {
      await api("/api/users", { body: { username: $("nuName").value.trim(), password: $("nuPass").value, is_admin: $("nuAdmin").checked } });
      $("nuName").value = $("nuPass").value = ""; $("nuAdmin").checked = false; $("nuErr").textContent = ""; loadUsers();
    } catch (e) { $("nuErr").textContent = e.message; }
    finally { const button = $("nuAdd"); if (button) button.disabled = false; }
  };
  loadUsers();
}

// =====================================================================
//  Health, badges & notifications
// =====================================================================
function modelUnavailable() {
  if (S.connectionId !== null) return !selectedConnection();
  const control = S.health.model_control;
  return !!control && (!control.desired_loaded || control.state !== "ready");
}
let pendingModelReload = null, modelReloading = false;
function checkModelReload(previous, current) {
  if (S.connectionId !== null && !pendingModelReload) return false;
  if (!current || modelReloading) return false;
  if (current.error) { pendingModelReload = null; return false; }
  if (previous && previous.desired_loaded !== current.desired_loaded)
    pendingModelReload = current.desired_loaded ? "loaded" : "unloaded";
  const loaded = current.desired_loaded && current.state === "ready";
  const unloaded = !current.desired_loaded && current.state === "unloaded";
  if ((pendingModelReload === "loaded" && loaded) || (pendingModelReload === "unloaded" && unloaded) ||
      (previous?.desired_loaded && previous.state === "loading" && loaded)) {
    modelReloading = true; pendingModelReload = null;
    location.reload(); return true;
  }
  return false;
}
async function changeModel(loaded) {
  if (!S.user?.is_admin) return;
  if (innerWidth < 800) setSidebar(false);
  $("modelMenu").disabled = true;
  const button = $("homeLoad"); if (button) button.disabled = true;
  try {
    const previous = S.health.model_control;
    const current = await api("/api/model", { body: { loaded } });
    pendingModelReload = loaded ? "loaded" : "unloaded";
    S.health.model_control = current;
    if (checkModelReload(previous, current)) return;
    if (S.view === "chat" && !S.controller) renderChat();
    updateComposer();
    await health();
  } catch (err) { toast(err.message); await health(); }
}
$("modelMenu").onclick = () => {
  const control = S.health.model_control;
  changeModel(!control?.desired_loaded || control.state === "error");
};
$("bannerLoad").onclick = () => changeModel(true);

function askNotify() { if ("Notification" in window && Notification.permission === "default") Notification.requestPermission(); }

const seenApprovals = new Set();
function approvalHealth(list) {
  for (const a of list) {
    if (seenApprovals.has(a.id)) continue;
    seenApprovals.add(a.id);
    const target = a.path.slice(1);
    if (location.hash === target && !document.hidden) continue;
    const msg = `${a.server} › ${a.tool} needs your approval`;
    toast(`${msg} — click to review`, () => go(target));
    if ("Notification" in window && Notification.permission === "granted" && document.hidden) {
      const n = new Notification("encore", { body: msg }); n.onclick = () => { focus(); go(target); };
    }
  }
}

async function health() {
  loadConnStatus();
  let h;
  try { h = await api("/api/health"); } catch { S.health.model = "offline"; updateStatus(); return; }
  const previousControl = S.health.model_control;
  if (checkModelReload(previousControl, h.model_control)) return;
  const wasUnavailable = modelUnavailable();
  const screenKey = c => JSON.stringify(c && [c.desired_loaded, c.state, c.error]);
  const oldControl = screenKey(S.health.model_control);
  const hadLocal = localAvailable();
  S.health = h;
  $("modelMenu").hidden = true;
  if (hadLocal !== localAvailable()) renderModelMenu();
  const control = h.model_control;
  $("modelMenuLabel").textContent = control?.state === "loading" ? "Loading model…" : control?.state === "unloading" ? "Unloading model…" : control?.desired_loaded && control.state !== "error" ? "Unload model" : "Load model";
  $("modelMenu").disabled = control?.state === "loading" || control?.state === "unloading" || (control?.desired_loaded && control.active_requests > 0);
  if (S.view === "chat" && !S.controller && oldControl !== screenKey(control) && (wasUnavailable || modelUnavailable())) renderChat();
  updateStatus();
  $("taskBadge").innerHTML = h.unseen_tasks ? `<span class="badge">${h.unseen_tasks}</span>` : h.active_tasks ? `<span class="spin"></span>` : "";
  if (S.unseen !== null && h.unseen_tasks > S.unseen) {
    const tasks = await api("/api/tasks").catch(() => []);
    const t = tasks.find(x => !x.seen && (x.status === "done" || x.status === "error"));
    if (t) {
      const msg = `${t.status === "done" ? "Task finished" : "Task failed"}: ${t.title}`;
      if (!(S.view === "task" && S.taskId === t.id)) toast(msg + " — click to view", () => go("#task/" + t.id));
      if ("Notification" in window && Notification.permission === "granted" && document.hidden) {
        const n = new Notification("encore", { body: msg }); n.onclick = () => { focus(); go("#task/" + t.id); };
      }
    }
    if (S.view === "tasks") refreshTaskList();
  }
  if (S.view === "tasks") refreshReminders();
  S.unseen = h.unseen_tasks;
  if (h.share_pending > (S.sharePending || 0)) {
    const msg = "A buddy wants to use your GPU";
    toast(msg + " — click to answer", () => openSettingsTab("share"));
    if ("Notification" in window && Notification.permission === "granted" && document.hidden) {
      const n = new Notification("encore", { body: msg }); n.onclick = () => { focus(); openSettingsTab("share"); };
    }
    if (modal.classList.contains("show") && curTab === "share") showTab("share");
  }
  S.sharePending = h.share_pending || 0;
  approvalHealth(h.approvals || []);
  codeHealth(h.code || {});
  if (!S.controller) loadSuggestions();
  if (!S.renamingId && document.activeElement?.id !== "filter") await loadChats().catch(() => {});
  updateComposer();
}

// =====================================================================
//  Coding agents: paired devices and coding sessions
// =====================================================================
const CODE_MODES = [
  ["read_only", "Read only", "Explores and answers. Never edits files or runs commands."],
  ["ask", "Ask first", "You approve every file change and command."],
  ["edits", "Auto-edit", "File edits apply right away. You approve each command."],
  ["auto", "Autonomous", "Edits and commands run without asking. Risky app actions still ask."],
];
const CODE_STATUS = { running: "Working", waiting: "Needs approval", idle: "Ready", error: "Failed" };
const codePill = st => `<span class="st ${st === "idle" ? "done" : st}">${st === "running" ? '<span class="spin"></span>' : ""}${CODE_STATUS[st] || esc(st)}</span>`;
const modeOptions = mode => CODE_MODES.map(([v, label]) => `<option value="${v}" ${v === mode ? "selected" : ""}>${label}</option>`).join("");
const modeHint = mode => (CODE_MODES.find(m => m[0] === mode) || CODE_MODES[2])[2];
let agentsPoll = null;
S.devices = []; S.code = null; S.codeES = null; S.pairing = null; S.codeWaiting = 0;

function closeCodeStream() {
  if (S.codeES) { S.codeES.close(); S.codeES = null; }
  clearTimeout(agentsPoll);
  if (S.pairing) { clearInterval(S.pairing.timer); S.pairing = null; }
}

function codeHealth(c) {
  $("agentBadge").innerHTML = c.waiting ? `<span class="badge" title="Waiting for your approval">${c.waiting}</span>` : c.running ? `<span class="spin"></span>` : "";
  if (c.waiting > S.codeWaiting) {
    api("/api/code/sessions").then(list => {
      const s = list.find(x => x.status === "waiting");
      if (s && !(S.view === "code" && S.code?.id === s.id)) {
        toast(`Coding agent needs your approval: ${s.title} — click to review`, () => go("#code/" + s.id));
        if ("Notification" in window && Notification.permission === "granted" && document.hidden) {
          const n = new Notification("encore", { body: `Approval needed: ${s.title}` }); n.onclick = () => { focus(); go("#code/" + s.id); };
        }
      }
    }).catch(() => {});
  }
  S.codeWaiting = c.waiting || 0;
  // Keep the open session's device status (online/offline) current.
  const code = S.code;
  if (S.view === "code" && code?.session?.device_id) {
    api("/api/devices").then(list => {
      const d = list.find(x => x.id === code.session.device_id);
      if (S.code !== code || !d || JSON.stringify(d) === JSON.stringify(code.session.device)) return;
      code.session.device = d; renderCodeHeader(); renderCodeComposer();
    }).catch(() => {});
  }
}

// ---------------------------------------------------------------- devices page
async function showAgents() {
  setView("agents");
  const view = $("view"); view.style.height = "";
  view.innerHTML = `<div class="page-head"><h1>Coding agents</h1><button class="btn sm" id="addDevice">Add device</button></div>
    <p class="page-sub">Give coding tasks to the encore agent on any computer, server or Raspberry Pi. It only works inside the folders you allow.</p>
    <div id="pairBox"></div><div id="deviceList"></div>
    <div class="page-head section"><h2>Sessions</h2></div><div id="codeSessions"></div>`;
  $("addDevice").onclick = () => S.pairing ? closePairing() : startPairing();
  S.newSession = null;
  await refreshAgents();
}

async function refreshAgents() {
  clearTimeout(agentsPoll);
  if (S.view !== "agents") return;
  let list, sessions;
  try { [list, sessions] = await Promise.all([api("/api/devices"), api("/api/code/sessions")]); }
  catch (e) { $("deviceList").innerHTML = `<div class="empty-note">${esc(e.message)}</div>`; return; }
  if (S.view !== "agents") return;
  S.devices = list;
  if (S.pairing) {
    const added = list.find(d => !S.pairing.before.has(d.id));
    if (added) { clearInterval(S.pairing.timer); S.pairing = null; $("pairBox").innerHTML = ""; toast(`Paired ${added.name}. Start a session on it below.`); }
  }
  renderDevices(); renderCodeSessions(sessions);
  agentsPoll = setTimeout(refreshAgents, S.pairing ? 2000 : 5000);
}

// The same circled check / dash / cross the header uses for model availability.
const STATUS_MARKS = { ok: "M8 12l3 3 5-6", wait: "M9 12h6", bad: "M9 9l6 6M15 9l-6 6" };
function statusMark(kind) {
  return `<svg class="status-mark ${kind}" viewBox="0 0 24 24" aria-hidden="true"><circle cx="12" cy="12" r="8"/><path d="${STATUS_MARKS[kind]}"/></svg>`;
}

function deviceCard(d) {
  const i = d.info || {};
  const where = i.allow_anywhere ? "Anywhere on the device" : (i.roots || []).join(", ") || "—";
  const status = d.online ? (d.busy ? "Online · working" : "Online") : d.last_seen ? `Offline · last seen ${ago(d.last_seen)}` : "Waiting for first connection";
  const mark = d.online ? (d.busy ? "wait" : "ok") : d.last_seen ? "bad" : "wait";
  const sys = [i.os, i.arch].filter(Boolean).join(" ");
  const open = S.newSession?.id === d.id;
  return `<div class="card device ${open ? "open" : ""}" data-id="${d.id}"><div class="row">
    <span class="dev-icon ${d.online ? "on" : ""}">${icon("device")}</span>
    <div class="grow"><div class="ttl">${esc(d.name)}</div>
      <div class="meta dev-status">${statusMark(mark)}${esc(status)}${sys ? ` · ${esc(sys)}` : ""}${i.version ? ` · agent ${esc(i.version)}` : ""}</div>
      <div class="meta dev-where">${icon("folder")}<span>${esc(where)}</span>${i.read_only ? '<span class="tag">read-only</span>' : ""}${i.allow_anywhere ? '<span class="tag warn">unrestricted</span>' : ""}</div></div>
    <button class="btn sm ${open ? "ghost" : ""}" data-a="new" aria-expanded="${open}">${open ? `${icon("x")} Close` : `${icon("plus")} New session`}</button>
    <button class="icon-btn" data-a="rename" title="Rename" aria-label="Rename ${esc(d.name)}">${icon("edit")}</button>
    <button class="icon-btn" data-a="delete" title="Remove device" aria-label="Remove ${esc(d.name)}">${icon("trash")}</button></div>
    <div class="ns-slot"></div></div>`;
}

function renderDevices() {
  const el = $("deviceList");
  if (S.newSession && !S.devices.some(d => d.id === S.newSession.id)) S.newSession = null;
  const html = S.devices.length ? S.devices.map(deviceCard).join("") : S.pairing ? "" :
    `<div class="empty-note">No devices yet.</div>`;
  const ns = S.newSession, focused = ns && ns.el.contains(document.activeElement) ? document.activeElement : null;
  if (!setHTML(el, html)) return;
  // The open new-session form lives in its device's card; keep the same node (and what's typed) across refreshes.
  if (ns) {
    el.querySelector(`.device[data-id="${ns.id}"] .ns-slot`).appendChild(ns.el);
    focused?.focus({ preventScroll: true });
  }
  el.querySelectorAll(".device").forEach(card => {
    const d = S.devices.find(x => x.id === +card.dataset.id);
    card.querySelectorAll("[data-a]").forEach(b => b.onclick = async () => {
      try {
        if (b.dataset.a === "new") openNewSession(d);
        if (b.dataset.a === "rename") {
          const name = prompt("Device name", d.name);
          if (name && name.trim()) { await api(`/api/devices/${d.id}`, { method: "PATCH", body: { name: name.trim() } }); refreshAgents(); }
        }
        if (b.dataset.a === "delete" && await confirmAction(`Remove ${d.name}? Its agent stops working until it's paired again. Sessions stay in your history.`)) {
          await api(`/api/devices/${d.id}`, { method: "DELETE" }); refreshAgents();
        }
      } catch (e) { toast(e.message); }
    });
  });
}

function renderCodeSessions(list) {
  const el = $("codeSessions");
  setHTML(el, list.length ? list.map(s => `<div class="card click" data-id="${esc(s.id)}"><div class="row">
      <div class="grow"><div class="ttl">${esc(s.title)}</div>
      <div class="meta"><span class="nowrap">${icon("device")} ${esc(s.device_name || "Removed device")}</span> · <span class="mono">${esc(s.cwd)}</span> · ${ago(s.updated)}</div></div>
      ${codePill(s.status)}</div></div>`).join("") : `<div class="empty-note">No coding sessions yet.</div>`);
  el.querySelectorAll(".card.click").forEach(c => c.onclick = () => go("#code/" + c.dataset.id));
}

// ---------------------------------------------------------------- pairing
async function startPairing() {
  let p;
  try { p = await api("/api/devices/pair", { body: {} }); } catch (e) { return toast(e.message); }
  if (S.pairing) clearInterval(S.pairing.timer);
  const o = location.origin;
  const q = v => /^[\w:/.@-]+$/.test(v) ? v : `'${v}'`;
  const rows = [
    ["Linux, macOS or Raspberry Pi", `curl -fsSL ${q(o + "/agent/install.sh")} | sh -s -- --server ${q(o)} --code ${p.code}`],
    ["Windows (PowerShell)", `$env:ENCORE_SERVER='${o}'; $env:ENCORE_CODE='${p.code}'; irm ${o}/agent/install.ps1 | iex`],
    ["Any OS with Python 3.8+, without installing", `curl -fsSLO ${q(o + "/agent/encore_agent.py")} && python3 encore_agent.py --server ${q(o)} --code ${p.code}`],
  ];
  $("pairBox").innerHTML = `<div class="card form-grid pair-box">
    <div class="meta">Run one of these commands on the device to install the agent and connect it to your account.</div>
    <div><label>Pairing code</label><div class="pair-code"><strong>${esc(p.code)}</strong><span class="meta" id="pairExpiry"></span></div></div>
    ${rows.map(([label, cmd], i) => `<div><label>${esc(label)}</label><div class="cmd-row"><code>${esc(cmd)}</code><button class="icon-btn" data-copy="${i}" title="Copy" aria-label="Copy command">${icon("copy")}</button></div></div>`).join("")}
    <div class="meta">The agent can work anywhere in your home folder. To limit it, add <code>--root ~/code</code> (repeatable) or <code>--read-only</code> to the command.</div>
    <div class="row" style="gap:8px"><div class="pair-wait grow"><span class="spin"></span><span>Waiting for the device to connect…</span></div><button class="btn ghost sm" id="pairCancel">Cancel</button></div></div>`;
  $("pairBox").querySelectorAll("[data-copy]").forEach(b => b.onclick = () => copyCommand(b, rows[+b.dataset.copy][1]));
  $("pairCancel").onclick = closePairing;
  const tick = () => {
    const left = Math.round(p.expires - Date.now() / 1000);
    if (left <= 0) {
      clearInterval(S.pairing?.timer);
      $("pairBox").querySelector(".pair-wait").innerHTML = `This code expired. <button class="btn ghost sm" id="pairAgain">New code</button>`;
      $("pairAgain").onclick = startPairing;
      $("pairExpiry").textContent = "expired";
      return;
    }
    $("pairExpiry").textContent = `expires in ${Math.floor(left / 60)}:${String(left % 60).padStart(2, "0")}`;
  };
  S.pairing = { before: new Set(S.devices.map(d => d.id)), timer: setInterval(tick, 1000) };
  tick(); renderDevices(); refreshAgents();
}

function closePairing() {
  clearInterval(S.pairing?.timer); S.pairing = null; $("pairBox").innerHTML = ""; renderDevices();
}

// navigator.clipboard only exists on HTTPS and localhost, so every copy button goes through copyText,
// which falls back to the older copy command when encore is opened over plain HTTP (e.g. http://nas:8080).
async function copyCommand(btn, text, label) {
  try { await copyText(text); }
  catch { toast("Couldn't copy. Select the text and copy it yourself."); return; }
  flash(btn, label);
}

async function copyText(text) {
  if (navigator.clipboard && window.isSecureContext) {
    try { return await navigator.clipboard.writeText(text); } catch { /* fall through */ }
  }
  const ta = document.createElement("textarea");
  ta.value = text; ta.setAttribute("readonly", ""); ta.style.cssText = "position:fixed;top:0;left:0;opacity:0";
  const focused = document.activeElement;
  document.body.appendChild(ta); ta.focus(); ta.select(); ta.setSelectionRange(0, text.length);
  const ok = document.execCommand("copy");
  ta.remove();
  focused?.focus?.({ preventScroll: true });
  if (!ok) throw new Error("copy failed");
}

// ---------------------------------------------------------------- new session
// The web / apps toggles, matching the chat composer's pill buttons.
function codeOptionsHtml(o) {
  return `<button type="button" class="toggle ${o.web ? "on" : ""}" data-o="web" title="Let the agent search the web and read docs" aria-label="Web">${icon("globe")}<span class="lbl">Web</span></button>
    <button type="button" class="toggle ${o.mcp ? "on" : ""}" data-o="mcp" title="Let the agent use your connected apps (MCP servers)" aria-label="Apps">${icon("plug")}<span class="lbl">Apps</span></button>`;
}
// The thinking toggle, same style as the chat's; sits on the right next to send.
function codeThinkToggleHtml(prefix) {
  return `<button type="button" class="toggle" id="${prefix}ThinkToggle" title="Reasoning level" aria-haspopup="true" aria-expanded="false" aria-controls="${prefix}ReasoningMenu">${icon("bulb")}<span>Think</span></button>`;
}
// The model picker button, same style as the chat's; placed in the input row next to the textarea.
function codeModelSelectorHtml(prefix) {
  return `<button type="button" class="model-selector" id="${prefix}ModelSelector" title="Choose model" aria-label="Choose model" aria-haspopup="menu" aria-expanded="false" aria-controls="${prefix}ModelMenu"><span>Choose model</span>${icon("chev")}</button>`;
}
// The thinking level a new coding session starts with: the last one picked here, else the chat default.
function codeReasoningDefault() {
  if (REASONING_LEVELS.includes(prefs.codeReasoning)) return prefs.codeReasoning;
  return REASONING_LEVELS.includes(S.settings.default_reasoning) ? S.settings.default_reasoning : "off";
}

function closeNewSession() {
  S.newSession = null; renderDevices();
}

function openNewSession(d) {
  if (S.newSession?.id === d.id) return closeNewSession();
  const el = document.createElement("div");
  el.className = "new-session";
  prefs.codeCwd ||= {};
  const o = { connection_id: S.connectionId, model: currentModel(), reasoning_level: codeReasoningDefault(), web: false, mcp: S.settings.default_apps !== false };
  let mode = prefs.codeMode || "edits";
  const cwd = prefs.codeCwd[d.id] || (d.info?.roots || [""])[0] || "";
  el.innerHTML = `<div class="form-grid">
    <div><label for="nsCwd">Working folder</label><div class="cmd-row"><input class="field mono" id="nsCwd" value="${esc(cwd)}" spellcheck="false" autocomplete="off"><button class="btn ghost sm" id="nsBrowse" type="button">${icon("folder")} Browse</button></div><div id="nsBrowser"></div></div>
    <div><label for="nsPrompt">Task</label><textarea class="field" id="nsPrompt" rows="4" placeholder="e.g. Add a --json flag to the CLI, update the README, and make sure the tests pass."></textarea><div class="attachments" id="nsImages" hidden></div></div>
    <div class="comp-row wrap"><button type="button" class="icon-btn" id="nsAttach" title="Attach images" aria-label="Attach images">${icon("image")}</button><label class="mode-pick">${icon("term")}<select class="field" id="nsMode" aria-label="Permissions">${modeOptions(mode)}</select></label>${codeOptionsHtml(o)}${codeModelSelectorHtml("ns")}${codeThinkToggleHtml("ns")}
      <button class="btn sm" id="nsStart" style="margin-left:auto">${icon("play")} Start</button></div>
    <div class="meta" id="nsModeHint">${esc(modeHint(mode))}</div>
    <div class="err" id="nsErr"></div></div>
    ${modelMenuPopover("nsModelMenu")}
    ${reasoningMenuHtml("nsReasoningMenu")}`;
  S.newSession = { id: d.id, el };
  renderDevices();
  wireToggles(el, o);
  wireModelPicker("nsModelSelector", "nsModelMenu",
    () => ({ connectionId: o.connection_id, model: o.model }),
    (cid, model) => { o.connection_id = cid; o.model = model; paintCodePickers(o, "ns"); });
  wireReasoningPicker("nsThinkToggle", "nsReasoningMenu", level => { o.reasoning_level = level; paintCodePickers(o, "ns"); });
  paintCodePickers(o, "ns");
  $("nsMode").onchange = () => { mode = $("nsMode").value; $("nsModeHint").textContent = modeHint(mode); };
  $("nsBrowse").onclick = () => browseFolder(d, $("nsCwd").value);
  const pics = imagePicker($("nsPrompt"), $("nsImages"));
  $("nsAttach").onclick = pics.choose;
  $("nsPrompt").focus();
  $("nsPrompt").onkeydown = e => { if (e.key === "Enter" && (e.ctrlKey || e.metaKey)) $("nsStart").click(); };
  el.scrollIntoView({ block: "nearest" });
  $("nsStart").onclick = async () => {
    const prompt = $("nsPrompt").value.trim();
    if (pics.reading) return;
    if (!prompt && !pics.list.length) { $("nsPrompt").focus(); return; }
    const btn = $("nsStart"); btn.disabled = true; $("nsErr").textContent = "";
    try {
      const { id } = await api("/api/code/sessions", { body: { device_id: d.id, cwd: $("nsCwd").value.trim(), prompt, images: pics.list, mode, ...o } });
      prefs.codeMode = mode; prefs.codeCwd[d.id] = $("nsCwd").value.trim(); prefs.codeReasoning = o.reasoning_level; savePrefs();
      askNotify(); go("#code/" + id);
    } catch (e) { $("nsErr").textContent = e.message; btn.disabled = false; }
  };
}

async function browseFolder(d, path) {
  const box = $("nsBrowser");
  box.innerHTML = `<div class="browser"><div class="meta"><span class="spin"></span> Opening…</div></div>`;
  let b;
  try { b = await api(`/api/devices/${d.id}/browse?path=${encodeURIComponent(path || "")}`); }
  catch (e) { box.innerHTML = `<div class="browser"><div class="err">${esc(e.message)}</div></div>`; return; }
  const join = name => b.path.endsWith(b.sep) ? b.path + name : b.path + b.sep + name;
  box.innerHTML = `<div class="browser">
    <div class="browser-head"><button class="btn ghost sm" data-go="${esc(b.parent || "")}" ${b.parent ? "" : "disabled"}>↑ Up</button>
      <span class="mono grow">${esc(b.path)}</span>${b.project.map(m => `<span class="tag">${esc(m)}</span>`).join("")}
      <button class="btn sm" id="useFolder">Use this folder</button></div>
    <div class="browser-list">${b.dirs.length ? b.dirs.map(n => `<button data-go="${esc(join(n))}">${icon("folder")}<span>${esc(n)}</span></button>`).join("") : '<div class="meta">No subfolders</div>'}</div>
    ${b.roots.length > 1 ? `<div class="browser-roots">${b.roots.map(r => `<button class="pill" data-go="${esc(r)}">${esc(r)}</button>`).join("")}</div>` : ""}</div>`;
  box.querySelectorAll("[data-go]").forEach(btn => btn.onclick = () => { $("nsCwd").value = btn.dataset.go; browseFolder(d, btn.dataset.go); });
  $("useFolder").onclick = () => { $("nsCwd").value = b.path; box.innerHTML = ""; };
}

// ---------------------------------------------------------------- session view
async function showCodeSession(id) {
  setView("code");
  const view = $("view"); view.style.height = "";
  view.classList.add("cs-view");   // a full-height column, so the reply box sits at the bottom even on a short session
  S.code = { id, session: null, els: [], o: null, pending: new Set(), frame: 0 };
  view.innerHTML = `<div class="page-head"><a href="#agents" class="btn ghost sm">← Coding agents</a><span id="csStatus"></span></div>
    <h1 id="csTitle" class="cs-title"></h1><div class="meta cs-meta" id="csMeta"></div>
    <div class="task-bar" id="csBar"></div>
    <div id="csBody" class="cs-body"><div class="empty-note"><span class="spin"></span></div></div>
    <div class="cs-composer" id="csComposer" hidden>
      <div class="cs-plan" id="csPlan" hidden></div>
      <div class="attachments" id="csImages" hidden></div>
      <div class="composer-input-row">
        <textarea id="csInput" rows="1" placeholder="Reply, or give the agent a follow-up task"></textarea>
        ${codeModelSelectorHtml("cs")}
      </div>
      <div class="comp-row" id="csOptions"></div>
    </div>
    ${modelMenuPopover("csModelMenu")}
    ${reasoningMenuHtml("csReasoningMenu")}`;
  S.code.pics = imagePicker($("csInput"), $("csImages"), () => { if (S.code?.id === id && S.code.session) renderCodeComposer(); });
  const es = S.codeES = new EventSource(`/api/code/sessions/${encodeURIComponent(id)}/events`);
  es.onmessage = e => { if (S.codeES === es) codeEvent(JSON.parse(e.data)); };
  es.onerror = async () => {
    if (S.codeES !== es || es.readyState !== EventSource.CLOSED) return;
    try { await api(`/api/code/sessions/${encodeURIComponent(id)}`); setTimeout(() => S.codeES === es && showCodeSession(id), 2000); }
    catch (err) { $("csBody").innerHTML = `<div class="empty-note">${esc(err.message)}</div>`; }
  };
}

function codeEvent(ev) {
  const c = S.code;
  if (!c) return;
  if (ev.t === "snapshot") { c.session = ev.session; renderCodeSession(); renderContext(); renderCodePlan(); return; }
  const s = c.session;
  if (!s) return;
  if (ev.t === "session") {
    const wasBusy = busyNow();
    const { t, ...rest } = ev; Object.assign(s, rest);
    if (!wasBusy && busyNow()) PV.dismissed = false;
    if (wasBusy && !busyNow()) autoPreviewTurn();
    renderCodeHeader(); renderCodeComposer(); renderCodePlan();
    if (s.messages.length) queueCodeMsg(s.messages.length - 1);
  } else if (ev.t === "msg") { s.messages[ev.i] = ev.m; queueCodeMsg(ev.i); renderCodePlan(); }
  else if (ev.t === "plan") { if (s.messages[ev.i]) { s.messages[ev.i].plan = ev.v; renderCodePlan(); } }
  else if (ev.t === "part") { s.messages[ev.i].parts[ev.p] = ev.part; queueCodeMsg(ev.i); }
  else if (ev.t === "delta") { const part = s.messages[ev.i]?.parts[ev.p]; if (part) { part.text += ev.d; queueCodeMsg(ev.i); } }
  else if (ev.t === "context") { if (s.messages[ev.i]) { s.messages[ev.i].context = ev.v; renderContext(); } }
  else if (ev.t === "out") { const part = s.messages[ev.i]?.parts[ev.p]; if (part) { part.live = ((part.live || "") + ev.d).slice(-12000); queueCodeMsg(ev.i); } }
}

function queueCodeMsg(i) {
  const c = S.code;
  c.pending.add(i);
  if (c.frame) return;
  c.frame = requestAnimationFrame(() => {
    c.frame = 0;
    if (S.code !== c) return;
    for (const j of [...c.pending].sort((a, b) => a - b)) renderCodeMsg(j);
    c.pending.clear();
    scrollDown();
  });
}

function renderCodeSession() {
  const c = S.code, s = c.session;
  const restoreScroll = keepScrollFor("code:" + c.id);
  renderCodeHeader();
  const body = $("csBody"); body.innerHTML = ""; c.els = [];
  s.messages.forEach((_, i) => renderCodeMsg(i));
  if (!s.messages.length) body.innerHTML = `<div class="empty-note">No messages yet.</div>`;
  renderCodeComposer(true);
  restoreScroll();
}

function renderCodeHeader() {
  const s = S.code.session, d = s.device;
  setPageTitle(s.title);
  $("csStatus").innerHTML = codePill(s.status);
  $("csTitle").textContent = s.title;
  setHTML($("csMeta"), `${d ? `${statusMark(d.online ? (d.busy ? "wait" : "ok") : "bad")}${esc(d.name)}${d.online ? "" : " (offline)"}` : "Device removed"} · <span class="mono">${esc(s.cwd)}</span>`);
  const bar = $("csBar");
  if (bar.dataset.ready) { const sel = $("csMode"); if (sel && sel.value !== s.mode) sel.value = s.mode; return; }
  bar.dataset.ready = "1";
  bar.innerHTML = `<label class="mode-pick" title="What the agent may do without asking">${icon("term")}<select class="field" id="csMode" aria-label="Permissions">${modeOptions(s.mode)}</select></label>
    <button class="btn ghost sm" data-a="rename" aria-label="Rename" title="Rename">${icon("edit")}<span class="lbl"> Rename</span></button>
    <button class="btn ghost sm" data-a="delete" aria-label="Delete" title="Delete">${icon("trash")}<span class="lbl"> Delete</span></button>`;
  $("csMode").onchange = async () => {
    try { await api(`/api/code/sessions/${S.code.id}`, { method: "PATCH", body: { mode: $("csMode").value } }); toast(`Permissions: ${modeHint($("csMode").value)}`); }
    catch (e) { toast(e.message); $("csMode").value = S.code.session.mode; }
  };
  bar.querySelectorAll("[data-a]").forEach(b => b.onclick = async () => {
    const id = S.code.id;
    try {
      if (b.dataset.a === "rename") {
        const title = prompt("Session name", S.code.session.title);
        if (title && title.trim()) { await api(`/api/code/sessions/${id}`, { method: "PATCH", body: { title: title.trim() } }); S.code.session.title = title.trim(); renderCodeHeader(); }
      }
      if (b.dataset.a === "delete" && await confirmAction("Delete this coding session? Changes already made on the device stay.")) {
        await api(`/api/code/sessions/${id}`, { method: "DELETE" }); go("#agents");
      }
    } catch (e) { toast(e.message); }
  });
}

// Whether the session's connection lets the user pick a thinking level (false = the server decides).
function codeSupportsReasoning(o) {
  const connection = o.connection_id != null ? S.connections.find(c => c.id === o.connection_id) : null;
  return !connection || connection.thinking !== false;
}
// Paint a coding composer's model and thinking pickers from the current options.
function paintCodePickers(o, prefix = "cs") {
  const anchor = $(prefix + "ModelSelector");
  if (!anchor) return;
  updateModelAnchor(anchor, { connectionId: o.connection_id, model: o.model });
  renderReasoningPicker(prefix + "ThinkToggle", prefix + "ReasoningMenu", o.reasoning_level || "off", codeSupportsReasoning(o));
}
function refreshCodePickers() {
  const c = S.code;
  if (c?.o) paintCodePickers(c.o, "cs");
}

function renderCodeComposer(rebuild = false) {
  const c = S.code, s = c.session;
  const wrap = $("csComposer"); wrap.hidden = false;
  const busy = s.status === "running" || s.status === "waiting";
  if (rebuild || !c.o) {
    c.o = { connection_id: s.options.connection_id ?? null, model: s.options.model ?? null, reasoning_level: s.options.reasoning_level || "off", web: !!s.options.web, mcp: !!s.options.mcp };
    $("csOptions").innerHTML = `${codeOptionsHtml(c.o)}<span class="meta" id="csHint"></span><div class="composer-spacer"></div>${codeThinkToggleHtml("cs")}<button class="send cs-stop" id="csStop" title="Stop" aria-label="Stop" hidden><span class="stopsq"></span></button><button class="send" id="csSend" title="Send" aria-label="Send">${icon("up")}</button>`;
    $("csOptions").insertAdjacentHTML("afterbegin", `<button type="button" class="icon-btn" id="csAttach" title="Attach images" aria-label="Attach images">${icon("image")}</button>`);
    $("csAttach").onclick = c.pics.choose;
    wireToggles($("csOptions"), c.o);
    wireModelPicker("csModelSelector", "csModelMenu",
      () => ({ connectionId: c.o.connection_id, model: c.o.model }),
      (cid, model) => { c.o.connection_id = cid; c.o.model = model; refreshCodePickers(); });
    wireReasoningPicker("csThinkToggle", "csReasoningMenu", level => { c.o.reasoning_level = level; refreshCodePickers(); });
    const input = $("csInput");
    promptObserver.observe(input);
    input.oninput = () => {
      fitPrompt(input); renderCodeComposer();
      if (input.value.trim() && !busyNow()) warmSoon("code:" + c.id, `/api/code/sessions/${c.id}/warm`, { ...c.o });
    };
    input.onkeydown = e => { if (e.key === "Enter" && !e.shiftKey && !e.isComposing) { e.preventDefault(); if (!$("csSend").disabled && !$("csSend").hidden) $("csSend").click(); } };
    $("csStop").onclick = async () => {
      const btn = $("csStop"); btn.disabled = true;
      try { await api(`/api/code/sessions/${c.id}/stop`, { body: {} }); } catch (e) { toast(e.message); }
      btn.disabled = false;
    };
    $("csSend").onclick = async () => {
      const written = input.value, prompt = written.trim(), images = [...c.pics.list], working = busyNow();
      if (c.sending || c.pics.reading || (!prompt && !images.length)) return;
      c.sending = true; renderCodeComposer();
      try {
        await api(`/api/code/sessions/${c.id}/messages`, { body: { prompt, images, ...c.o } });
        if (!working) Object.assign(c.session.options, c.o);
        if (input.value === written) input.value = "";
        c.pics.sent(images); fitPrompt(input); stick = true;
      } catch (e) { toast(e.message); }
      c.sending = false;
      if (S.code === c) renderCodeComposer();
    };
  }
  refreshCodePickers();
  const written = !!$("csInput").value.trim() || c.pics.list.length > 0;
  $("csStop").hidden = !busy;
  $("csSend").hidden = busy && !written && !c.pics.reading;
  $("csSend").disabled = !written || c.pics.reading || !!c.sending;
  $("csInput").placeholder = busy ? "Message the agent while it works" : "Reply, or give the agent a follow-up task";
  const d = s.device;
  $("csHint").textContent = !d ? "This session's device was removed" : !d.online ? `${d.name} is offline` : busy ? (s.status === "waiting" ? (waitingQuestion() ? "Waiting for your answer" : "Waiting for your approval") : "Working…") : "";
}
const busyNow = () => ["running", "waiting"].includes(S.code?.session?.status);
const waitingQuestion = () => (S.code?.session?.messages.at(-1)?.parts || []).some(p => p.type === "question" && p.status === "waiting");

// The agent's checklist, pinned above the reply box: shown while it works, and afterwards while items are left.
function renderPlan(el, plan, busy) {
  if (!el) return;
  plan = plan || [];
  const done = plan.filter(x => x.status === "done").length;
  const show = plan.length > 0 && (busy || done < plan.length);
  el.hidden = !show;
  if (!show) { el._html = null; return; }
  const open = el.dataset.closed !== "1";
  const mark = st => st === "done" ? icon("check") : st === "in_progress" ? `<span class="plan-dot now"></span>` : `<span class="plan-dot"></span>`;
  if (setHTML(el, `<button class="plan-head" aria-expanded="${open}">${icon("chev", "chev")}<span>Plan</span><span class="meta">${done} of ${plan.length} done</span></button>
    ${open ? `<ol>${plan.map(x => `<li class="${x.status}">${mark(x.status)}<span>${esc(x.text)}</span></li>`).join("")}</ol>` : ""}`)) {
    el.querySelector(".plan-head").onclick = () => { el.dataset.closed = open ? "1" : ""; el._html = null; renderPlan(el, plan, busy); };
  }
}
function renderCodePlan() {
  const s = S.code?.session;
  if (!s) return;
  renderPlan($("csPlan"), [...s.messages].reverse().find(x => x.role === "assistant")?.plan, busyNow());
}

function renderCodeMsg(i) {
  const c = S.code, s = c.session, m = s.messages[i], body = $("csBody");
  if (!m) return;
  if (body.querySelector(":scope > .empty-note")) body.innerHTML = "";
  let el = c.els[i];
  if (m.role === "user") {
    if (!el) { el = userEl(m.content, { images: (m.images || []).map(name => `/api/images/${name}`) }); body.appendChild(el); c.els[i] = el; }
    return;
  }
  const live = i === s.messages.length - 1 && busyNow();
  if (!el) {
    el = document.createElement("div"); el.className = "msg assistant code-msg";
    el.innerHTML = `<div class="parts"></div><div class="cs-working"></div><div class="cs-error"></div><div class="msg-actions"></div>`;
    body.appendChild(el); c.els[i] = el;
  }
  const parts = el.querySelector(".parts");
  (m.parts || []).forEach((part, p) => {
    let pe = parts.children[p];
    if (!pe) { pe = document.createElement("div"); parts.appendChild(pe); }
    renderCodePart(pe, part, live && p === m.parts.length - 1);
  });
  while (parts.children.length > (m.parts || []).length) parts.lastElementChild.remove();
  const pendingApproval = (m.parts || []).some(p => p.status === "approval");
  const runningTool = (m.parts || []).some(p => p.type === "tool" && p.status === "running");
  const helpers = (m.parts || []).filter(p => p.tool === "delegate" && p.status === "running").length;
  setHTML(el.querySelector(".cs-working"), live ? `<div class="meta working"><span class="spin"></span><span class="shimmer">${
    pendingApproval ? "Waiting for your approval" : (m.parts || []).some(p => p.type === "question" && p.status === "waiting") ? "Waiting for your answer" : helpers ? `${helpers} helper${helpers === 1 ? "" : "s"} working…` : runningTool ? "Running on " + esc(s.device?.name || "the device") + "…" : "Thinking…"}</span></div>` : "");
  setHTML(el.querySelector(".cs-error"), m.error ? `<div class="reply-error" role="alert">${icon("alert")}<span>${esc(m.error)}</span></div>` :
    m.stopped ? `<div class="meta stopped-note">${icon("stop")} Stopped</div>` : "");
  const actions = el.querySelector(".msg-actions");
  if (live) { setHTML(actions, ""); return; }
  const text = (m.parts || []).filter(p => p.type === "text").map(p => p.text).join("\n\n").trim();
  if (setHTML(actions, (text ? `<button title="Copy" data-copy>${icon("copy")}</button>` : "") +
    (m.model ? `<span class="reply-model" title="${esc(m.model)}">${esc(m.model.split("/").pop())}</span>` : "") +
    (m.stats ? `<span class="stats">${esc(m.stats)}</span>` : ""))) {
    const cp = actions.querySelector("[data-copy]");
    if (cp) cp.onclick = () => copyCommand(cp, text);
  }
}

function renderCodePart(pe, part, live) {
  if (pe.dataset.kind !== part.type) { pe.dataset.kind = part.type; pe.className = ""; pe.innerHTML = ""; pe._html = null; }
  if (part.type === "text") {
    pe.className = "content";
    let md = pe.firstElementChild;
    if (!md) { md = document.createElement("div"); md.className = "md"; pe.appendChild(md); }
    renderMarkdownInto(md, part.text || "", live);
    return;
  }
  if (part.type === "reasoning") {
    pe.className = "activity-wrap";
    if (!pe.firstElementChild) pe.innerHTML = `<details class="activity"><summary></summary><div class="body"><div class="think-text"></div></div></details>`;
    setHTML(pe.querySelector("summary"), (live ? `<span class="shimmer">Thinking</span>` : "Thought") + icon("chev", "chev"));
    const t = pe.querySelector(".think-text"); if (t.textContent !== part.text) t.textContent = part.text;
    return;
  }
  if (part.type === "notice") { setHTML(pe, `<div class="mem-note context-note">${icon("info")}<span>${esc(part.text)}</span></div>`); return; }
  if (part.type === "user") {
    pe.className = "msg user steer";
    setHTML(pe, `<div class="bubble">${esc(part.text)}${(part.images || []).map(name => `<img class="message-image" src="/api/images/${esc(name)}" alt="Attached image">`).join("")}</div>${
      part.pending ? `<div class="steer-note">The agent will read this after its current step</div>` : part.held ? `<div class="steer-note">The agent stopped before reading this. It will see it with your next message.</div>` : ""}`);
    return;
  }
  if (part.type === "tool") return renderCodeStep(pe, part);
  if (part.type === "question") return renderQuestion(pe, part, `/api/code/sessions/${S.code.id}/answer`);
}

// ask_user: 2-3 options (one recommended) and a box for the user's own answer. `url` takes {step, answer}.
function renderQuestion(pe, q, url, active = q.status === "waiting") {
  pe.className = `cs-question ${active ? "waiting" : q.status}`;
  const picked = q.answer != null ? q.options.find(o => o.label === q.answer) : null;
  const html = `<div class="q-text">${icon("chat")}<span>${esc(q.question)}</span></div>
    <div class="q-options">${q.options.map((o, n) => `<button class="q-opt${picked === o ? " picked" : ""}" data-n="${n}" ${active ? "" : "disabled"}>
      <span class="q-label">${esc(o.label)}${o.recommended ? ` <span class="q-rec">Recommended</span>` : ""}</span>
      ${o.description ? `<span class="q-desc">${esc(o.description)}</span>` : ""}</button>`).join("")}</div>
    ${active ? `<form class="q-own"><input class="field" placeholder="Or type your own answer" maxlength="4000"><button class="btn sm">Send</button></form>`
      : q.answer != null && !picked ? `<div class="q-answer meta">You answered: ${esc(q.answer)}</div>` : q.answer == null ? `<div class="q-answer meta">Not answered</div>` : ""}`;
  if (!setHTML(pe, html) || !active) return;
  const send = async text => {
    if (!text.trim()) return;
    pe.querySelectorAll("button, input").forEach(x => x.disabled = true);
    try { await api(url, { body: { step: q.id, answer: text.trim() } }); }
    catch (e) { toast(e.message); pe.querySelectorAll("button, input").forEach(x => x.disabled = false); }
  };
  pe.querySelectorAll(".q-opt").forEach(b => b.onclick = () => send(q.options[+b.dataset.n].label));
  pe.querySelector(".q-own").onsubmit = e => { e.preventDefault(); send(pe.querySelector(".q-own input").value); };
}

function codeStepLabel(st) {
  const a = st.args || {}, run = st.status === "running" || st.status === "approval";
  const path = `<code>${esc(st.path || a.path || ".")}</code>`;
  const n = (count, word) => `${count} ${word}${count === 1 ? "" : "es".slice(word.endsWith("h") ? 0 : 1)}`;
  if (st.server) return [icon("plug"), `${esc(st.server)} <span class="faint">›</span> <code>${esc(st.app_tool || st.tool)}</code>`];
  switch (st.tool) {
    case "list_dir": return [icon("folder"), `${run ? "Listing" : "Listed"} ${path}`];
    case "read_file": return [icon("page"), `${run ? "Reading" : "Read"} ${path}${st.lines && st.total && st.lines !== `1-${st.total}` ? ` <span class="faint">lines ${esc(st.lines)} of ${st.total}</span>` : ""}`];
    case "search": return [icon("search"), `${run ? "Searching for" : "Searched for"} <code>${esc(a.pattern || "")}</code>${a.path ? ` in <code>${esc(a.path)}</code>` : ""}${st.count != null ? ` <span class="faint">${n(st.count, "match")}</span>` : ""}`];
    case "find_files": return [icon("search"), `${run ? "Finding" : "Found"} files <code>${esc(a.pattern || "")}</code>${st.count != null ? ` <span class="faint">${st.count} result${st.count === 1 ? "" : "s"}</span>` : ""}`];
    case "write_file": return [icon("new"), `${st.status === "approval" ? "Write" : run ? "Writing" : st.created ? "Created" : "Wrote"} ${path}`];
    case "edit_file": return [icon("edit"), `${st.status === "approval" ? "Edit" : run ? "Editing" : "Edited"} ${path}`];
    case "run_command": return [icon("term"), `<code class="cmd">${esc(a.command || "")}</code>${a.background ? ' <span class="faint">background</span>' : ""}`];
    case "process": return [icon("term"), `${a.action === "stop" ? "Stopped" : a.action === "status" ? "Checked" : "Listed"} background process${a.handle ? ` <code>${esc(a.handle)}</code>` : "es"}`];
    case "web_search": return [icon("globe"), `${run ? "Searching" : "Searched"} the web for “${esc(a.query || "")}”`];
    case "open_url": return [icon("page"), `${run ? "Reading" : "Read"} <a href="${esc(st.url || a.url || "")}" target="_blank" rel="noopener">${esc(st.title || host(st.url || a.url || ""))}</a>`];
    case "browser":
      if (run) autoOpenBrowser();
      return [icon("browser"), `${esc(st.label || a.action || "Browser")}${!run && st.url && st.url !== "about:blank" ? ` <span class="faint">${esc(st.title || host(st.url))}</span>` : ""}<button class="view-browser" data-view-browser>View</button>`];
    case "find_tools": return [icon("search"), `${run ? "Looking" : "Looked"} for app tools: “${esc(a.query || "")}”`];
    case "delegate": return [icon("brain"), `${run ? "Helper working on" : st.status === "done" ? "Helper finished" : "Helper"} <span class="faint">${esc(a.title || String(a.task || "").slice(0, 80))}</span>`];
    default: return [icon("plug"), esc(st.tool)];
  }
}

function diffHtml(diff) {
  return `<pre class="diff">${String(diff).split("\n").map(l => {
    const cls = l.startsWith("@@") ? "hunk" : l.startsWith("+") ? "add" : l.startsWith("-") ? "del" : "";
    return `<span class="${cls}">${esc(l) || " "}</span>`;
  }).join("")}</pre>`;
}

function previewPath(st) {
  if (st.status !== "done" || !["write_file", "edit_file"].includes(st.tool)) return "";
  const path = st.path || st.args?.path || "";
  return /\.(html?|svg|css)$/i.test(path) || (/\.m?js$/i.test(path) && lastPage()) ? path : "";
}
function lastPage() {
  const steps = (S.code?.session?.messages || []).flatMap(m => m.parts || []);
  const page = steps.findLast(p => p.type === "tool" && p.status === "done" && ["write_file", "edit_file"].includes(p.tool) && /\.html?$/i.test(p.path || ""));
  return page?.path || "";
}
async function previewFile(path, auto = false) {
  const id = S.code?.id; if (!id) return;
  const saved = `/api/code/sessions/${encodeURIComponent(id)}/preview`;
  const load = () => api(`${saved}?path=${encodeURIComponent(path)}`);
  if (/\.(css|m?js)$/i.test(path)) path = lastPage() || path;
  try {
    const file = await load();
    if (S.code?.id !== id) return;
    if (auto && (!canAutoPreview() || busyNow() || !isWholePage(file.code) || file.missing.some(name => /\.(jsx|tsx?|vue|svelte)\b/i.test(name)))) return;
    showPreview(file.code, { ...file, load, saved });
  } catch (e) { if (!auto) toast(e.message); }
}
function renderCodeStep(pe, st) {
  if (!pe.firstElementChild) {
    pe.className = "cstep";
    pe.innerHTML = `<details><summary></summary><div class="cstep-body"></div></details><div class="cstep-approve"></div>`;
    pe.querySelector("summary").addEventListener("click", () => { pe._userToggled = true; });
  }
  pe.className = `cstep ${st.status}`;
  const [ic, label] = codeStepLabel(st);
  const meta = [];
  if (st.added || st.removed) meta.push(`<span class="add">+${st.added || 0}</span> <span class="del">−${st.removed || 0}</span>`);
  if (st.tool === "run_command" && st.exit_code != null && st.status !== "running") meta.push(`<span class="${st.exit_code === 0 ? "" : "del"}">exit ${st.exit_code}</span>`);
  if (st.timed_out) meta.push(`<span class="del">timed out</span>`);
  if (st.status === "denied") meta.push(`<span class="del">denied</span>`);
  if (st.status === "stopped") meta.push(`stopped`);
  if (st.tool === "delegate") {
    if (st.calls) meta.push(`${st.calls} tool call${st.calls === 1 ? "" : "s"}`);
    if (st.endpoint) meta.push(`<span title="Model server">${esc(st.endpoint)}</span>`);
  }
  if (st.secs != null && st.status !== "running" && st.secs >= 0.5) meta.push(`${st.secs}s`);
  const page = previewPath(st);
  if (page) meta.push(`<button class="view-browser" data-preview-file="${esc(page)}">Preview</button>`);
  if (st.status === "running") meta.push(`<span class="spin"></span>`);

  let bodyHtml = "";
  if (st.status === "approval") {
    if (st.tool === "write_file" && st.preview != null) bodyHtml = `<pre class="diff">${st.preview.split("\n").map(l => `<span class="add">+${esc(l)}</span>`).join("")}</pre>`;
    else if (st.tool === "edit_file") bodyHtml = `<pre class="diff">${(st.preview_old || "").split("\n").map(l => `<span class="del">-${esc(l)}</span>`).join("")}${(st.preview_new || "").split("\n").map(l => `<span class="add">+${esc(l)}</span>`).join("")}</pre>`;
    else if (st.server) bodyHtml = `<pre class="term">${esc(JSON.stringify(st.preview_args || st.args || {}, null, 2))}</pre>`;
    else if (st.tool === "run_command") bodyHtml = `<pre class="term">$ ${esc(st.args?.command || "")}${st.args?.cwd ? `\n# in ${esc(st.args.cwd)}` : ""}${st.args?.timeout ? `\n# timeout ${st.args.timeout}s` : ""}</pre>`;
  } else if (st.tool === "delegate") {
    const lines = (st.steps || []).map(sub => { const [ic, label] = codeStepLabel(sub); return `<li class="${esc(sub.status)}">${ic}<span>${label}</span>${sub.status === "running" ? '<span class="spin"></span>' : ""}</li>`; }).join("");
    bodyHtml = `<div class="helper-task">${esc(st.args?.task || "")}</div>${lines ? `<ul class="helper-steps">${lines}</ul>` : ""}${st.report ? `<div class="helper-report">${esc(st.report)}</div>` : ""}`;
  } else if (st.tool === "browser") {
    if (st.output && st.status !== "running") bodyHtml = `<pre class="term bp-out">${esc(st.output)}</pre>`;
  } else if (st.server) {
    if (st.output && !st.error) bodyHtml = `<pre class="term">${esc(st.output)}</pre>`;
  } else if (st.diff) bodyHtml = diffHtml(st.diff);
  else if (st.tool === "run_command" || st.tool === "process") {
    const out = st.status === "running" ? st.live : st.output;
    // The label above cuts a long command off, so the open step starts with all of it.
    const cmd = st.tool === "run_command" && st.args?.command ? `<span class="term-cmd">$ ${esc(st.args.command)}${st.args.cwd ? `\n# in ${esc(st.args.cwd)}` : ""}</span>\n` : "";
    if (out) bodyHtml = `<pre class="term">${cmd}${esc(out)}</pre>`;
    else if (st.status === "running") bodyHtml = `<pre class="term">${cmd}<span class="faint">Waiting for output…</span></pre>`;
    else if (cmd) bodyHtml = `<pre class="term">${cmd}<span class="faint">(no output)</span></pre>`;
  } else if (st.results?.length) bodyHtml = `<div class="res">${st.results.map(r => chip(r.url, r.title)).join("")}</div>`;
  else if (st.preview && st.tool !== "read_file") bodyHtml = `<pre class="term">${esc(st.preview)}</pre>`;
  if (st.error && st.tool !== "run_command") bodyHtml += `<div class="cstep-error">${esc(st.error)}</div>`;
  if (st.note) bodyHtml += `<div class="meta">Your note: ${esc(st.note)}</div>`;

  const det = pe.querySelector("details");
  setHTML(pe.querySelector("summary"), `${ic}<span class="cstep-label">${label}</span><span class="cstep-meta">${meta.join(" · ")}</span>${bodyHtml ? icon("chev", "chev") : ""}`);
  pe.classList.toggle("nobody", !bodyHtml);
  const bodyEl = pe.querySelector(".cstep-body");
  if (setHTML(bodyEl, bodyHtml)) { const pre = bodyEl.querySelector("pre.term"); if (pre && st.status === "running") pre.scrollTop = pre.scrollHeight; }
  if (!pe._userToggled) {
    const smallDiff = st.diff && st.diff.split("\n").length <= 80;
    det.open = !!bodyHtml && (st.status === "approval" || (st.status === "running" && (st.tool === "run_command" || st.tool === "delegate")) || !!smallDiff || (st.status === "error" && st.tool === "run_command"));
  }
  if (!bodyHtml) det.open = false;

  const ap = pe.querySelector(".cstep-approve");
  if (st.status !== "approval") { setHTML(ap, ""); return; }
  const what = st.server ? `Let ${esc(st.server)} run ${esc(st.app_tool || st.tool)}?` : st.tool === "run_command" ? "Run this command?" : st.tool === "write_file" ? "Write this file?" : "Apply this edit?";
  const always = !st.server ? `<button class="btn ghost sm" data-d="always" title="Switch this session to Autonomous and approve">Approve all</button>`
    : S.user?.is_admin ? `<button class="btn ghost sm" data-d="always" title="Approve, and never ask again for this tool">Always allow</button>` : "";
  if (setHTML(ap, `<div class="approve-bar"><strong>${what}</strong>${st.reason ? `<span class="meta">${esc(st.reason)}</span>` : ""}
      <input class="field" data-note placeholder="Optional note for the agent">
      <button class="btn sm" data-d="yes">Approve</button>
      ${always}
      <button class="btn danger sm" data-d="no">Deny</button></div>`)) {
    ap.querySelectorAll("[data-d]").forEach(b => b.onclick = async () => {
      ap.querySelectorAll("button").forEach(x => x.disabled = true);
      try {
        await api(`/api/code/sessions/${S.code.id}/decide`, { body: { step: st.id, approve: b.dataset.d !== "no", always: b.dataset.d === "always", note: ap.querySelector("[data-note]").value } });
      } catch (e) { toast(e.message); ap.querySelectorAll("button").forEach(x => x.disabled = false); }
    });
  }
}

// ------------------------------------------------------------------ browser panel
// The user's browser runs on the encore server, where agents drive it. This shows its active tab live and
// sends the user's clicks, scrolls and keys to it, so they can watch and take over at any time.
const BP = { es: null, vw: 1280, vh: 800, dismissed: false, chain: Promise.resolve(), pending: 0, lastMove: 0, wheel: null, touch: null, lastDown: null };
const bpOpen = () => !$("browserPane").hidden;

const PREVIEW_STORAGE = `<script>for (const name of ["localStorage", "sessionStorage"]) {
  try { window[name]; } catch {
    const data = new Map();
    Object.defineProperty(window, name, { value: {
      getItem: k => data.has(String(k)) ? data.get(String(k)) : null, setItem: (k, v) => { data.set(String(k), String(v)); },
      removeItem: k => { data.delete(String(k)); }, clear: () => data.clear(), key: i => [...data.keys()][i] ?? null, get length() { return data.size; } } });
  }
}<\/script>`;
const PV = { code: "", online: false, file: null, dismissed: false, auto: "", versions: [], at: 0 };
const canAutoPreview = () => S.settings.auto_preview !== false && !PV.dismissed && innerWidth >= 800;

function autoPreviewReply(content) {
  if (!canAutoPreview()) return;
  const pages = wholePages(content), code = pages.at(-1);
  if (!code || code === PV.auto) return;
  PV.auto = code;
  showPreview(code, null, [...chatPages(), ...pages]);
}
const chatPages = () => S.view === "chat" ? (S.chat?.messages || []).filter(m => m.role === "assistant").flatMap(m => wholePages(m.content)) : [];

async function autoPreviewTurn() {
  const c = S.code, parts = c?.session?.messages.findLast(m => m.role === "assistant")?.parts || [];
  const wrote = parts.filter(p => p.type === "tool" && previewPath(p)).map(p => p.path || p.args?.path);
  if (!wrote.length || !canAutoPreview()) return;
  const path = wrote.findLast(p => /\.html?$/i.test(p)) || (wrote.some(p => /\.(css|m?js)$/i.test(p)) && lastPage()) || wrote.findLast(p => /\.svg$/i.test(p));
  if (path) await previewFile(path, true);
}

function previewDocument(code, online) {
  const web = online ? " https:" : "";
  const policy = `default-src 'none'; script-src 'unsafe-inline' 'unsafe-eval' data: blob:${web}; style-src 'unsafe-inline' data:${web}; img-src data: blob:${web}; ` +
    `font-src data:${web}; media-src data: blob:${web}; connect-src data: blob:${web}; worker-src blob:; frame-src 'none'; form-action 'none'; base-uri 'none'; webrtc 'block'`;
  const svg = /^\s*(<\?xml[^>]*\?>\s*)?(<!doctype svg[^>]*>\s*)?<svg[\s>]/i.test(code);
  return `<!doctype html><meta charset="utf-8"><meta http-equiv="Content-Security-Policy" content="${policy}"><meta name="viewport" content="width=device-width,initial-scale=1">${PREVIEW_STORAGE}` +
    (svg ? `<style>body{margin:0;min-height:100vh;display:grid;place-items:center}svg{max-width:100%;max-height:100vh}</style><body>${code.slice(code.search(/<svg[\s>]/i))}` : code);
}

function runPreview() {
  const frame = document.createElement("iframe");
  frame.title = "Preview"; frame.setAttribute("sandbox", "allow-scripts allow-forms"); frame.referrerPolicy = "no-referrer";
  frame.srcdoc = previewDocument(PV.code, PV.online);
  $("pvView").replaceChildren(frame);
  $("pvTitle").textContent = PV.file?.path || "Preview";
  const missing = PV.file?.missing || [];
  $("pvNote").hidden = !missing.length;
  $("pvNote").textContent = missing.length ? `Not included: ${missing.join(", ")}` : "";
  $("pvNet").hidden = PV.online || !PV.file?.web && !/(?:src|href)\s*=\s*["']?(?:https:)?\/\/|(?:url\(|from|import|fetch)\s*\(?\s*["'`]?https:\/\//i.test(PV.code.replace(/<a\s[^>]*>/gi, ""));
}

function fileVersions(file) {
  const saved = (file.versions || []).map(v => ({ id: v.id, created: v.created }));
  return file.version == null ? [...saved, { code: file.code, file }] : saved;
}
function setVersions(versions, at) {
  PV.versions = versions; PV.at = at;
  $("pvVersions").hidden = versions.length < 2;
  $("pvCount").textContent = `${at + 1} / ${versions.length}`;
  const created = versions[at]?.created;
  $("pvCount").title = created ? `Version from ${fmtTime(created)}` : "";
  $("pvOlder").disabled = at <= 0; $("pvNewer").disabled = at >= versions.length - 1;
}
async function stepVersion(by) {
  const { versions, file } = PV, at = PV.at + by, next = versions[at];
  if (!next) return;
  try {
    const page = next.code != null ? next : await api(`${file.saved}/${next.id}`);
    if (PV.versions !== versions || PV.at !== at - by) return;
    PV.code = page.code; PV.online = false;
    if (file) PV.file = { ...file, ...(next.file || page) };
    setVersions(versions, at);
    runPreview();
  } catch (e) { toast(e.message); }
}
function savePreview() {
  const svg = /^\s*(<\?xml[^>]*\?>\s*)?(<!doctype svg[^>]*>\s*)?<svg[\s>]/i.test(PV.code), kind = svg ? "svg" : "html";
  const name = PV.file ? PV.file.path.split(/[\\/]/).pop() : `${(S.chat?.title || "page").replace(/[^\p{L}\p{N} _-]+/gu, "").trim().slice(0, 60) || "page"}.${kind}`;
  const url = URL.createObjectURL(new Blob([PV.code], { type: svg ? "image/svg+xml" : "text/html" }));
  const link = document.createElement("a");
  link.href = url; link.download = name;
  document.body.appendChild(link); link.click(); link.remove();
  setTimeout(() => URL.revokeObjectURL(url), 10000);
}

async function restartPreview() {
  const file = PV.file;
  if (file && PV.at === PV.versions.length - 1) {
    try {
      const fresh = await file.load();
      if (PV.file !== file) return;
      PV.file = { ...fresh, load: file.load, saved: file.saved }; PV.code = fresh.code;
      const versions = fileVersions(fresh);
      setVersions(versions, versions.length - 1);
    } catch (e) { toast(e.message); return; }
  }
  runPreview();
}

function showPreview(code, file = null, pages = []) {
  if (bpOpen()) { BP.dismissed = true; showBrowser(false); }
  PV.code = code; PV.file = file; PV.online = false;
  if (file) { const versions = fileVersions(file); setVersions(versions, versions.length - 1); }
  else {
    const own = pages.map(x => x.trim()).filter((x, i, all) => all.lastIndexOf(x) === i), at = own.indexOf(code.trim());
    setVersions((at < 0 ? [code] : own).map(x => ({ code: x })), Math.max(at, 0));
  }
  $("previewPane").hidden = false;
  if (innerWidth >= 800 && innerWidth < 1500) setSidebar(false);
  runPreview();
}

function closePreview() {
  $("previewPane").hidden = true; $("pvView").replaceChildren(); PV.code = ""; PV.file = null; PV.versions = []; PV.at = 0;
}
$("pvOlder").onclick = () => stepVersion(-1);
$("pvNewer").onclick = () => stepVersion(1);
$("pvSave").onclick = savePreview;
$("pvReload").onclick = restartPreview;
$("pvHide").onclick = () => { PV.dismissed = true; closePreview(); };
$("pvAllow").onclick = () => { PV.online = true; runPreview(); };

function showBrowser(show = true) {
  if (show) closePreview();
  $("browserPane").hidden = !show;
  $("browserBtn").setAttribute("aria-pressed", String(show));
  if (show && innerWidth >= 800 && innerWidth < 1500) setSidebar(false);     // make room for the chat beside it
  if (show && !BP.es) connectBrowser();
  if (!show && BP.es) { BP.es.close(); BP.es = null; }
}

// An agent started using the browser: show it, unless the user hid it (or the screen is too small to share).
function autoOpenBrowser() {
  if (!bpOpen() && $("previewPane").hidden && !BP.dismissed && innerWidth >= 800) queueMicrotask(() => showBrowser(true));
}

function connectBrowser() {
  const es = BP.es = new EventSource("/api/browser/stream");
  es.onmessage = (e) => {
    const ev = JSON.parse(e.data);
    if (ev.t === "frame") {
      const img = $("bpImg");
      img.src = "data:image/jpeg;base64," + ev.d;
      img.hidden = false;
    } else if (ev.t === "state") paintBrowser(ev);
  };
  es.onerror = () => {
    if (es.readyState === EventSource.CLOSED && BP.es === es) { BP.es = null; setTimeout(() => { if (bpOpen() && !BP.es) connectBrowser(); }, 3000); }
  };
}

function paintBrowser(st) {
  if (st.viewport) { BP.vw = st.viewport.width; BP.vh = st.viewport.height; }
  const url = $("bpUrl");
  if (document.activeElement !== url) url.value = st.open && st.url && st.url !== "about:blank" ? st.url : "";
  const tabs = st.open ? st.tabs || [] : [];
  setHTML($("bpTabs"), tabs.length ? tabs.map(t => `<button class="bp-tab ${t.active ? "on" : ""}" data-tab="${t.n}" title="${esc(t.url)}"><span>${esc(t.title || (t.url !== "about:blank" && host(t.url)) || "New tab")}</span>${tabs.length > 1 ? `<i class="x" data-close="${t.n}" title="Close tab">${icon("x")}</i>` : ""}</button>`).join("") +
    `<button class="bp-tab add" data-newtab title="New tab" aria-label="New tab">${icon("plus")}</button>` : "");
  $("bpBusy").hidden = !st.busy;
  if (st.busy) setHTML($("bpBusy"), `<span class="spin"></span><span>encore: ${esc(st.busy)}</span>`);
  if (!st.open) {
    $("bpImg").hidden = true;
    setHTML($("bpEmpty"), st.available === false ? `The browser isn't set up on this encore server.<br><span class="faint">${esc(st.problem || "")}</span>` :
      "No browser open. Enter an address above, or turn on web access and ask encore to use the browser.");
  } else setHTML($("bpEmpty"), "");
}

function bpPoint(e) {
  const r = $("bpImg").getBoundingClientRect();
  return { x: (e.clientX - r.left) / r.width * BP.vw, y: (e.clientY - r.top) / r.height * BP.vh };
}

// Inputs go one at a time, in order; mouse moves are skipped while others are still on their way.
function bpQueue(body, droppable = false) {
  if (droppable && BP.pending) return;
  BP.pending++;
  BP.chain = BP.chain.then(() => api("/api/browser/input", { body })).catch(e => { if (!droppable) toast(e.message); }).finally(() => { BP.pending--; });
}

function bpWheel(e, dx, dy) {
  const w = BP.wheel || (BP.wheel = { dx: 0, dy: 0, ...bpPoint(e) });
  w.dx += dx; w.dy += dy;
  if (!BP.wheelTimer) BP.wheelTimer = setTimeout(() => {
    const w = BP.wheel; BP.wheel = null; BP.wheelTimer = null;
    bpQueue({ kind: "wheel", x: w.x, y: w.y, dx: w.dx, dy: w.dy });
  }, 60);
}

function focusBrowserKeys() { $("bpKeys").focus({ preventScroll: true }); }

(function wireBrowser() {
  const img = $("bpImg"), keys = $("bpKeys"), view = $("bpView");
  const buttonName = (e) => ["left", "middle", "right"][e.button] || "left";
  $("browserBtn").onclick = () => { const show = !bpOpen(); BP.dismissed = !show; showBrowser(show); };
  $("bpHide").onclick = () => { BP.dismissed = true; showBrowser(false); };
  $("bpBack").onclick = () => bpQueue({ kind: "back" });
  $("bpForward").onclick = () => bpQueue({ kind: "forward" });
  $("bpReload").onclick = () => bpQueue({ kind: "reload" });
  $("bpKeyboard").onclick = focusBrowserKeys;
  // Fit the page to the panel, or show it at its real size (on a phone: pan it with a finger, tap to click).
  $("bpZoom").onclick = () => {
    const on = !view.classList.contains("zoomed");
    view.classList.toggle("zoomed", on);
    $("bpZoom").setAttribute("aria-pressed", String(on));
    $("bpZoom").title = on ? "Fit to the panel" : "Actual size";
  };
  $("bpQuit").onclick = () => api("/api/browser/close", { body: {} }).catch(e => toast(e.message));
  $("bpUrlForm").onsubmit = (e) => {
    e.preventDefault();
    const url = $("bpUrl").value.trim();
    if (!url) return;
    bpQueue({ kind: "open", url });
    $("bpUrl").blur();
  };
  $("bpTabs").onclick = (e) => {
    const close = e.target.closest("[data-close]"), tab = e.target.closest("[data-tab]");
    if (close) bpQueue({ kind: "close_tab", tab: +close.dataset.close });
    else if (tab) bpQueue({ kind: "switch_tab", tab: +tab.dataset.tab });
    else if (e.target.closest("[data-newtab]")) { bpQueue({ kind: "new_tab" }); $("bpUrl").focus(); }
  };
  document.addEventListener("click", (e) => {
    const button = e.target.closest("[data-preview-file]");
    if (!button) return;
    e.preventDefault(); e.stopPropagation();
    button.disabled = true;
    previewFile(button.dataset.previewFile).finally(() => { button.disabled = false; });
  });
  document.addEventListener("click", (e) => {
    if (!e.target.closest("[data-view-browser]")) return;
    e.preventDefault(); e.stopPropagation();
    BP.dismissed = false; showBrowser(true);
  });

  // Mouse: presses, releases and moves as they happen. Touch: a tap clicks and a drag scrolls the page.
  img.addEventListener("pointerdown", (e) => {
    if (e.pointerType !== "mouse") {
      BP.touch = { x: e.clientX, y: e.clientY, moved: false };
      if (!view.classList.contains("zoomed")) img.setPointerCapture(e.pointerId);
      return;
    }
    e.preventDefault();
    img.setPointerCapture(e.pointerId);
    focusBrowserKeys();
    const p = bpPoint(e), last = BP.lastDown, now = Date.now();
    const count = last && now - last.t < 450 && Math.hypot(p.x - last.x, p.y - last.y) < 6 ? Math.min(last.count + 1, 3) : 1;
    BP.lastDown = { ...p, t: now, count };
    bpQueue({ kind: "down", ...p, button: buttonName(e), count });
  });
  img.addEventListener("pointermove", (e) => {
    if (e.pointerType !== "mouse") {
      const t = BP.touch;
      if (!t) return;
      if (view.classList.contains("zoomed")) {      // the finger pans the zoomed view here; a move isn't a tap
        if (Math.hypot(t.x - e.clientX, t.y - e.clientY) >= 8) t.moved = true;
        return;
      }
      const dx = t.x - e.clientX, dy = t.y - e.clientY;
      if (!t.moved && Math.hypot(dx, dy) < 8) return;
      t.moved = true; t.x = e.clientX; t.y = e.clientY;
      const k = BP.vw / img.getBoundingClientRect().width;
      bpWheel(e, dx * k, dy * k);
      return;
    }
    const now = Date.now();
    if (now - BP.lastMove < (e.buttons ? 40 : 120)) return;
    BP.lastMove = now;
    bpQueue({ kind: "move", ...bpPoint(e) }, true);
  });
  img.addEventListener("pointerup", (e) => {
    if (e.pointerType === "mouse") bpQueue({ kind: "up", ...bpPoint(e), button: buttonName(e), count: BP.lastDown?.count || 1 });
    else if (BP.touch && !BP.touch.moved) { const p = bpPoint(e); bpQueue({ kind: "down", ...p }); bpQueue({ kind: "up", ...p }); }
    BP.touch = null;
  });
  img.addEventListener("pointercancel", () => { BP.touch = null; });
  img.addEventListener("contextmenu", (e) => e.preventDefault());
  img.addEventListener("wheel", (e) => {
    e.preventDefault();
    const k = e.deltaMode === 1 ? 40 : e.deltaMode === 2 ? BP.vh : 1;
    bpWheel(e, e.deltaX * k, e.deltaY * k);
  }, { passive: false });

  // Keys: named keys and shortcuts go as key presses; typed text (including phone keyboards and pastes) as text.
  const NAMED = new Set(["Enter", "Backspace", "Tab", "Escape", "Delete", "Home", "End", "PageUp", "PageDown", "Insert",
    "ArrowUp", "ArrowDown", "ArrowLeft", "ArrowRight"]);
  keys.addEventListener("focus", () => view.classList.add("focused"));
  keys.addEventListener("blur", () => view.classList.remove("focused"));
  keys.addEventListener("keydown", (e) => {
    if (e.isComposing || ["Unidentified", "Process", "Dead", "Control", "Alt", "Shift", "Meta"].includes(e.key)) return;
    if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === "v") return;     // the paste event sends the text
    const named = NAMED.has(e.key) || /^F\d{1,2}$/.test(e.key);
    if (!named && !e.ctrlKey && !e.metaKey && !e.altKey) return;           // ordinary typing: the input event sends it
    e.preventDefault();
    const mods = [e.ctrlKey && "Control", e.altKey && "Alt", e.shiftKey && "Shift", e.metaKey && "Meta"].filter(Boolean);
    const key = e.key === " " ? "Space" : e.key.length === 1 ? e.key.toLowerCase() : e.key;
    bpQueue({ kind: "key", key: [...mods, key].join("+") });
  });
  keys.addEventListener("input", (e) => {
    if (e.inputType === "deleteContentBackward" && !keys.value) bpQueue({ kind: "key", key: "Backspace" });
    else if (e.inputType === "insertLineBreak") bpQueue({ kind: "key", key: "Enter" });
    if (keys.value) { bpQueue({ kind: "text", text: keys.value.replace(/\n/g, "") }); keys.value = ""; }
  });
  keys.addEventListener("paste", (e) => {
    const text = e.clipboardData?.getData("text");
    if (text) { e.preventDefault(); bpQueue({ kind: "text", text }); }
  });
})();

// Offline shell; API responses are never cached.
if ("serviceWorker" in navigator && window.isSecureContext) {
  window.addEventListener("load", () => navigator.serviceWorker.register("/sw.js", { updateViaCache: "none" }).catch(() => {}));
}
function syncViewport() {
  document.documentElement.style.setProperty("--app-height", `${window.visualViewport?.height || innerHeight}px`);
}
syncViewport();
window.visualViewport?.addEventListener("resize", syncViewport);
window.addEventListener("resize", syncViewport);
if (innerWidth < 800) setSidebar(false);

boot().catch(e => { document.body.innerHTML = `<div class="empty-note">Can't reach the server: ${esc(e.message)}</div>`; });
