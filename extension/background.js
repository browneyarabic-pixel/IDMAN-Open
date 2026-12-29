"use strict";

const HOST_NAME = "com.yassine.idman.open";
const MAX_ACTIVE = 2; // files handed to the native host at the same time
const MAX_ATTEMPTS = 2; // max times one download (ID + startTime) is sent to the host
const handled = new Set(); // download keys (ID + startTime) already claimed
const pausedIds = new Set(); // download keys paused by us, awaiting the host's verdict
const attemptCounts = new Map(); // download key -> attempts sent to the host (persisted)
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

// Chrome can reuse a numeric download ID after history entries are removed,
// so all bookkeeping uses ID + startTime; Chrome API calls still get the ID.
function downloadKey(item) {
  return `${item.id}:${item.startTime ?? ""}`;
}

function parseDownloadKey(key) {
  if (typeof key !== "string") return null;
  const m = /^(\d+):/.exec(key);
  if (!m) return null; // legacy bare numeric ID: ignore it
  return Number(m[1]);
}

async function isEnabled() {
  const s = await chrome.storage.local.get({ enabled: true });
  return !!s.enabled;
}

async function loadHandled() {
  const s = await chrome.storage.local.get({ handledIds: [], pausedIds: [], attemptCounts: {} });
  for (const key of s.handledIds || []) {
    if (parseDownloadKey(key) !== null) handled.add(key);
  }
  for (const key of s.pausedIds || []) {
    if (parseDownloadKey(key) !== null) pausedIds.add(key);
  }
  for (const [key, count] of Object.entries(s.attemptCounts || {})) {
    const n = Number(count);
    if (parseDownloadKey(key) !== null && Number.isFinite(n) && n > 0) attemptCounts.set(key, n);
  }
}

async function persistHandled() {
  const ids = [...handled].slice(-100);
  await chrome.storage.local.set({ handledIds: ids });
}

async function persistPaused() {
  await chrome.storage.local.set({ pausedIds: [...pausedIds] });
}

function getAttempts(key) {
  return attemptCounts.get(key) || 0;
}

async function recordAttempt(key) {
  const count = getAttempts(key) + 1;
  attemptCounts.set(key, count);
  while (attemptCounts.size > 100) attemptCounts.delete(attemptCounts.keys().next().value);
  await chrome.storage.local.set({ attemptCounts: Object.fromEntries(attemptCounts) });
  return count;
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
// as soon as the host has accepted the download — the caller pauses the
// browser copy at that point (so it is not downloaded twice in parallel)
// and cancels it only on "done", resuming it on failure.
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

async function pauseBrowserDownload(id, key) {
  // Record the key first: if this worker dies before the pause lands, the
  // next awake() still knows to resume this download.
  pausedIds.add(key);
  await persistPaused();
  try {
    await chrome.downloads.pause(id);
    console.log("[IDMAN Open] paused browser download", id);
  } catch (e) {
    console.warn("[IDMAN Open] failed to pause browser download", id, e);
    pausedIds.delete(key);
    await persistPaused();
  }
}

async function resumeBrowserDownload(id, key) {
  try {
    await chrome.downloads.resume(id);
    console.log("[IDMAN Open] resumed browser download", id);
  } catch (e) {
    console.warn("[IDMAN Open] failed to resume browser download", id, e);
  }
  // Stop tracking it: the browser owns this download again now.
  if (pausedIds.delete(key)) await persistPaused();
}

async function cancelBrowserDownload(id, key) {
  try { await chrome.downloads.cancel(id); } catch (_) {}
  try { await chrome.downloads.erase({ id }); } catch (_) {}
  if (pausedIds.delete(key)) await persistPaused();
}

async function runTask(item) {
  const key = downloadKey(item);
  // The browser may have finished it while it was queued: nothing to do.
  try {
    const [cur] = await chrome.downloads.search({ id: item.id });
    if (!cur || cur.state === "complete") return;
  } catch (_) {}

  // Never send the same download more than MAX_ATTEMPTS times.
  if (getAttempts(key) >= MAX_ATTEMPTS) {
    console.warn("[IDMAN Open] max attempts reached, not sending again:", item.id);
    return;
  }
  await recordAttempt(key);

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

  let paused = false;
  let pausePromise = null;
  console.log("[IDMAN Open] sending to host:", payload.taskId);
  const res = await sendToHost(payload, () => {
    if (paused) return;
    paused = true;
    console.log("[IDMAN Open] accepted by host, pausing browser copy");
    pausePromise = pauseBrowserDownload(item.id, key);
  });
  if (pausePromise) await pausePromise;
  if (!res.ok) {
    console.warn("[IDMAN Open] download failed:", res.error || "(see host log)");
    await resumeBrowserDownload(item.id, key);
    if (getAttempts(key) < MAX_ATTEMPTS) {
      // Retryable: un-claim it so a later scan/onCreated can send it again.
      handled.delete(key);
      await persistHandled();
    } else {
      // Attempts exhausted: keep it claimed so it is never sent again,
      // and the resumed browser copy finishes the download itself.
      console.warn("[IDMAN Open] max attempts reached, browser copy resumed for good:", item.id);
    }
  } else {
    console.log("[IDMAN Open] done:", res.result && res.result.path);
    await cancelBrowserDownload(item.id, key);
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
  if (!item) return;
  const key = downloadKey(item);
  if (handled.has(key)) return;
  // Claim synchronously, before any await: onCreated and the startup scan
  // can fire for the same download in the same tick.
  handled.add(key);
  if (!/^https?:\/\//i.test(item.url || "")) return;
  if (getAttempts(key) >= MAX_ATTEMPTS) {
    console.warn("[IDMAN Open] max attempts reached, ignoring:", item.id);
    await persistHandled();
    return;
  }
  if (!(await isEnabled())) { handled.delete(key); return; }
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

// Downloads paused by a previous worker that is now gone: resume them so
// they are not stuck paused forever. If attempts remain, also un-claim
// them so scanInProgress() can hand them to the host once more; otherwise
// keep them claimed and let the browser copy finish on its own.
let resumePausedRunning = false;
async function resumePausedDownloads() {
  if (resumePausedRunning) return; // awake() can be entered twice concurrently
  resumePausedRunning = true;
  try {
    for (const key of [...pausedIds]) {
      const id = parseDownloadKey(key);
      if (id === null) continue; // legacy bare numeric ID: ignore it
      console.log("[IDMAN Open] resuming orphaned paused download", id);
      await resumeBrowserDownload(id, key);
      if (getAttempts(key) < MAX_ATTEMPTS) {
        handled.delete(key);
        await persistHandled();
      } else {
        console.warn("[IDMAN Open] max attempts reached, leaving resumed download to the browser:", id);
      }
    }
  } finally {
    resumePausedRunning = false;
  }
}

async function awake() {
  await loadHandled();
  await resumePausedDownloads();
  if (!(await isEnabled())) return;
  connectKeepAlive();
  await scanInProgress();
}

chrome.runtime.onStartup.addListener(() => { void awake(); });
chrome.runtime.onInstalled.addListener(() => { void awake(); });
chrome.downloads.onCreated.addListener((item) => { void handleDownload(item); });

// Every worker (re)start: catch downloads begun while we were asleep.
void awake();
