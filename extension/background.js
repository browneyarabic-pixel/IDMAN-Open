"use strict";

const HOST_NAME = "com.yassine.idman.open";
const MAX_ACTIVE = 2; // files handed to the native host at the same time
const handled = new Set();
const queue = []; // waiting download items
let active = 0;

let nativePort = null;
let nativePingTimer = null;
let nativeRetryTimer = null;

function baseName(p) {
  if (!p) return "download";
  const parts = String(p).split(/[\\/]/);
  return parts[parts.length - 1] || "download";
}

async function isEnabled() {
  const s = await chrome.storage.local.get({ enabled: true });
  return !!s.enabled;
}

async function loadHandled() {
  const s = await chrome.storage.local.get({ handledIds: [] });
  for (const id of s.handledIds || []) handled.add(id);
}

async function persistHandled() {
  const ids = [...handled].slice(-100);
  await chrome.storage.local.set({ handledIds: ids });
}

// Keep a long-lived native port open: it wakes/keeps this service worker
// alive so downloads.onCreated is actually delivered (a dormant worker
// may miss it, notably in Edge), and it doubles as a health check.
function connectKeepAlive() {
  if (nativePort) return;
  let port;
  try {
    port = chrome.runtime.connectNative(HOST_NAME);
  } catch (_) {
    scheduleRetry();
    return;
  }
  nativePort = port;
  const clearPing = () => { if (nativePingTimer) { clearInterval(nativePingTimer); nativePingTimer = null; } };
  port.onMessage.addListener(() => {});
  port.onDisconnect.addListener(() => {
    clearPing();
    if (nativePort === port) nativePort = null;
    scheduleRetry();
  });
  clearPing();
  nativePingTimer = setInterval(() => {
    try { port.postMessage({ type: "ping" }); } catch (_) {}
  }, 20000);
}
function scheduleRetry() {
  if (nativeRetryTimer) return;
  nativeRetryTimer = setTimeout(async () => {
    nativeRetryTimer = null;
    if (await isEnabled()) connectKeepAlive();
  }, 3000);
}

// One port per task. Resolves on "done"/"error"/disconnect; onAccepted fires
// as soon as the host has committed to the download (probe done, file
// created) — the caller cancels the browser copy at that point so the file
// is never downloaded twice in parallel.
async function sendToHost(payload, onAccepted) {
  return new Promise((resolve) => {
    let port;
    try {
      port = chrome.runtime.connectNative(HOST_NAME);
    } catch (e) {
      resolve({ ok: false, error: String(e) });
      return;
    }
    let settled = false;
    let accepted = false;
    const done = (v) => {
      if (settled) return;
      settled = true;
      try { port.disconnect(); } catch (_) {}
      resolve(v);
    };
    port.onMessage.addListener((msg) => {
      if (!msg) return;
      if (msg.type === "accepted") {
        if (!accepted) { accepted = true; try { onAccepted && onAccepted(); } catch (_) {} }
      } else if (msg.type === "done") {
        done({ ok: true, result: msg });
      } else if (msg.type === "error") {
        done({ ok: false, error: msg.error || "native host error" });
      }
      // "progress" messages are informational only.
    });
    port.onDisconnect.addListener(() => {
      const err = chrome.runtime.lastError;
      done({ ok: false, error: err ? err.message : "native host disconnected" });
    });
    port.postMessage(payload);
  });
}

async function cancelBrowserDownload(id) {
  try { await chrome.downloads.cancel(id); } catch (_) {}
  try { await chrome.downloads.erase({ id }); } catch (_) {}
}

async function runTask(item) {
  // The browser may have finished it while it was queued: nothing to do.
  try {
    const [cur] = await chrome.downloads.search({ id: item.id });
    if (!cur || cur.state === "complete") return;
  } catch (_) {}

  let cookie = "";
  try {
    const cookies = await chrome.cookies.getAll({ url: item.url });
    cookie = cookies.map((c) => `${c.name}=${c.value}`).join("; ");
  } catch (_) {}

  const payload = {
    type: "download",
    taskId: `dl-${item.id}-${Date.now()}`,
    url: item.url,
    filename: baseName(item.filename),
    mimeType: item.mime || "",
    userAgent: navigator.userAgent || "",
    referer: "",
    cookie
  };

  let cancelled = false;
  console.log("[IDMAN Open] sending to host:", payload.taskId);
  const res = await sendToHost(payload, () => {
    if (cancelled) return;
    cancelled = true;
    console.log("[IDMAN Open] accepted by host, cancelling browser copy");
    void cancelBrowserDownload(item.id);
  });
  if (!res.ok) {
    console.warn("[IDMAN Open] download failed:", res.error || "(see host log)");
  } else {
    console.log("[IDMAN Open] done:", res.result && res.result.path);
  }
}

function pump() {
  while (active < MAX_ACTIVE && queue.length) {
    const item = queue.shift();
    active++;
    void runTask(item)
      .catch((e) => console.warn("[IDMAN Open] task error:", e))
      .finally(() => { active--; pump(); });
  }
}

async function handleDownload(item) {
  console.log("[IDMAN Open] handleDownload", item && item.id, item && item.url);
  if (!item || handled.has(item.id)) return;
  // Claim synchronously, before any await: onCreated and the startup scan
  // can fire for the same download in the same tick.
  handled.add(item.id);
  if (!/^https?:\/\//i.test(item.url || "")) return;
  if (!(await isEnabled())) { handled.delete(item.id); return; }
  await persistHandled();
  queue.push(item);
  pump();
}

async function scanInProgress() {
  try {
    const items = await chrome.downloads.search({ state: "in_progress" });
    for (const item of items) await handleDownload(item);
  } catch (_) {}
}

async function awake() {
  await loadHandled();
  if (!(await isEnabled())) return;
  connectKeepAlive();
  await scanInProgress();
}

chrome.runtime.onStartup.addListener(() => { void awake(); });
chrome.runtime.onInstalled.addListener(() => { void awake(); });
chrome.downloads.onCreated.addListener((item) => { void handleDownload(item); });

// Every worker (re)start: catch downloads begun while we were asleep.
void awake();
