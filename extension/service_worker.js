const host = "com.gemini_mcp.tab_fixture";
const IDLE_POLL_MS = 400;
const RECONNECT_MS = 1000;
const BIND_ERRORS = ["tab_pairing_denied", "foreground_changed", "browser_disconnected", "viewport_unverified"];
let port;
let waiting;
let lease;
let timer;
let idleTimer;
let reconnectTimer;
let connecting = false;
let manual = false;
let epoch;
let focusGeneration = 0;
let navigation = 0;
let reloading = false;

function connect() {
  if (port || connecting || manual) return;
  connecting = true;
  try {
    const current = chrome.runtime.connectNative(host);
    port = current;
    current.onMessage.addListener(reply => {
      if (port !== current) return;
      if (reply && reply.type === "ready") {
        epoch = reply.epoch;
        return;
      }
      if (!waiting) return;
      const complete = waiting;
      waiting = undefined;
      clearTimeout(complete.timeout);
      complete.resolve(reply);
    });
    current.onDisconnect.addListener(() => {
      if (port !== current) return;
      void chrome.runtime.lastError;
      port = undefined;
      epoch = undefined;
      if (waiting) {
        clearTimeout(waiting.timeout);
        waiting.reject(new Error("tab_bridge_disconnected"));
        waiting = undefined;
      }
      clearTimeout(timer);
      clearTimeout(idleTimer);
      if (lease) {
        const suspended = lease;
        timer = setTimeout(() => void resume(suspended), 350);
      }
      scheduleReconnect();
    });
    scheduleIdlePoll();
  } catch {
    port = undefined;
    scheduleReconnect();
  } finally {
    connecting = false;
  }
}

function scheduleReconnect() {
  if (manual || reconnectTimer) return;
  reconnectTimer = setTimeout(() => {
    reconnectTimer = undefined;
    connect();
  }, RECONNECT_MS);
}

function scheduleIdlePoll() {
  clearTimeout(idleTimer);
  if (port && !lease && !manual && !reloading) idleTimer = setTimeout(() => void idlePoll(), IDLE_POLL_MS);
}

function disconnect(current) {
  if (port !== current) return;
  port = undefined;
  current.disconnect();
  if (waiting) {
    clearTimeout(waiting.timeout);
    waiting.reject(new Error("tab_bridge_disconnected"));
    waiting = undefined;
  }
}

function exchange(type, fields = {}) {
  if (!port || waiting) throw new Error("tab_bridge_unavailable");
  return new Promise((resolve, reject) => {
    const current = port;
    waiting = {resolve, reject, timeout: setTimeout(() => {
      disconnect(current);
      if (lease) void resume(lease);
    }, 2200)};
    current.postMessage({v: 1, type, ...fields});
  });
}

async function clearLease() {
  const previous = lease;
  lease = undefined;
  navigation++;
  reloading = false;
  clearTimeout(timer);
  if (port && !waiting) {
    const current = port;
    try { await exchange("revoke"); } catch { /* V2 also observes the disconnect. */ }
    disconnect(current);
  } else if (port) {
    disconnect(port);
  }
  if (previous) {
    try {
      await chrome.tabs.sendMessage(previous.tab, {op: "clear"}, {documentId: previous.document});
    } catch { /* Closing or navigating the document destroys its references. */ }
  }
  await chrome.storage.session.remove("tabLease");
}

async function idlePoll() {
  idleTimer = undefined;
  if (!port || lease || manual || reloading || connecting) return;
  try {
    const task = await exchange("poll");
    if (task && task.op === "bind" && task.request) {
      await bindActive(task);
      return;
    }
  } catch { /* A reconnect or revoke will reschedule the poll. */ }
  scheduleIdlePoll();
}

