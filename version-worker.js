// Web Worker that polls version.json every 10s (default) without throttling like main-thread timers.
let pollTimer = null;
let versionUrl = "";
let currentVersion = "";
let currentHashes = null;
let intervalMs = 10000;
let isChecking = false;

function hasValidHashes(h) {
  return Boolean(h && typeof h === "object" && h.html && h.css && h.js);
}

function diffAssets(prevHashes, nextHashes) {
  if (!hasValidHashes(prevHashes) || !hasValidHashes(nextHashes)) {
    return {
      changed: { html: true, css: true, js: true },
      cssOnly: false
    };
  }
  const changed = {
    html: prevHashes.html !== nextHashes.html,
    css: prevHashes.css !== nextHashes.css,
    js: prevHashes.js !== nextHashes.js
  };
  return {
    changed,
    cssOnly: changed.css && !changed.html && !changed.js
  };
}

async function checkVersion() {
  if (!versionUrl || isChecking) return;
  isChecking = true;
  try {
    const sep = versionUrl.includes("?") ? "&" : "?";
    const url = `${versionUrl}${sep}t=${Date.now()}`;
    const res = await fetch(url, {
      cache: "no-store",
      headers: {
        "Cache-Control": "no-cache, no-store, must-revalidate",
        "Pragma": "no-cache"
      }
    });
    if (!res.ok) {
      self.postMessage({ type: "error", message: `HTTP ${res.status}` });
      return;
    }
    const data = await res.json();
    const serverVersion = data && data.version ? String(data.version).trim() : "";
    if (!serverVersion) return;

    if (currentVersion && serverVersion !== currentVersion) {
      const { changed, cssOnly } = diffAssets(currentHashes, data.files);
      self.postMessage({
        type: "update-available",
        currentVersion,
        nextVersion: serverVersion,
        cssOnly,
        changed,
        serverData: data
      });
    } else {
      if (!currentVersion) currentVersion = serverVersion;
      if (!hasValidHashes(currentHashes) && hasValidHashes(data.files)) {
        currentHashes = { ...data.files };
      }
      self.postMessage({ type: "checked", version: serverVersion, ok: true });
    }
  } catch (err) {
    self.postMessage({ type: "error", message: err && err.message ? err.message : String(err) });
  } finally {
    isChecking = false;
  }
}

function startPolling() {
  if (pollTimer) clearInterval(pollTimer);
  checkVersion();
  pollTimer = setInterval(checkVersion, intervalMs);
}

self.addEventListener("message", (event) => {
  const msg = event.data || {};
  if (msg.type === "init") {
    versionUrl = msg.versionUrl || new URL("./version.json", self.location.href).toString();
    currentVersion = msg.currentVersion ? String(msg.currentVersion).trim() : "";
    currentHashes = hasValidHashes(msg.currentHashes) ? { ...msg.currentHashes } : null;
    intervalMs = Number(msg.intervalMs) >= 1000 ? Number(msg.intervalMs) : 10000;
    startPolling();
  } else if (msg.type === "update-baseline") {
    if (msg.version) currentVersion = String(msg.version).trim();
    if (hasValidHashes(msg.hashes)) currentHashes = { ...msg.hashes };
  } else if (msg.type === "check-now") {
    checkVersion();
  } else if (msg.type === "stop") {
    if (pollTimer) {
      clearInterval(pollTimer);
      pollTimer = null;
    }
  }
});
