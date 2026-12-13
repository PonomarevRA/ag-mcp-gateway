// The page never persists the access token or trusts client-side role assertions.
const byId = id => document.getElementById(id);
const redirect = location.origin + "/admin";
const exchangeKey = "ag-gateway-pkce";
const state = {
  token: null, baseline: null, groups: [], catalog: [], selected: 0,
  dirty: false, conflict: false, saving: false, reading: false, readId: 0, action: null,
  generation: 0, timer: null, expires: null
};

/** Treat all identity provider and API values as text, including tool names. */
function node(tag, value = "", className = "") {
  const element = document.createElement(tag);
  element.textContent = value;
  element.className = className;
  return element;
}

function encode(bytes) {
  return btoa(String.fromCharCode(...bytes)).replaceAll("+", "-").replaceAll("/", "_").replace(/=+$/, "");
}

const nonce = () => encode(crypto.getRandomValues(new Uint8Array(32)));

/** Load only operator-configured endpoints from this origin. */
async function configuration() {
  const response = await fetch("/admin/login.json", {cache: "no-store", redirect: "error"});
  if (!response.ok) throw new Error("configuration");
  const config = await response.json();
  for (const address of [config.authorization_endpoint, config.token_endpoint, config.issuer]) {
    const url = new URL(address);
    if (url.protocol !== "https:" || url.username || url.password || url.hash) throw new Error("endpoint");
  }
  return config;
}

/** Start the public client flow. No client secret or refresh token is needed. */
async function beginLogin() {
  byId("login").disabled = true;
  try {
    const config = await configuration();
    const verifier = nonce();
    const csrf = nonce();
    const digest = await crypto.subtle.digest("SHA-256", new TextEncoder().encode(verifier));
    const url = new URL(config.authorization_endpoint);
    const params = {
      client_id: config.client_id, redirect_uri: redirect, response_type: "code",
      scope: config.scope, state: csrf, code_challenge_method: "S256",
      code_challenge: encode(new Uint8Array(digest))
    };
    for (const [name, value] of Object.entries(params)) url.searchParams.set(name, value);
    sessionStorage.setItem(exchangeKey, JSON.stringify({state: csrf, verifier}));
    location.assign(url.href);
  } catch {
    showEntry("Вход недоступен. Проверьте подключение и настройки SSO.");
  }
}

/** Consume the one-time verifier before exchanging a callback, even on failure. */
async function initialize() {
  const params = new URLSearchParams(location.search);
  history.replaceState(null, "", "/admin");
  try {
    const pending = sessionStorage.getItem(exchangeKey);
    sessionStorage.removeItem(exchangeKey);
    if (params.has("error")) throw new Error("cancelled");
    if (!params.has("code")) {
      showEntry("Войдите с корпоративной учётной записью для управления группами и просмотра реплик.");
      return;
    }
    const saved = JSON.parse(pending);
    if (!saved?.state || !saved.verifier || saved.state !== params.get("state") ||
        params.getAll("state").length !== 1 || params.getAll("code").length !== 1) throw new Error("state");
    const config = await configuration();
    if (params.has("iss") && params.get("iss") !== config.issuer) throw new Error("issuer");
    const response = await fetch(config.token_endpoint, {
      method: "POST", cache: "no-store", credentials: "omit", redirect: "error",
      body: new URLSearchParams({
        grant_type: "authorization_code", client_id: config.client_id, redirect_uri: redirect,
        code: params.get("code"), code_verifier: saved.verifier
      })
    });
    if (!response.ok) throw new Error("exchange");
    const result = await response.json();
    if (result.token_type?.toLowerCase() !== "bearer" || !result.access_token) throw new Error("token");
    state.token = result.access_token;
    if (Number.isFinite(result.expires_in)) {
      state.expires = setTimeout(() => showEntry("Срок действия входа истёк. Войдите снова."), result.expires_in * 1000);
    }
    byId("logout").hidden = false;
    state.timer = setInterval(() => { if (!document.hidden) refresh(); }, 15000);
    await refresh();
  } catch {
    showEntry("Не удалось завершить вход. Повторите авторизацию через SSO.");
  }
}

/** Ignore outstanding responses from an ended session and clear all protected content. */
function showEntry(message) {
  clearInterval(state.timer);
  clearTimeout(state.expires);
  state.generation++;
  state.readId++;
  state.reading = false;
  state.action = null;
  state.token = null;
  state.baseline = null;
  state.catalog = [];
  state.groups = [];
  state.dirty = false;
  byId("confirm").close();
  byId("workspace").hidden = byId("logout").hidden = true;
  byId("entry").hidden = byId("login").hidden = byId("login").disabled = false;
  byId("entry-message").textContent = message;
  for (const id of ["groups", "servers", "replicas", "summary"]) byId(id).replaceChildren();
  for (const id of ["group", "rpm", "filter"]) byId(id).value = "";
}