async function bindActive(task) {
  let code = "tab_pairing_denied";
  try {
    const [tab] = await chrome.tabs.query({active: true, lastFocusedWindow: true});
    if (!tab || tab.id == null || !tab.url) throw new Error(code);
    const origin = new URL(tab.url).origin;
    if (!/^https:\/\/[^/]+$/.test(origin) && !/^http:\/\/127\.0\.0\.1:\d+$/.test(origin)) throw new Error(code);
    if (origin !== task.origin) throw new Error(code);
    const [frame] = await chrome.scripting.executeScript({
      target: {tabId: tab.id}, func: () => null
    });
    if (!frame || !frame.documentId) throw new Error(code);
    await chrome.scripting.executeScript({
      target: {tabId: tab.id, documentIds: [frame.documentId]}, files: ["content_script.js"]
    });
    const reply = await exchange("claim", {
      pairing: task.pairing, tab: tab.id, origin, document: frame.documentId
    });
    if (!reply.ok) throw new Error(reply.code || code);
    lease = {tab: tab.id, origin, document: frame.documentId, lease: reply.lease};
    await chrome.storage.session.set({tabLease: lease});
    void poll();
  } catch (error) {
    const reported = error && error.message;
    try {
      await exchange("bind_reply", {
        request: task.request, code: BIND_ERRORS.includes(reported) ? reported : code
      });
    } catch { /* The bridge may already be reconnecting. */ }
    if (lease) await clearLease();
    scheduleIdlePoll();
  }
}

async function poll() {
  const current = lease;
  if (!current || !port || reloading) return;
  try {
    const task = await exchange("poll");
    if (!task.ok) {
      await clearLease();
      return;
    }
    if (task.request && lease === current && !reloading) {
      const generation = focusGeneration;
      const tab = await chrome.tabs.get(current.tab);
      const window = await chrome.windows.get(tab.windowId);
      const result = await chrome.tabs.sendMessage(current.tab, {
        op: task.op, ref: task.ref
      }, {documentId: current.document});
      if (lease !== current || !port || reloading) return;
      const reply = await exchange("reply", {
        request: task.request,
        result: {...result, document: current.document, focusGeneration: generation,
          active: tab.active && window.focused && generation === focusGeneration}
      });
      if (!reply.ok) {
        await clearLease();
        return;
      }
    }
    if (lease === current && !reloading) timer = setTimeout(() => void poll(), 60);
  } catch {
    if (port && lease === current) await clearLease();
  }
}

async function resume(saved) {
  if (connecting || port || !saved) return;
  connecting = true;
  lease = saved;
  try {
    const ack = await chrome.tabs.sendMessage(saved.tab, {op: "identify"}, {documentId: saved.document});
    if (ack.origin !== saved.origin || lease !== saved) throw new Error();
    connecting = false;
    connect();
    if (!port) throw new Error();
    if (!(await exchange("resume", saved)).ok) throw new Error();
    void poll();
  } catch {
    await clearLease();
  } finally {
    connecting = false;
  }
}

async function pair(id, pairing) {
  if (connecting || lease) return {ok: false, code: "tab_lease_busy"};
  manual = false;
  if (!port) connect();
  if (!port) return {ok: false, code: "tab_bridge_unavailable"};
  connecting = true;
  try {
    const tab = await chrome.tabs.get(id);
    if (!tab.active || !tab.url) throw new Error();
    const origin = new URL(tab.url).origin;
    if (!origin.startsWith("https://") &&
        (!/^http:\/\/127\.0\.0\.1:\d+$/.test(origin) || origin.endsWith(":8001"))) throw new Error();
    // Ask V2 to validate the code before injecting or reading the page DOM.
    const [frame] = await chrome.scripting.executeScript({
      target: {tabId: id}, func: () => null
    });
    const claim = {tab: id, origin, document: frame.documentId};
    const reply = await exchange("claim", {...claim, pairing});
    if (!reply.ok) {
      await clearLease();
      return reply;
    }
    const saved = {...claim, lease: reply.lease};
    lease = saved;
    await chrome.scripting.executeScript({
      target: {tabId: id, documentIds: [frame.documentId]}, files: ["content_script.js"]
    });
    if (lease !== saved) throw new Error();
    await chrome.storage.session.set({tabLease: saved});
    void poll();
    return {ok: true};
  } catch {
    await clearLease();
    return {ok: false, code: "tab_pairing_denied"};
  } finally {
    connecting = false;
  }
}