/** Authenticated calls stay same-origin and never replay a failed policy write. */
async function api(path, body) {
  const generation = state.generation;
  const response = await fetch("/api/admin/" + path, {
    method: body ? "PUT" : "GET", cache: "no-store", mode: "same-origin", redirect: "error",
    credentials: "omit", signal: AbortSignal.timeout(12000),
    headers: {Authorization: "Bearer " + state.token, "Content-Type": "application/json"},
    body: body && JSON.stringify(body)
  });
  if (generation !== state.generation) return null;
  if (response.status === 401 || response.status === 403) {
    showEntry(response.status === 401 ? "Войдите снова, чтобы продолжить." :
      "У этой учётной записи нет доступа к панели. Нужна роль администратора Gateway.");
    return null;
  }
  if (!response.ok) throw response.status;
  const data = body ? true : await response.json();
  return generation === state.generation ? data : null;
}

/** Update health independently of the editor. Keep open replica disclosures and focus. */
function renderReplicas(replicas, revision) {
  const root = byId("replicas");
  const previous = new Map(Array.from(root.querySelectorAll("details"), item => [item.dataset.id, item]));
  const ready = replicas.filter(replica => replica.ready).length;
  byId("health").textContent = "Готовы " + ready + " из " + replicas.length;
  byId("health").className = ready && ready === replicas.length ? "good" : "warning";
  if (!replicas.length) {
    root.replaceChildren(node("p", "Реплики ещё не передали данные."));
    return;
  }
  root.querySelector("p")?.remove();
  for (const replica of replicas) {
    let details = previous.get(replica.id);
    if (!details) {
      details = node("details");
      details.dataset.id = replica.id;
      details.append(node("summary"), node("div"));
      root.append(details);
    }
    previous.delete(replica.id);
    const title = details.firstChild;
    const time = new Date(replica.seen * 1000).toLocaleTimeString("ru-RU");
    const fresh = replica.revision === revision;
    const status = (replica.ready ? "Готова" : "Не готова") +
      " · версия " + replica.revision + (fresh ? "" : " расходится") + " · " + time;
    title.replaceChildren(document.createTextNode(replica.id),
      node("small", status, replica.ready && fresh ? "good" : "warning"));
    const rows = details.lastChild;
    rows.replaceChildren();
    for (const backend of replica.backends) {
      const row = node("div", backend.name, "row server-row");
      row.append(node("small", (backend.status === "ready" ? "Готов" : backend.status) +
        " · инструментов " + backend.tools));
      rows.append(row);
    }
  }
  for (const stale of previous.values()) stale.remove();
}

/** Mark a stale draft without silently overriding edits or stepping over an intervening revision. */
function conflict() {
  state.conflict = true;
  byId("notice").textContent = "Политика уже изменилась. Сверьте черновик и загрузите текущую версию заново.";
  updateDraft();
}

/** Newer cluster reads update replica health, while dirty or focused edits stay put. */
async function refresh(replace = false) {
  if (!state.token || state.saving || (state.reading && !replace)) return;
  const requestId = ++state.readId;
  state.reading = true;
  try {
    const data = await api("cluster");
    if (!data || state.saving || state.readId !== requestId) return;
    byId("entry").hidden = true;
    byId("workspace").hidden = false;
    byId("sync").textContent = "Обновлено в " + new Date().toLocaleTimeString("ru-RU");
    renderReplicas(data.replicas, data.revision);
    if (!state.conflict) byId("notice").textContent = "";
    if (!replace && state.baseline) {
      if (state.baseline.revision !== data.revision) conflict();
      return;
    }
    state.baseline = data;
    state.groups = structuredClone(data.groups);
    state.catalog = data.catalog;
    state.selected = 0;
    state.conflict = false;
    byId("notice").textContent = "";
    byId("revision").textContent = "Версия " + data.revision;
    renderRule();
    updateDraft();
  } catch {
    if (!state.token || state.readId !== requestId) return;
    if (!state.baseline) showEntry("Не удалось получить состояние кластера. Войдите позже.");
    else byId("notice").textContent = "Кластер недоступен. Показаны последние данные. Повторим через 15 секунд.";
  } finally {
    if (state.readId === requestId) state.reading = false;
  }
}