async function documentUpdated(tab, change, info) {
  const current = lease;
  if (!current || tab !== current.tab) return;
  let origin;
  try { origin = new URL(change.url || info?.url || info?.pendingUrl || current.origin).origin; }
  catch { origin = ""; }
  if (origin !== current.origin) {
    await clearLease();
    return;
  }
  if (!(change.url || change.status === "loading" || change.status === "complete")) return;
  if (!reloading && change.status === "complete" && !change.url) return;
  const begin = !reloading;
  const generation = begin ? ++navigation : navigation;
  reloading = true;
  clearTimeout(timer);
  try {
    while (waiting && lease === current && generation === navigation) {
      await new Promise(resolve => setTimeout(resolve, 15));
    }
    if (lease !== current || generation !== navigation || !port) return;
    if (begin) {
      const reply = await exchange("document_lost", {tab, origin});
      if (!reply.ok) throw new Error();
      await chrome.storage.session.remove("tabLease");
    }
    if (change.status !== "complete" && !(change.url && info?.status === "complete")) return;
    const actual = await chrome.tabs.get(tab);
    if (new URL(actual.url).origin !== origin || actual.status !== "complete") throw new Error();
    const [frame] = await chrome.scripting.executeScript({
      target: {tabId: tab}, func: () => null
    });
    if (lease !== current || generation !== navigation) return;
    await chrome.scripting.executeScript({
      target: {tabId: tab, documentIds: [frame.documentId]}, files: ["content_script.js"]
    });
    if (lease !== current || generation !== navigation) return;
    const reply = await exchange("document_ready", {tab, origin, document: frame.documentId});
    if (!reply.ok) throw new Error();
    const fresh = {...current, document: frame.documentId};
    lease = fresh;
    reloading = false;
    await chrome.storage.session.set({tabLease: fresh});
    void poll();
  } catch {
    if (lease === current) await clearLease();
  }
}

chrome.runtime.onMessage.addListener((message, sender, sendResponse) => {
  if (sender.url !== chrome.runtime.getURL("pair.html")) return;
  if (message.type === "status") {
    sendResponse({connected: Boolean(port), epoch, manual,
      lease: lease ? {tab: lease.tab, origin: lease.origin} : null});
    return;
  }
  if (message.type === "disconnect") {
    manual = true;
    void clearLease().then(() => {
      if (port) disconnect(port);
      sendResponse({ok: true});
    });
    return true;
  }
  if (message.type === "reconnect") {
    manual = false;
    connect();
    sendResponse({ok: true});
    return;
  }
  if (message.type !== "pair") return;
  void pair(message.tab, message.pairing).then(sendResponse);
  return true;
});
chrome.tabs.onRemoved.addListener(tab => { if (tab === lease?.tab) void clearLease(); });
chrome.tabs.onActivated.addListener(() => { focusGeneration++; });
chrome.windows.onFocusChanged.addListener(() => { focusGeneration++; });
chrome.tabs.onReplaced.addListener((_, old) => { if (old === lease?.tab) void clearLease(); });
chrome.tabs.onUpdated.addListener((tab, change, info) => { void documentUpdated(tab, change, info); });
if (chrome.alarms) {
  chrome.alarms.create("bridge", {periodInMinutes: 0.5});
  chrome.alarms.onAlarm.addListener(alarm => {
    if (alarm.name === "bridge" && !port && !manual && !lease) connect();
  });
}
if (chrome.runtime.onStartup) chrome.runtime.onStartup.addListener(() => { if (!manual) connect(); });
if (chrome.runtime.onInstalled) chrome.runtime.onInstalled.addListener(() => { if (!manual) connect(); });
void chrome.storage.session.get("tabLease").then(({tabLease}) => {
  if (tabLease) void resume(tabLease);
  else connect();
});