const selected = () => state.groups[state.selected];

/** Render group choices in policy order and identify only the active one. */
function renderGroups() {
  const root = byId("groups");
  root.replaceChildren();
  state.groups.forEach((rule, index) => {
    const button = node("button", rule.group || "Новая группа", "choice");
    button.append(node("small", "Квота " + (rule.rpm || "—") + " в минуту"));
    if (state.selected === index) button.setAttribute("aria-current", "true");
    button.onclick = () => {
      state.selected = index;
      renderRule();
      byId("group").focus();
    };
    root.append(button);
  });
  byId("add").disabled = state.groups.length >= 128;
}

/** Load just one draft into the form. Switching groups never writes the policy. */
function renderRule() {
  renderGroups();
  const rule = selected();
  byId("empty").hidden = Boolean(rule);
  byId("rule").hidden = !rule;
  if (!rule) return;
  byId("group").value = rule.group;
  byId("rpm").value = rule.rpm || "";
  byId("filter").value = "";
  renderTools();
}

/** Grant either all tools on one server, including future ones, or an exact subset. */
function changeGrant(name, enabled) {
  const rule = selected();
  const prefix = name.split(".")[0] + ".";
  if (name === prefix + "*") rule.tools = rule.tools.filter(tool => !tool.startsWith(prefix));
  else rule.tools = rule.tools.filter(tool => tool !== name);
  if (enabled) rule.tools.push(name);
  updateDraft();
}

/** Reconcile checked states in place so keyboard focus survives a grant change. */
function syncServer(details, wildcard) {
  const tools = selected().tools;
  for (const input of details.querySelectorAll("input")) {
    input.disabled = input.value !== wildcard && tools.includes(wildcard);
    input.checked = input.disabled || tools.includes(input.value);
  }
  byId("total").textContent = "Выбрано правил " + tools.length + " из 512";
}

/** Keep absent catalog entries visible for revocation. Never drop them on refresh. */
function renderTools() {
  const rule = selected();
  const search = byId("filter").value.trim().toLowerCase();
  const root = byId("servers");
  const servers = new Map();
  const available = new Set(state.catalog);
  for (const tool of new Set([...state.catalog, ...rule.tools])) {
    const server = tool.split(".")[0];
    if (!servers.has(server)) servers.set(server, []);
    if (tool !== server + ".*" && tool.toLowerCase().includes(search)) servers.get(server).push(tool);
  }
  const expanded = new Set(Array.from(root.querySelectorAll("details[open]"), el => el.dataset.name));
  root.replaceChildren();
  for (const [server, tools] of servers) {
    if (search && !tools.length && !server.toLowerCase().includes(search)) continue;
    const details = node("details");
    const wildcard = server + ".*";
    details.dataset.name = server;
    details.open = Boolean(search) || expanded.has(server) || servers.size === 1;
    details.append(node("summary", server + " · " + tools.length));
    for (const name of [wildcard, ...tools]) {
      const label = node("label");
      const input = node("input");
      input.type = "checkbox";
      input.value = name;
      const title = name === wildcard ? "Все инструменты сервера, включая будущие" :
        name.slice(server.length + 1) + (available.has(name) ? "" : " · вне каталога");
      label.append(input, node("span", title));
      input.onchange = () => {
        changeGrant(name, input.checked);
        syncServer(details, wildcard);
      };
      details.append(label);
    }
    syncServer(details, wildcard);
    root.append(details);
  }
  if (!root.childElementCount) root.append(node("p", "Совпадений нет."));
  byId("total").textContent = "Выбрано правил " + rule.tools.length + " из 512";
}

/** Check every rule, including edits in a group that is no longer selected. */
function validationError() {
  const names = new Set();
  for (const [i, rule] of state.groups.entries()) {
    const prefix = "Группа " + (i + 1) + ". ";
    if (!rule.group || rule.group.trim() !== rule.group || /[\u0000-\u001f\u007f]/.test(rule.group))
      return prefix + "Введите имя без крайних пробелов.";
    if (names.has(rule.group)) return prefix + "Имя уже используется.";
    names.add(rule.group);
    if (!Number.isInteger(rule.rpm) || rule.rpm < 1 || rule.rpm > 100000)
      return prefix + "Введите целую квоту от 1 до 100 000.";
    if (!rule.tools.length || rule.tools.length > 512) return prefix + "Выберите от 1 до 512 правил доступа.";
  }
  return "";
}

function updateDraft() {
  const error = validationError();
  state.dirty = JSON.stringify(state.groups) !== JSON.stringify(state.baseline.groups);
  byId("save").disabled = !state.dirty || !!error || state.conflict || state.saving;
  byId("draft").textContent = error || (state.conflict ? "Версия устарела" :
    state.dirty ? "Есть несохранённые изменения" : "Изменений нет");
}

/** Replace the dialog contents using DOM text nodes only. */
function ask(title, label, rows, action) {
  byId("confirmation").textContent = title;
  byId("apply").textContent = label;
  byId("summary").replaceChildren(...rows);
  state.action = action;
  byId("confirm").showModal();
}

/** Show the effective change before applying it to every replica. */
function reviewChanges() {
  if (state.conflict || !state.dirty || validationError()) return;
  const previous = new Map(state.baseline.groups.map(rule => [rule.group, rule]));
  const rows = [node("p", "Правила изменятся на всех репликах Gateway. Звёздочка разрешает весь сервер, включая будущие инструменты.")];
  for (const rule of state.groups) {
    const old = previous.get(rule.group);
    previous.delete(rule.group);
    if (JSON.stringify(rule) === JSON.stringify(old)) continue;
    const quota = (old ? old.rpm + " → " : "") + rule.rpm + " запросов в минуту";
    rows.push(node("strong", rule.group + " · " + quota));
    const added = rule.tools.filter(tool => !old?.tools.includes(tool));
    const removed = old?.tools.filter(tool => !rule.tools.includes(tool));
    if (added.length) rows.push(node("p", "Разрешить " + added.join(", ")));
    if (removed?.length) rows.push(node("p", "Отозвать " + removed.join(", "), "warning"));
  }
  for (const group of previous.keys()) rows.push(node("p", "Удалить группу " + group, "warning"));
  if (!state.groups.length) rows.push(node("p", "Доступ по группам будет закрыт. Персональные правила сохранятся.", "warning"));
  ask("Применить изменения?", "Применить ко всем репликам", rows, publish);
}

/** Keep the draft if a confirmation fails. Never infer that a timed-out PUT was lost. */
async function publish() {
  if (state.conflict || state.saving) return;
  state.readId++;
  state.reading = false;
  state.saving = true;
  byId("workspace").inert = true;
  byId("draft").textContent = "Сохраняем…";
  try {
    const saved = await api("policy", {revision: state.baseline.revision, groups: state.groups});
    if (saved) {
      state.saving = false;
      state.conflict = true;
      await refresh(true);
      if (!state.conflict) byId("draft").textContent = "Изменения сохранены";
    }
  } catch (status) {
    if (!state.token) return;
    if (status === 409) conflict();
    else {
      if (status !== 422 && status !== 400) state.conflict = true;
      byId("notice").textContent = status === 422 || status === 400 ?
        "Сервер отклонил политику. Проверьте группы, инструменты и квоты." :
        "Не удалось подтвердить запись. Перед повтором сверьте текущую версию.";
      updateDraft();
    }
  } finally {
    state.saving = false;
    byId("workspace").inert = false;
    byId("draft").scrollIntoView({block: "nearest"});
  }
}

byId("login").onclick = beginLogin;
byId("logout").onclick = () => showEntry("Вы вышли из панели. Корпоративный сеанс SSO может оставаться активным.");
byId("apply").onclick = () => {
  byId("confirm").close();
  state.action();
};
byId("cancel").onclick = () => byId("confirm").close();
byId("add").onclick = () => {
  state.groups.push({group: "", tools: [], rpm: 60});
  state.selected = state.groups.length - 1;
  renderRule();
  updateDraft();
  byId("group").focus();
};
byId("remove").onclick = () => {
  state.groups.splice(state.selected, 1);
  state.selected = Math.max(0, state.selected - 1);
  renderRule();
  updateDraft();
  byId("add").focus();
};
byId("group").oninput = event => {
  selected().group = event.target.value;
  renderGroups();
  updateDraft();
};
byId("rpm").oninput = event => {
  selected().rpm = event.target.valueAsNumber;
  renderGroups();
  updateDraft();
};
byId("filter").oninput = renderTools;
byId("save").onclick = reviewChanges;
byId("reset").onclick = () => {
  if (!state.dirty) return refresh(true);
  ask("Загрузить текущую политику?", "Загрузить заново",
    [node("p", "Ваши несохранённые изменения будут потеряны.")], () => refresh(true));
};
window.addEventListener("pagehide", () => {
  if (state.token) showEntry("Войдите снова.");
});
initialize();
