const DEFAULT_PRODUCTS = [];

const LS_KEYS = {
  products: "pos_negocio_products_v3",
  sales: "pos_negocio_sales_v3",
  cfg: "pos_negocio_gs_cfg_v3",
  auth: "pos_negocio_gs_auth_v1",
  llm: "pos_negocio_llm_cfg_v1"
};

const SHEETS_SCOPE = "https://www.googleapis.com/auth/spreadsheets";
const TOKEN_EXPIRY_BUFFER_MS = 60 * 1000;

let products = JSON.parse(localStorage.getItem(LS_KEYS.products) || "null") || DEFAULT_PRODUCTS;
let sales = JSON.parse(localStorage.getItem(LS_KEYS.sales) || "[]");
let gsConfig = JSON.parse(localStorage.getItem(LS_KEYS.cfg) || "null") || {
  clientId: "",
  sheetId: "",
  invTab: "Inventario y Buscador",
  salesTab: "Registro de Ventas"
};
let llmConfig = JSON.parse(localStorage.getItem(LS_KEYS.llm) || "null") || {
  provider: "gemini",
  apiKey: ""
};

let cart = [];
let uploadedTickets = [];
let pendingImportRows = [];
let accessToken = null;
let accessTokenExpiresAt = 0;
let tokenExpiryTimer = null;
let tokenClient = null;

function fmtARS(n) {
  if (n === null || n === undefined || n === "" || isNaN(n)) return "—";
  return "$ " + Number(n).toLocaleString("es-AR", { minimumFractionDigits: 0, maximumFractionDigits: 2 });
}

function fmtQty(n) {
  const num = Number(n) || 0;
  return Number(num.toFixed(3)).toString();
}

function extractSheetId(val) {
  if (!val) return "";
  const m = val.match(/\/spreadsheets\/d\/([a-zA-Z0-9-_]+)/);
  return m ? m[1] : val.trim();
}

// Extract numeric ID from codes like "P-001", "P-12", "45"
function parseCodeNum(code) {
  if (!code) return 0;
  const m = String(code).match(/(\d+)$/);
  return m ? parseInt(m[1], 10) : 0;
}

function formatCode(num) {
  return `P-${String(num).padStart(3, "0")}`;
}

// ALWAYS returns max existing numeric ID + 1 (n+1)
function getNextProductCode(list = products) {
  let maxNum = 0;
  for (const p of list) {
    const n = parseCodeNum(p.code);
    if (n > maxNum) maxNum = n;
  }
  return formatCode(maxNum + 1);
}

// Detects and repairs duplicate IDs keeping the FIRST occurrence and moving LATER ones to n+1
function repairDuplicateIds(list) {
  const seen = new Set();
  let maxNum = 0;
  for (const p of list) {
    const n = parseCodeNum(p.code);
    if (n > maxNum) maxNum = n;
  }

  const changes = [];
  for (let i = 0; i < list.length; i++) {
    const p = list[i];
    const rawCode = (p.code || "").trim();
    const key = rawCode.toUpperCase();
    if (!rawCode || seen.has(key)) {
      maxNum += 1;
      const newCode = formatCode(maxNum);
      changes.push({ name: p.name, oldCode: rawCode || "(vacío)", newCode, row: p.row || (i + 5) });
      p.code = newCode;
    }
    seen.add(p.code.toUpperCase());
  }
  return changes;
}

function persist() {
  localStorage.setItem(LS_KEYS.products, JSON.stringify(products));
  localStorage.setItem(LS_KEYS.sales, JSON.stringify(sales));
  localStorage.setItem(LS_KEYS.cfg, JSON.stringify(gsConfig));
}

function switchTab(tab) {
  const view = document.getElementById("view-" + tab);
  const btn = document.querySelector(`nav button[data-tab="${tab}"]`);
  if (!view || !btn) return;
  document.querySelectorAll(".view").forEach(v => v.classList.remove("active"));
  document.querySelectorAll("nav button").forEach(b => b.classList.remove("active"));
  view.classList.add("active");
  btn.classList.add("active");
  try { sessionStorage.setItem("pos_active_tab_v1", tab); } catch (_) {}
}

function getSoldCount(name) {
  return sales
    .filter(s => s.product === name && s.status === "Vendido")
    .reduce((sum, s) => sum + (Number(s.qty) || 0), 0);
}

function populateCategories() {
  const sel = document.getElementById("posCat");
  const cur = sel.value;
  const cats = [...new Set(products.map(p => p.category))].sort();
  sel.innerHTML = '<option value="">Todas las categorías</option>' +
    cats.map(c => `<option value="${c}">${c}</option>`).join("");
  sel.value = cur;
}

function renderPosGrid() {
  const q = document.getElementById("posSearch").value.trim().toLowerCase();
  const cat = document.getElementById("posCat").value;
  const filtered = products.filter(p => {
    const matchQ = !q || p.name.toLowerCase().includes(q) || p.code.toLowerCase().includes(q) || p.category.toLowerCase().includes(q);
    const matchC = !cat || p.category === cat;
    return matchQ && matchC;
  });
  const grid = document.getElementById("posGrid");
  if (!filtered.length) {
    grid.innerHTML = '<p style="color:var(--muted); font-size:13px;">No se encontraron productos.</p>';
    return;
  }
  grid.innerHTML = filtered.map(p => {
    const stock = (Number(p.stockInit) || 0) - getSoldCount(p.name);
    const unit = p.unit || "u";
    const pillCls = stock <= 0 ? "pill-out" : stock <= 3 ? "pill-low" : "pill-ok";
    const pillTxt = stock <= 0 ? "Sin stock" : `Stock: ${fmtQty(stock)} ${unit !== "u" ? unit : ""}`;
    return `
      <div class="prod-item" onclick="addToCart('${p.code}')">
        <div>
          <div class="prod-name">${p.name}</div>
          <div class="prod-meta">${p.code} · ${p.category}${unit !== "u" ? " · por " + unit : ""}</div>
        </div>
        <div style="display:flex; justify-content:space-between; align-items:center;">
          <span class="prod-price">${p.price !== null ? fmtARS(p.price) : "Sin precio"}${unit !== "u" ? "/" + unit : ""}</span>
          <span class="pill ${pillCls}">${pillTxt}</span>
        </div>
      </div>`;
  }).join("");
}

function addToCart(code) {
  const prod = products.find(p => p.code === code);
  if (!prod) return;
  const unit = prod.unit || "u";
  const step = (unit === "kg" || unit === "L" || unit === "g") ? 0.5 : 1;
  const existing = cart.find(i => i.code === code);
  if (existing) {
    existing.qty = Number((existing.qty + step).toFixed(3));
  } else {
    cart.push({ code: prod.code, name: prod.name, price: Number(prod.price) || 0, qty: 1, unit });
  }
  renderCart();
}

function changeQty(code, delta) {
  const item = cart.find(i => i.code === code);
  if (!item) return;
  item.qty = Number((item.qty + delta).toFixed(3));
  if (item.qty <= 0) cart = cart.filter(i => i.code !== code);
  renderCart();
}

function setQtyDirect(code, rawVal) {
  const item = cart.find(i => i.code === code);
  if (!item) return;
  const val = parseFloat(String(rawVal).replace(",", "."));
  if (isNaN(val) || val <= 0) {
    cart = cart.filter(i => i.code !== code);
  } else {
    item.qty = Number(val.toFixed(3));
  }
  renderCart();
}

function clearCart() {
  cart = [];
  renderCart();
}

function renderCart() {
  const el = document.getElementById("cartItems");
  if (!cart.length) {
    el.innerHTML = '<p style="color:var(--muted); font-size:13px;">Tocá un producto para agregarlo.</p>';
    document.getElementById("cartTotal").textContent = "$ 0";
    return;
  }
  let total = 0;
  el.innerHTML = cart.map(item => {
    const sub = item.price * item.qty;
    total += sub;
    const unit = item.unit || "u";
    const isFrac = (unit === "kg" || unit === "L" || unit === "g");
    const step = isFrac ? 0.25 : 1;
    return `
      <div class="cart-row">
        <div class="cart-row-top">
          <div style="flex:1;">
            <div style="font-weight:600; font-size:13px;">${item.name}</div>
            <div style="font-size:11px; color:var(--muted);">${fmtARS(item.price)} / ${unit}</div>
          </div>
          <div class="qty-ctrl">
            <button onclick="changeQty('${item.code}', -${step})">−</button>
            <input class="qty-input" type="number" step="any" min="0.001" value="${fmtQty(item.qty)}"
                   onchange="setQtyDirect('${item.code}', this.value)" title="Cantidad (admite decimales ej: 0.5)" />
            <button onclick="changeQty('${item.code}', ${step})">+</button>
          </div>
          <div style="min-width:74px; text-align:right; font-weight:700; font-size:13px;">${fmtARS(sub)}</div>
        </div>
        ${isFrac ? `
        <div style="display:flex; gap:4px; flex-wrap:wrap;">
          <button class="btn btn-ghost btn-sm" onclick="setQtyDirect('${item.code}', 0.25)">0.25 ${unit}</button>
          <button class="btn btn-ghost btn-sm" onclick="setQtyDirect('${item.code}', 0.5)">0.5 ${unit}</button>
          <button class="btn btn-ghost btn-sm" onclick="setQtyDirect('${item.code}', 0.75)">0.75 ${unit}</button>
          <button class="btn btn-ghost btn-sm" onclick="setQtyDirect('${item.code}', 1)">1 ${unit}</button>
        </div>` : ""}
      </div>`;
  }).join("");
  document.getElementById("cartTotal").textContent = fmtARS(total);
}

async function confirmSale() {
  if (!cart.length) return showMsg("posMsg", "Agregá al menos un producto.", "err");
  const today = new Date().toLocaleDateString("es-AR");
  const pay = document.getElementById("payMethod").value;
  const note = document.getElementById("saleNote").value.trim();

  const newEntries = cart.map(item => ({
    id: Date.now() + "-" + Math.random().toString(36).slice(2, 7),
    date: today,
    code: item.code,
    product: item.name,
    price: item.price,
    qty: Number(item.qty.toFixed(3)),
    total: Number((item.price * item.qty).toFixed(2)),
    pay,
    status: "Vendido",
    note,
    synced: false
  }));

  sales.unshift(...newEntries);
  cart = [];
  document.getElementById("saleNote").value = "";
  persist();
  renderAll();

  if (accessToken && gsConfig.sheetId) {
    beginBusy();
    try {
      await pushSalesToSheet(newEntries);
      newEntries.forEach(e => e.synced = true);
      persist();
      renderSalesTable();
      showMsg("posMsg", "Venta registrada y sincronizada con Google Sheets.", "ok");
    } catch (err) {
      showMsg("posMsg", "Venta guardada localmente. Error al subir a Sheets: " + err.message, "err");
    } finally {
      endBusy();
    }
  } else {
    showMsg("posMsg", "Venta guardada en localStorage (conectá Google Sheets para sincronizar).", "info");
  }
}

function undoSale(id) {
  sales = sales.filter(s => s.id !== id);
  persist();
  renderAll();
}

function renderSalesTable() {
  document.getElementById("salesCount").textContent = sales.length;
  const body = document.getElementById("salesBody");
  if (!sales.length) {
    body.innerHTML = '<tr><td colspan="10" style="text-align:center; color:var(--muted);">No hay ventas registradas todavía.</td></tr>';
    return;
  }
  body.innerHTML = sales.map(s => `
    <tr>
      <td>${s.date}</td>
      <td>${s.code}</td>
      <td>${s.product}</td>
      <td>${fmtARS(s.price)}</td>
      <td>${fmtQty(s.qty)}</td>
      <td><strong>${fmtARS(s.total)}</strong></td>
      <td>${s.pay}</td>
      <td><span class="pill pill-ok">${s.status}</span></td>
      <td>${s.synced ? "Sí" : "Local"}</td>
      <td><button class="btn btn-danger btn-sm" onclick="undoSale('${s.id}')">Anular</button></td>
    </tr>`).join("");
}

function renderInvTable() {
  document.getElementById("invCount").textContent = products.length;
  const q = (document.getElementById("invSearch").value || "").trim().toLowerCase();
  const rows = products.filter(p => !q || p.name.toLowerCase().includes(q) || p.code.toLowerCase().includes(q) || p.category.toLowerCase().includes(q));
  if (!rows.length) {
    document.getElementById("invBody").innerHTML = '<tr><td colspan="10" style="text-align:center; color:var(--muted);">No hay productos. Usá <strong>+ Agregar Producto</strong> o sincronizá desde Google Sheets.</td></tr>';
    return;
  }
  document.getElementById("invBody").innerHTML = rows.map(p => {
    const sold = getSoldCount(p.name);
    const curr = Number(((Number(p.stockInit) || 0) - sold).toFixed(3));
    const unit = p.unit || "u";
    const pillCls = curr <= 0 ? "pill-out" : curr <= 3 ? "pill-low" : "pill-ok";
    const statTxt = curr <= 0 ? "Sin Stock" : curr <= 3 ? "Bajo Stock" : "OK";
    const step = (unit === "kg" || unit === "L" || unit === "g") ? 0.5 : 1;
    return `
      <tr>
        <td class="mono">${p.code}</td>
        <td><strong>${p.name}</strong> ${unit !== "u" ? `<span class="pill pill-info">${unit}</span>` : ""}</td>
        <td>${p.category}</td>
        <td>${fmtARS(p.price)}</td>
        <td>${fmtARS(p.cost)}</td>
        <td>${fmtQty(p.stockInit)}</td>
        <td>${fmtQty(sold)}</td>
        <td><strong>${fmtQty(curr)}</strong></td>
        <td style="white-space:nowrap;">
          <button class="btn btn-ghost btn-sm" onclick="adjustStock('${p.code}', -${step})">−</button>
          <button class="btn btn-ghost btn-sm" onclick="adjustStock('${p.code}', ${step})">+</button>
        </td>
        <td><span class="pill ${pillCls}">${statTxt}</span></td>
      </tr>`;
  }).join("");
}

function renderAll() {
  populateCategories();
  renderPosGrid();
  renderCart();
  renderSalesTable();
  renderInvTable();
  updateConnBadge();
}

function showMsg(elId, text, type) {
  const el = document.getElementById(elId);
  if (el) el.innerHTML = `<div class="status-msg msg-${type}">${text}</div>`;
}

function updateConnBadge() {
  const badge = document.getElementById("connBadge");
  const txt = document.getElementById("connText");
  if (accessToken && gsConfig.sheetId) {
    badge.className = "conn-badge conn-on";
    txt.textContent = "Conectado a Google Sheets";
    const minsLeft = accessTokenExpiresAt > 0
      ? Math.max(1, Math.round((accessTokenExpiresAt - Date.now()) / 60000))
      : 0;
    badge.title = minsLeft > 0
      ? `Sesión guardada en localStorage (expira aprox. en ${minsLeft} min)`
      : "Conectado a Google Sheets";
  } else if (gsConfig.sheetId && gsConfig.clientId) {
    badge.className = "conn-badge conn-off";
    txt.textContent = "Configurado (clic para autorizar)";
    badge.title = hasStoredAuthForClient(gsConfig.clientId)
      ? "Sesión vencida: un clic en Autorizar con Google la renueva"
      : "Hacé clic para conectar con Google Sheets";
  } else {
    badge.className = "conn-badge conn-off";
    txt.textContent = "Sin conectar a Google Sheets";
    badge.title = "Configurá Google Sheets para sincronizar";
  }
}

function readStoredAuth() {
  try {
    const raw = localStorage.getItem(LS_KEYS.auth);
    if (!raw) return null;
    const parsed = JSON.parse(raw);
    return (parsed && typeof parsed === "object") ? parsed : null;
  } catch (_) {
    return null;
  }
}

function isStoredTokenValid(auth) {
  return Boolean(
    auth &&
    typeof auth.accessToken === "string" &&
    auth.accessToken.length > 0 &&
    auth.clientId &&
    gsConfig.clientId &&
    auth.clientId === gsConfig.clientId &&
    typeof auth.expiresAt === "number" &&
    Date.now() < (auth.expiresAt - TOKEN_EXPIRY_BUFFER_MS)
  );
}

function hasStoredAuthForClient(clientId) {
  if (!clientId) return false;
  const auth = readStoredAuth();
  return Boolean(auth && auth.authorized === true && auth.clientId === clientId);
}

function scheduleTokenExpiryCheck() {
  if (tokenExpiryTimer) {
    clearTimeout(tokenExpiryTimer);
    tokenExpiryTimer = null;
  }
  if (!accessToken || !accessTokenExpiresAt) return;
  const msLeft = accessTokenExpiresAt - TOKEN_EXPIRY_BUFFER_MS - Date.now();
  if (msLeft <= 0) {
    clearAuthSession(true);
    updateConnBadge();
    showMsg("sheetsMsg", "La sesión anterior venció. Hacé clic en 'Autorizar con Google' para renovarla.", "warn");
    return;
  }
  const delay = Math.min(msLeft, 2147483647);
  tokenExpiryTimer = setTimeout(() => {
    tokenExpiryTimer = null;
    clearAuthSession(true);
    updateConnBadge();
    showMsg("sheetsMsg", "Tu sesión de Google venció. Hacé clic en 'Autorizar con Google' para renovarla.", "warn");
  }, delay);
}

function saveAuthSession(resp, clientId) {
  const prev = readStoredAuth();
  const expiresInSec = Number(resp.expires_in) > 0 ? Number(resp.expires_in) : 3600;
  const authData = {
    accessToken: resp.access_token,
    expiresAt: Date.now() + expiresInSec * 1000,
    tokenType: resp.token_type || "Bearer",
    scope: resp.scope || SHEETS_SCOPE,
    clientId: clientId || gsConfig.clientId,
    authorized: true,
    authorizedAt: Date.now(),
    lastSyncAt: (prev && prev.clientId === (clientId || gsConfig.clientId)) ? (prev.lastSyncAt || 0) : 0
  };
  accessToken = authData.accessToken;
  accessTokenExpiresAt = authData.expiresAt;
  try {
    localStorage.setItem(LS_KEYS.auth, JSON.stringify(authData));
  } catch (_) {}
  scheduleTokenExpiryCheck();
}

function markAuthLastSync() {
  const auth = readStoredAuth();
  if (!auth) return;
  auth.lastSyncAt = Date.now();
  try {
    localStorage.setItem(LS_KEYS.auth, JSON.stringify(auth));
  } catch (_) {}
}

function clearAuthSession(keepAuthorizedFlag = false) {
  if (tokenExpiryTimer) {
    clearTimeout(tokenExpiryTimer);
    tokenExpiryTimer = null;
  }
  accessToken = null;
  accessTokenExpiresAt = 0;
  if (keepAuthorizedFlag) {
    const prev = readStoredAuth();
    if (prev && prev.authorized) {
      try {
        localStorage.setItem(LS_KEYS.auth, JSON.stringify({
          accessToken: "",
          expiresAt: 0,
          tokenType: prev.tokenType || "Bearer",
          scope: prev.scope || SHEETS_SCOPE,
          clientId: prev.clientId || gsConfig.clientId,
          authorized: true,
          authorizedAt: prev.authorizedAt || Date.now(),
          lastSyncAt: prev.lastSyncAt || 0
        }));
      } catch (_) {}
      return;
    }
  }
  try {
    localStorage.removeItem(LS_KEYS.auth);
  } catch (_) {}
}

function restoreAuthSession() {
  if (!gsConfig.clientId || !gsConfig.sheetId) return;
  const savedAuth = readStoredAuth();
  if (isStoredTokenValid(savedAuth)) {
    accessToken = savedAuth.accessToken;
    accessTokenExpiresAt = savedAuth.expiresAt;
    scheduleTokenExpiryCheck();
    const minsLeft = Math.max(1, Math.round((savedAuth.expiresAt - Date.now()) / 60000));
    showMsg("sheetsMsg", `Sesión restaurada automáticamente desde localStorage (expira aprox. en ${minsLeft} min).`, "ok");
  } else if (hasStoredAuthForClient(gsConfig.clientId)) {
    clearAuthSession(true);
    showMsg("sheetsMsg", "La sesión anterior venció. Hacé clic en 'Autorizar con Google' para renovarla.", "warn");
  }
}

function bindAuthStorageSync() {
  window.addEventListener("storage", (ev) => {
    if (ev.key === LS_KEYS.auth) {
      const savedAuth = readStoredAuth();
      if (isStoredTokenValid(savedAuth)) {
        accessToken = savedAuth.accessToken;
        accessTokenExpiresAt = savedAuth.expiresAt;
        scheduleTokenExpiryCheck();
      } else {
        if (tokenExpiryTimer) {
          clearTimeout(tokenExpiryTimer);
          tokenExpiryTimer = null;
        }
        accessToken = null;
        accessTokenExpiresAt = 0;
      }
      updateConnBadge();
    } else if (ev.key === LS_KEYS.cfg && ev.newValue) {
      try {
        gsConfig = JSON.parse(ev.newValue);
        loadConfigForm();
        updateConnBadge();
      } catch (_) {}
    }
  });
}

function loadConfigForm() {
  document.getElementById("gsClientId").value = gsConfig.clientId || "";
  document.getElementById("gsSheetUrl").value = gsConfig.sheetId || "";
  document.getElementById("gsInvTab").value = gsConfig.invTab || "Inventario y Buscador";
  document.getElementById("gsSalesTab").value = gsConfig.salesTab || "Registro de Ventas";
  document.getElementById("llmProvider").value = llmConfig.provider || "gemini";
  document.getElementById("llmApiKey").value = llmConfig.apiKey || "";
}

function saveLlmSettings() {
  llmConfig.provider = document.getElementById("llmProvider").value;
  llmConfig.apiKey = document.getElementById("llmApiKey").value.trim();
  localStorage.setItem(LS_KEYS.llm, JSON.stringify(llmConfig));
}

function saveSheetsConfig() {
  const prevClientId = gsConfig.clientId;
  gsConfig.clientId = document.getElementById("gsClientId").value.trim();
  gsConfig.sheetId = extractSheetId(document.getElementById("gsSheetUrl").value);
  gsConfig.invTab = document.getElementById("gsInvTab").value.trim() || "Inventario y Buscador";
  gsConfig.salesTab = document.getElementById("gsSalesTab").value.trim() || "Registro de Ventas";
  if (prevClientId && prevClientId !== gsConfig.clientId) {
    clearAuthSession(false);
  }
  persist();
  updateConnBadge();
  showMsg("sheetsMsg", "Configuración guardada en localStorage.", "ok");
}

function authorizeGoogle(opts = {}) {
  saveSheetsConfig();
  if (!gsConfig.clientId || !gsConfig.sheetId) {
    return showMsg("sheetsMsg", "Completá el Client ID y la URL/ID de tu Google Sheet.", "err");
  }
  if (!window.google || !google.accounts || !google.accounts.oauth2) {
    return showMsg("sheetsMsg", "No se pudo cargar Google Identity Services. Verificá tu conexión a internet.", "err");
  }
  const forceConsent = Boolean(opts.forceConsent);
  const promptMode = (forceConsent || !hasStoredAuthForClient(gsConfig.clientId)) ? "consent" : "";

  tokenClient = google.accounts.oauth2.initTokenClient({
    client_id: gsConfig.clientId,
    scope: SHEETS_SCOPE,
    callback: async (resp) => {
      setOAuthInProgress(false);
      if (resp.error) {
        if (!forceConsent && (resp.error === "consent_required" || resp.error === "interaction_required")) {
          clearAuthSession(false);
          updateConnBadge();
          return showMsg("sheetsMsg", "Google requiere confirmar permisos nuevamente. Hacé clic en 'Autorizar con Google' otra vez.", "warn");
        }
        return showMsg("sheetsMsg", "Error de autorización: " + resp.error, "err");
      }
      saveAuthSession(resp, gsConfig.clientId);
      updateConnBadge();
      showMsg("sheetsMsg", "Autorización exitosa. Sesión guardada en localStorage. Sincronizando datos...", "ok");
      await syncFromSheets();
    },
    error_callback: (err) => {
      setOAuthInProgress(false);
      if (err && err.type === "popup_closed") {
        showMsg("sheetsMsg", "Autorización cancelada (ventana cerrada).", "info");
      } else {
        showMsg("sheetsMsg", "Error de autorización con Google.", "err");
      }
    }
  });
  setOAuthInProgress(true);
  tokenClient.requestAccessToken({ prompt: promptMode });
}

function disconnectGoogle() {
  clearAuthSession(false);
  updateConnBadge();
  showMsg("sheetsMsg", "Sesión desconectada. Tus datos siguen guardados en localStorage.", "info");
}

async function sheetsFetch(url, opts = {}) {
  if (!accessToken) throw new Error("Primero autorizá con Google.");
  const res = await fetch(url, {
    ...opts,
    headers: {
      "Authorization": "Bearer " + accessToken,
      "Content-Type": "application/json",
      ...(opts.headers || {})
    }
  });
  if (!res.ok) {
    if (res.status === 401) {
      clearAuthSession(true);
      updateConnBadge();
      showMsg("sheetsMsg", "Tu sesión de Google venció. Hacé clic en 'Autorizar con Google' para renovarla.", "warn");
      throw new Error("Sesión vencida (HTTP 401). Volvé a autorizar con Google.");
    }
    const txt = await res.text();
    throw new Error(`HTTP ${res.status}: ${txt.slice(0, 180)}`);
  }
  return res.json();
}

function toggleAddProdForm() {
  const el = document.getElementById("addProdForm");
  el.style.display = el.style.display === "none" ? "block" : "none";
  if (el.style.display === "block") {
    // Pre-fill default ID as n+1 (max existing numeric ID + 1)
    document.getElementById("npCode").value = getNextProductCode();
    document.getElementById("npName").focus();
  }
}

async function addProduct() {
  const name = document.getElementById("npName").value.trim();
  const price = parseNum(document.getElementById("npPrice").value);
  if (!name || price === null) {
    return showMsg("npMsg", "Completá al menos el Nombre y el Precio de Venta.", "err");
  }
  let code = document.getElementById("npCode").value.trim();
  if (!code || products.some(p => p.code.toUpperCase() === code.toUpperCase())) {
    code = getNextProductCode();
  }
  const category = document.getElementById("npCat").value.trim() || "General";
  const cost = parseNum(document.getElementById("npCost").value);
  const stockInit = parseFloat(String(document.getElementById("npStock").value).replace(",", ".")) || 0;
  const unit = document.getElementById("npUnit").value || "u";

  const prod = { code, name, category, price, stockInit, cost, unit, notes: "", row: products.length + 5 };
  products.push(prod);
  persist();
  renderAll();

  document.getElementById("npCode").value = getNextProductCode();
  document.getElementById("npName").value = "";
  document.getElementById("npCat").value = "";
  document.getElementById("npPrice").value = "";
  document.getElementById("npCost").value = "";
  document.getElementById("npStock").value = "0";
  document.getElementById("npUnit").value = "u";

  if (accessToken && gsConfig.sheetId) {
    beginBusy();
    try {
      const range = encodeURIComponent(`'${gsConfig.invTab}'!A5:K5`);
      const values = [[prod.code, prod.name, prod.category, prod.price, prod.stockInit, 0, prod.stockInit, prod.stockInit <= 0 ? "Sin Stock" : prod.stockInit <= 3 ? "Bajo Stock" : "OK", "", prod.cost ?? "", prod.unit]];
      await sheetsFetch(`https://sheets.googleapis.com/v4/spreadsheets/${gsConfig.sheetId}/values/${range}:append?valueInputOption=USER_ENTERED`, {
        method: "POST",
        body: JSON.stringify({ values })
      });
      showMsg("npMsg", `Producto "${prod.name}" (${prod.code}) agregado y guardado en Google Sheets.`, "ok");
    } catch (err) {
      showMsg("npMsg", `Guardado localmente. Error al subir a Sheets: ${err.message}`, "err");
    } finally {
      endBusy();
    }
  } else {
    showMsg("npMsg", `Producto "${prod.name}" (${prod.code}) agregado localmente.`, "ok");
  }
}

async function adjustStock(code, delta) {
  const prod = products.find(p => p.code === code);
  if (!prod) return;
  prod.stockInit = Math.max(0, Number(((Number(prod.stockInit) || 0) + delta).toFixed(3)));
  persist();
  renderAll();
  if (accessToken && gsConfig.sheetId && prod.row) {
    beginBusy();
    try {
      const range = encodeURIComponent(`'${gsConfig.invTab}'!E${prod.row}`);
      await sheetsFetch(`https://sheets.googleapis.com/v4/spreadsheets/${gsConfig.sheetId}/values/${range}?valueInputOption=USER_ENTERED`, {
        method: "PUT",
        body: JSON.stringify({ values: [[prod.stockInit]] })
      });
    } catch (err) {
      console.warn("No se pudo actualizar stock en Sheets:", err);
    } finally {
      endBusy();
    }
  }
}

async function syncFromSheets() {
  if (!accessToken) return showMsg("sheetsMsg", "Hacé clic en 'Autorizar con Google' primero.", "err");
  beginBusy();
  try {

    // 1. Read Inventory tab (A..K, where K is optional unit)
    const invRange = encodeURIComponent(`'${gsConfig.invTab}'!A5:K500`);
    const invData = await sheetsFetch(`https://sheets.googleapis.com/v4/spreadsheets/${gsConfig.sheetId}/values/${invRange}`);
    const invRows = invData.values || [];
    products = invRows.filter(r => r[1]).map((r, idx) => ({
      code: (r[0] || "").trim(),
      name: r[1],
      category: r[2] || "General",
      price: parseNum(r[3]),
      stockInit: parseNum(r[4]) || 0,
      notes: r[8] || "",
      cost: parseNum(r[9]),
      unit: (r[10] || (String(r[1]).toLowerCase().includes("pan") ? "kg" : "u")).trim(),
      row: idx + 5
    }));

    // Repair duplicate IDs (move the ones that come later in the Excel/Sheet to n+1)
    const dupChanges = repairDuplicateIds(products);
    if (dupChanges.length > 0) {
      for (const ch of dupChanges) {
        try {
          const r = encodeURIComponent(`'${gsConfig.invTab}'!A${ch.row}`);
          await sheetsFetch(`https://sheets.googleapis.com/v4/spreadsheets/${gsConfig.sheetId}/values/${r}?valueInputOption=USER_ENTERED`, {
            method: "PUT",
            body: JSON.stringify({ values: [[ch.newCode]] })
          });
        } catch (e) {
          console.warn("Error actualizando ID duplicado en Sheets:", e);
        }
      }
      showMsg("invNotice", `Se repararon ${dupChanges.length} ID(s) duplicado(s) moviendo los últimos: ${dupChanges.map(c => `${c.name} (${c.oldCode}→${c.newCode})`).join(", ")}`, "warn");
    } else {
      document.getElementById("invNotice").innerHTML = "";
    }

    // 2. Read Sales Log tab
    const salesRange = encodeURIComponent(`'${gsConfig.salesTab}'!A5:I500`);
    const salesData = await sheetsFetch(`https://sheets.googleapis.com/v4/spreadsheets/${gsConfig.sheetId}/values/${salesRange}`);
    const salesRows = salesData.values || [];
    sales = salesRows.filter(r => r[2]).map((r, idx) => ({
      id: "sheet-" + (idx + 5),
      date: r[0] || "",
      code: r[1] || "",
      product: r[2] || "",
      price: parseNum(r[3]) || 0,
      qty: parseNum(r[4]) || 0,
      total: parseNum(r[5]) || 0,
      pay: r[6] || "",
      status: r[7] || "Vendido",
      note: r[8] || "",
      synced: true
    })).reverse();

    persist();
    markAuthLastSync();
    renderAll();
    showMsg("sheetsMsg", `Sincronizado: ${products.length} productos (${dupChanges.length} IDs reparados) y ${sales.length} ventas desde Google Sheets.`, "ok");
  } catch (err) {
    showMsg("sheetsMsg", "Error al sincronizar: " + err.message, "err");
  } finally {
    endBusy();
  }
}

function parseNum(v) {
  if (v === undefined || v === null || v === "") return null;
  if (typeof v === "number") return isNaN(v) ? null : v;
  const s = String(v).trim();
  if (!s) return null;
  if (/^-?[1-9]\d{0,2}(\.\d{3})+$/.test(s)) {
    const n = Number(s.replace(/\./g, ""));
    return isNaN(n) ? null : n;
  }
  if (/^-?\d+\.\d+$/.test(s) && !s.includes(",")) {
    const n = Number(s);
    return isNaN(n) ? null : n;
  }
  const n = Number(s.replace(/[^0-9.,-]/g, "").replace(/\./g, "").replace(",", "."));
  return isNaN(n) ? null : n;
}

async function pushSalesToSheet(entries) {
  const range = encodeURIComponent(`'${gsConfig.salesTab}'!A5:I5`);
  const values = entries.map(e => [e.date, e.code, e.product, e.price, e.qty, e.total, e.pay, e.status, e.note]);
  await sheetsFetch(`https://sheets.googleapis.com/v4/spreadsheets/${gsConfig.sheetId}/values/${range}:append?valueInputOption=USER_ENTERED`, {
    method: "POST",
    body: JSON.stringify({ values })
  });
}

// ---------- LLM TICKET PROCESSING & XLS IMPORT/EXPORT ----------
function handleTicketFiles(ev) {
  const files = Array.from(ev.target.files || []);
  for (const file of files) {
    const reader = new FileReader();
    reader.onload = (e) => {
      const dataUrl = e.target.result;
      const base64 = dataUrl.split(",")[1];
      uploadedTickets.push({
        name: file.name,
        mimeType: file.type || "image/jpeg",
        dataUrl,
        base64
      });
      renderTicketThumbs();
    };
    reader.readAsDataURL(file);
  }
  ev.target.value = "";
}

function removeTicket(idx) {
  uploadedTickets.splice(idx, 1);
  renderTicketThumbs();
}

function renderTicketThumbs() {
  const el = document.getElementById("ticketThumbs");
  if (!uploadedTickets.length) {
    el.innerHTML = "";
    return;
  }
  el.innerHTML = uploadedTickets.map((t, i) => `
    <div class="thumb">
      ${t.mimeType.startsWith("image/") ? `<img src="${t.dataUrl}" alt="${t.name}" />` : `<span>📄</span>`}
      <span>${t.name}</span>
      <button class="btn btn-danger btn-sm" onclick="removeTicket(${i})">×</button>
    </div>`).join("");
}

function buildStandardPrompt() {
  const extra = document.getElementById("llmExtraPrompt").value.trim();
  return `Actuá como un asistente de carga de stock. Analizá los tickets de compra adjuntos y devolvé ÚNICAMENTE un JSON válido (sin texto adicional) con un array de objetos con estas claves exactas:
[
  {
"codigo": "",
"nombre": "Nombre del producto",
"categoria": "General",
"unidad": "u",
"costo_unit": 1000,
"precio_venta": 1500,
"cantidad_compra": 10
  }
]
Reglas:
- Si el producto se vende por peso/volumen (ej: pan, queso, fiambre, verdura), usá "unidad": "kg" y la cantidad decimal.
- Si es por unidad, usá "unidad": "u".
- "costo_unit" es el precio unitario pagado en el ticket.
- "precio_venta" dejalo en 0 si no está especificado (o aplicá margen si se indicó abajo).
- No inventes códigos si no los conocés.
${extra ? "Instrucciones extra: " + extra : ""}`;
}

function copyStandardPrompt() {
  navigator.clipboard?.writeText(buildStandardPrompt());
  showMsg("llmMsg", "Prompt copiado. Pegalo en Gemini/ChatGPT junto con tus tickets y luego subí el Excel o CSV generado.", "ok");
}

async function processTicketsWithLLM() {
  saveLlmSettings();
  if (!llmConfig.apiKey) {
    return showMsg("llmMsg", "Ingresá tu API Key de Gemini u OpenAI, o usá 'Copiar Prompt para Chat IA'.", "err");
  }
  if (!uploadedTickets.length) {
    return showMsg("llmMsg", "Subí al menos una foto o PDF de ticket.", "err");
  }

  const btn = document.getElementById("btnProcessLlm");
  btn.disabled = true;
  btn.textContent = "Analizando tickets...";
  showMsg("llmMsg", "Enviando tickets a la IA, esperá unos segundos...", "info");
  beginBusy();

  try {
    let rawText = "";
    const prompt = buildStandardPrompt();

    if (llmConfig.provider === "gemini") {
      const parts = [{ text: prompt }];
      for (const t of uploadedTickets) {
        parts.push({ inline_data: { mime_type: t.mimeType, data: t.base64 } });
      }
      const resp = await fetch(`https://generativelanguage.googleapis.com/v1beta/models/gemini-2.5-flash:generateContent?key=${encodeURIComponent(llmConfig.apiKey)}`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          contents: [{ parts }],
          generationConfig: { responseMimeType: "application/json" }
        })
      });
      if (!resp.ok) throw new Error(`Gemini HTTP ${resp.status}: ${await resp.text()}`);
      const data = await resp.json();
      rawText = data.candidates?.[0]?.content?.parts?.[0]?.text || "[]";
    } else {
      const content = [{ type: "text", text: prompt }];
      for (const t of uploadedTickets) {
        content.push({ type: "image_url", image_url: { url: t.dataUrl } });
      }
      const resp = await fetch("https://api.openai.com/v1/chat/completions", {
        method: "POST",
        headers: {
          "Content-Type": "application/json",
          "Authorization": "Bearer " + llmConfig.apiKey
        },
        body: JSON.stringify({
          model: "gpt-4o-mini",
          messages: [{ role: "user", content }],
          temperature: 0.1
        })
      });
      if (!resp.ok) throw new Error(`OpenAI HTTP ${resp.status}: ${await resp.text()}`);
      const data = await resp.json();
      rawText = data.choices?.[0]?.message?.content || "[]";
    }

    const cleaned = rawText.replace(/```json/gi, "").replace(/```/g, "").trim();
    const items = JSON.parse(cleaned);
    if (!Array.isArray(items)) throw new Error("La respuesta de la IA no es una lista JSON válida.");

    pendingImportRows = items.map(it => ({
      codigo: (it.codigo || "").trim(),
      nombre: (it.nombre || "").trim(),
      categoria: (it.categoria || "General").trim(),
      unidad: (it.unidad || "u").trim(),
      costo_unit: Number(it.costo_unit) || 0,
      precio_venta: Number(it.precio_venta) || 0,
      cantidad_compra: Number(it.cantidad_compra) || 0
    })).filter(it => it.nombre);

    renderPendingImport();
    showMsg("llmMsg", `Listo: se extrajeron ${pendingImportRows.length} productos. Revisalos abajo, descargá el .xlsx estándar o aplicalos directo al stock.`, "ok");
  } catch (err) {
    showMsg("llmMsg", "Error al procesar con IA: " + err.message, "err");
  } finally {
    endBusy();
    btn.disabled = false;
    btn.textContent = "Analizar Tickets con IA";
  }
}

function handleImportXLS(ev) {
  const file = ev.target.files?.[0];
  if (!file) return;
  const reader = new FileReader();
  reader.onload = (e) => {
    try {
      const wb = XLSX.read(new Uint8Array(e.target.result), { type: "array" });
      const ws = wb.Sheets[wb.SheetNames[0]];
      const json = XLSX.utils.sheet_to_json(ws, { defval: "" });
      if (!json.length) return showMsg("importMsg", "El archivo no tiene filas de datos.", "err");

      pendingImportRows = json.map(row => {
        const get = (...keys) => {
          for (const k of keys) {
            for (const rk of Object.keys(row)) {
              if (rk.toLowerCase().trim() === k.toLowerCase()) return row[rk];
            }
          }
          return "";
        };
        return {
          codigo: String(get("codigo", "código", "code", "id") || "").trim(),
          nombre: String(get("nombre", "producto", "name") || "").trim(),
          categoria: String(get("categoria", "categoría", "category") || "General").trim(),
          unidad: String(get("unidad", "unit") || "u").trim(),
          costo_unit: parseNum(get("costo_unit", "costo", "cost")) || 0,
          precio_venta: parseNum(get("precio_venta", "precio", "price")) || 0,
          cantidad_compra: parseNum(get("cantidad_compra", "cantidad", "stock", "qty")) || 0
        };
      }).filter(r => r.nombre);

      renderPendingImport();
      showMsg("importMsg", `Se leyeron ${pendingImportRows.length} ítems del archivo "${file.name}". Revisalos abajo y hacé clic en "Aplicar al Stock".`, "ok");
    } catch (err) {
      showMsg("importMsg", "Error leyendo el archivo: " + err.message, "err");
    }
  };
  reader.readAsArrayBuffer(file);
  ev.target.value = "";
}

function renderPendingImport() {
  const card = document.getElementById("previewCard");
  const body = document.getElementById("pendingBody");
  document.getElementById("pendingCount").textContent = pendingImportRows.length;
  if (!pendingImportRows.length) {
    card.style.display = "none";
    return;
  }
  card.style.display = "block";
  body.innerHTML = pendingImportRows.map((r, i) => {
    const match = products.find(p =>
      (r.codigo && p.code.toUpperCase() === r.codigo.toUpperCase()) ||
      p.name.toLowerCase() === r.nombre.toLowerCase()
    );
    const badge = match
      ? `<span class="pill pill-info">Sumar a ${match.code}</span>`
      : `<span class="pill pill-ok">Nuevo (n+1)</span>`;
    return `
      <tr>
        <td><input class="mono" value="${r.codigo}" onchange="pendingImportRows[${i}].codigo=this.value.trim()" placeholder="Auto" style="width:90px;" /></td>
        <td><input value="${r.nombre}" onchange="pendingImportRows[${i}].nombre=this.value.trim()" style="min-width:150px;" /></td>
        <td><input value="${r.categoria}" onchange="pendingImportRows[${i}].categoria=this.value.trim()" style="width:110px;" /></td>
        <td>
          <select onchange="pendingImportRows[${i}].unidad=this.value" style="width:72px;">
            <option value="u" ${r.unidad === "u" ? "selected" : ""}>u</option>
            <option value="kg" ${r.unidad === "kg" ? "selected" : ""}>kg</option>
            <option value="g" ${r.unidad === "g" ? "selected" : ""}>g</option>
            <option value="L" ${r.unidad === "L" ? "selected" : ""}>L</option>
          </select>
        </td>
        <td><input type="number" step="0.01" value="${r.costo_unit}" onchange="pendingImportRows[${i}].costo_unit=Number(this.value)||0" style="width:90px;" /></td>
        <td><input type="number" step="0.01" value="${r.precio_venta}" onchange="pendingImportRows[${i}].precio_venta=Number(this.value)||0" style="width:90px;" /></td>
        <td><input type="number" step="any" value="${r.cantidad_compra}" onchange="pendingImportRows[${i}].cantidad_compra=Number(this.value)||0" style="width:85px;" /></td>
        <td>${badge}</td>
        <td><button class="btn btn-danger btn-sm" onclick="pendingImportRows.splice(${i},1); renderPendingImport();">×</button></td>
      </tr>`;
  }).join("");
}

function clearPendingImport() {
  pendingImportRows = [];
  renderPendingImport();
}

function downloadTemplateXLSX() {
  const data = [
    { codigo: "P-001", nombre: "Pan francés", categoria: "Panadería", unidad: "kg", costo_unit: 1200, precio_venta: 2200, cantidad_compra: 10 },
    { codigo: "", nombre: "Coca Cola 500cc", categoria: "Bebidas", unidad: "u", costo_unit: 1400, precio_venta: 2300, cantidad_compra: 24 }
  ];
  const ws = XLSX.utils.json_to_sheet(data);
  const wb = XLSX.utils.book_new();
  XLSX.utils.book_append_sheet(wb, ws, "Compra");
  XLSX.writeFile(wb, "plantilla_compra_stock.xlsx");
}

function exportPendingToXLSX() {
  if (!pendingImportRows.length) return;
  const ws = XLSX.utils.json_to_sheet(pendingImportRows);
  const wb = XLSX.utils.book_new();
  XLSX.utils.book_append_sheet(wb, ws, "Compra");
  const dateStr = new Date().toISOString().slice(0, 10);
  XLSX.writeFile(wb, `compra_stock_${dateStr}.xlsx`);
}

async function applyPendingImport() {
  if (!pendingImportRows.length) return;
  beginBusy();
  try {
  let added = 0;
  let updated = 0;

  for (const r of pendingImportRows) {
    if (!r.nombre) continue;
    let match = products.find(p =>
      (r.codigo && p.code.toUpperCase() === r.codigo.toUpperCase()) ||
      p.name.toLowerCase() === r.nombre.toLowerCase()
    );

    if (match) {
      match.stockInit = Number(((Number(match.stockInit) || 0) + (Number(r.cantidad_compra) || 0)).toFixed(3));
      if (r.costo_unit > 0) match.cost = r.costo_unit;
      if (r.precio_venta > 0) match.price = r.precio_venta;
      if (r.unidad) match.unit = r.unidad;
      updated++;

      if (accessToken && gsConfig.sheetId && match.row) {
        try {
          const range = encodeURIComponent(`'${gsConfig.invTab}'!D${match.row}:E${match.row}`);
          await sheetsFetch(`https://sheets.googleapis.com/v4/spreadsheets/${gsConfig.sheetId}/values/${range}?valueInputOption=USER_ENTERED`, {
            method: "PUT",
            body: JSON.stringify({ values: [[match.price, match.stockInit]] })
          });
        } catch (e) { console.warn(e); }
      }
    } else {
      const newCode = (r.codigo && !products.some(p => p.code.toUpperCase() === r.codigo.toUpperCase()))
        ? r.codigo
        : getNextProductCode();
      const newProd = {
        code: newCode,
        name: r.nombre,
        category: r.categoria || "General",
        price: r.precio_venta || 0,
        stockInit: r.cantidad_compra || 0,
        cost: r.costo_unit || 0,
        unit: r.unidad || "u",
        notes: "",
        row: products.length + 5
      };
      products.push(newProd);
      added++;

      if (accessToken && gsConfig.sheetId) {
        try {
          const range = encodeURIComponent(`'${gsConfig.invTab}'!A5:K5`);
          const values = [[newProd.code, newProd.name, newProd.category, newProd.price, newProd.stockInit, 0, newProd.stockInit, newProd.stockInit <= 0 ? "Sin Stock" : newProd.stockInit <= 3 ? "Bajo Stock" : "OK", "", newProd.cost ?? "", newProd.unit]];
          await sheetsFetch(`https://sheets.googleapis.com/v4/spreadsheets/${gsConfig.sheetId}/values/${range}:append?valueInputOption=USER_ENTERED`, {
            method: "POST",
            body: JSON.stringify({ values })
          });
        } catch (e) { console.warn(e); }
      }
    }
  }

  persist();
  renderAll();
  pendingImportRows = [];
  renderPendingImport();
  showMsg("importMsg", `Stock actualizado: ${updated} producto(s) sumado(s) y ${added} nuevo(s) agregado(s).`, "ok");
  } finally {
    endBusy();
  }
}

function exportSalesCSV() {
  const hdr = ["Fecha", "Código", "Producto", "Precio Unit.", "Cantidad", "Total", "Medio de Pago", "Estado", "Nota"];
  const lines = [hdr.join(",")].concat(sales.map(s => [s.date, s.code, `"${s.product}"`, s.price, s.qty, s.total, s.pay, s.status, `"${s.note || ""}"`].join(",")));
  downloadCSV("registro_ventas.csv", lines.join("\n"));
}

function exportInvCSV() {
  const hdr = ["Código", "Producto", "Categoría", "Unidad", "Precio Venta", "Costo Unit.", "Stock Inicial", "Vendidos", "Stock Actual"];
  const lines = [hdr.join(",")].concat(products.map(p => {
    const sold = getSoldCount(p.name);
    return [p.code, `"${p.name}"`, `"${p.category}"`, p.unit || "u", p.price ?? "", p.cost ?? "", p.stockInit, sold, Number((p.stockInit - sold).toFixed(3))].join(",");
  }));
  downloadCSV("inventario.csv", lines.join("\n"));
}

function exportInvXLSX() {
  const data = products.map(p => {
    const sold = getSoldCount(p.name);
    return {
      codigo: p.code,
      nombre: p.name,
      categoria: p.category,
      unidad: p.unit || "u",
      precio_venta: p.price ?? 0,
      costo_unit: p.cost ?? 0,
      cantidad_compra: Number((p.stockInit - sold).toFixed(3))
    };
  });
  const ws = XLSX.utils.json_to_sheet(data);
  const wb = XLSX.utils.book_new();
  XLSX.utils.book_append_sheet(wb, ws, "Inventario");
  XLSX.writeFile(wb, "inventario_estandar.xlsx");
}

function downloadCSV(name, content) {
  const blob = new Blob([content], { type: "text/csv;charset=utf-8;" });
  const a = document.createElement("a");
  a.href = URL.createObjectURL(blob);
  a.download = name;
  a.click();
}

function initOriginHelper() {
  const el = document.getElementById("currentOrigin");
  if (el) {
    el.textContent = window.location.origin === "null" ? "Subí a GitHub Pages para tener un origen HTTPS" : window.location.origin;
  }
}
function copyOrigin() {
  const origin = window.location.origin;
  if (!origin || origin === "null") return showMsg("sheetsMsg", "Abrí la app desde GitHub Pages para copiar su URL de origen.", "info");
  navigator.clipboard?.writeText(origin);
  showMsg("sheetsMsg", "Origen copiado: " + origin, "ok");
}

// ---------- BUILD VERSION CHECKER (WEB WORKER) & IDLE HOT RELOAD ----------
const UPDATE_CFG = {
  pollIntervalMs: 10000,
  idleTimeoutMs: 15000,
  idleCheckIntervalMs: 2000,
  reloadGuardKey: "pos_reload_guard_v1",
  maxAutoReloadsPerVersion: 2,
  reloadGuardWindowMs: 120000
};

let activeRequests = 0;
let oauthInProgress = false;
let oauthSafetyTimer = null;
let lastActivityAt = Date.now();
let currentBuildVersion = "dev";
let currentBuildHashes = null;
let pendingUpdate = null;
let updateWorker = null;
let idleCheckTimer = null;
let applyingUpdate = false;
let autoReloadPaused = false;
let toastClearTimer = null;

function beginBusy() {
  activeRequests += 1;
}

function endBusy() {
  activeRequests = Math.max(0, activeRequests - 1);
  if (pendingUpdate) maybeApplyPendingUpdate();
}

function setOAuthInProgress(flag) {
  oauthInProgress = Boolean(flag);
  if (oauthSafetyTimer) {
    clearTimeout(oauthSafetyTimer);
    oauthSafetyTimer = null;
  }
  if (oauthInProgress) {
    oauthSafetyTimer = setTimeout(() => {
      oauthInProgress = false;
      if (pendingUpdate) maybeApplyPendingUpdate();
    }, 5 * 60 * 1000);
  } else if (pendingUpdate) {
    maybeApplyPendingUpdate();
  }
}

function parseHashesMeta(raw) {
  if (!raw) return null;
  const out = {};
  raw.split(",").forEach(part => {
    const [k, v] = part.split("=").map(s => (s || "").trim());
    if (k && v) out[k] = v;
  });
  return (out.html && out.css && out.js) ? out : null;
}

function updateBuildBadge(version) {
  const badge = document.getElementById("buildVersionBadge");
  if (badge) badge.textContent = `v ${version || "dev"}`;
}

function markUserActivity() {
  lastActivityAt = Date.now();
}

function bindActivityListeners() {
  const events = ["pointerdown", "keydown", "input", "change", "wheel", "touchstart"];
  events.forEach(ev => {
    window.addEventListener(ev, markUserActivity, { passive: true, capture: true });
  });
  document.addEventListener("visibilitychange", () => {
    if (document.visibilityState === "hidden" && pendingUpdate) {
      maybeApplyPendingUpdate();
    }
  });
}

function isAddProductFormOpen() {
  const el = document.getElementById("addProdForm");
  if (!el) return false;
  return window.getComputedStyle(el).display !== "none";
}

function hasUnsavedSaleNote() {
  const el = document.getElementById("saleNote");
  return Boolean(el && el.value.trim().length > 0);
}

function isAppIdle() {
  if (applyingUpdate || oauthInProgress || activeRequests > 0) return false;
  if (cart.length > 0) return false;
  if (uploadedTickets.length > 0) return false;
  if (pendingImportRows.length > 0) return false;
  if (isAddProductFormOpen()) return false;
  if (hasUnsavedSaleNote()) return false;
  if (Date.now() - lastActivityAt < UPDATE_CFG.idleTimeoutMs) return false;
  return true;
}

function setUpdateBanner(text, opts = {}) {
  const banner = document.getElementById("updateBanner");
  const textEl = document.getElementById("updateBannerText");
  const applyBtn = document.getElementById("updateBannerApplyBtn");
  if (!banner || !textEl) return;

  if (toastClearTimer) {
    clearTimeout(toastClearTimer);
    toastClearTimer = null;
  }

  banner.classList.remove("is-applied", "is-warn");
  if (opts.variant === "applied") banner.classList.add("is-applied");
  if (opts.variant === "warn") banner.classList.add("is-warn");

  textEl.textContent = text;
  if (applyBtn) {
    applyBtn.style.display = opts.showButton ? "inline-flex" : "none";
    applyBtn.textContent = opts.buttonText || "Recargar ahora";
  }
  banner.hidden = false;

  if (opts.autoHideMs) {
    toastClearTimer = setTimeout(() => {
      banner.hidden = true;
    }, opts.autoHideMs);
  }
}

function hideUpdateBanner() {
  const banner = document.getElementById("updateBanner");
  if (banner) banner.hidden = true;
}

function hotReloadStylesheet(nextVersion, nextHashes) {
  return new Promise((resolve, reject) => {
    const oldLink = document.getElementById("app-styles");
    const newLink = document.createElement("link");
    newLink.rel = "stylesheet";
    newLink.href = `./styles.css?v=${encodeURIComponent(nextVersion)}&t=${Date.now()}`;
    newLink.id = "app-styles-next";

    const timeout = setTimeout(() => {
      newLink.remove();
      reject(new Error("Timeout cargando styles.css"));
    }, 10000);

    newLink.onload = () => {
      clearTimeout(timeout);
      if (oldLink && oldLink.parentNode) oldLink.remove();
      newLink.id = "app-styles";
      currentBuildVersion = nextVersion;
      if (nextHashes && nextHashes.html && nextHashes.css && nextHashes.js) {
        currentBuildHashes = { ...nextHashes };
      }
      const verMeta = document.querySelector('meta[name="app-build-version"]');
      if (verMeta) verMeta.setAttribute("content", currentBuildVersion);
      if (currentBuildHashes) {
        const hashMeta = document.querySelector('meta[name="app-build-hashes"]');
        if (hashMeta) {
          hashMeta.setAttribute("content", `html=${currentBuildHashes.html},css=${currentBuildHashes.css},js=${currentBuildHashes.js}`);
        }
      }
      updateBuildBadge(currentBuildVersion);
      if (updateWorker) {
        updateWorker.postMessage({
          type: "update-baseline",
          version: currentBuildVersion,
          hashes: currentBuildHashes
        });
      }
      resolve();
    };

    newLink.onerror = () => {
      clearTimeout(timeout);
      newLink.remove();
      reject(new Error("No se pudo cargar el nuevo styles.css"));
    };

    if (oldLink && oldLink.parentNode) {
      oldLink.parentNode.insertBefore(newLink, oldLink.nextSibling);
    } else {
      document.head.appendChild(newLink);
    }
  });
}

function canAutoReloadVersion(nextVersion) {
  try {
    const raw = sessionStorage.getItem(UPDATE_CFG.reloadGuardKey);
    if (!raw) return true;
    const state = JSON.parse(raw);
    if (state.version !== nextVersion) return true;
    if (Date.now() - state.ts > UPDATE_CFG.reloadGuardWindowMs) return true;
    return state.count < UPDATE_CFG.maxAutoReloadsPerVersion;
  } catch (_) {
    return true;
  }
}

function recordAutoReloadAttempt(nextVersion) {
  try {
    let count = 1;
    const raw = sessionStorage.getItem(UPDATE_CFG.reloadGuardKey);
    if (raw) {
      const state = JSON.parse(raw);
      if (state.version === nextVersion && Date.now() - state.ts <= UPDATE_CFG.reloadGuardWindowMs) {
        count = (state.count || 0) + 1;
      }
    }
    sessionStorage.setItem(UPDATE_CFG.reloadGuardKey, JSON.stringify({
      version: nextVersion,
      count,
      ts: Date.now()
    }));
  } catch (_) {}
}

function clearReloadGuardIfMatched() {
  try {
    const raw = sessionStorage.getItem(UPDATE_CFG.reloadGuardKey);
    if (!raw) return;
    const state = JSON.parse(raw);
    if (state.version === currentBuildVersion) {
      sessionStorage.removeItem(UPDATE_CFG.reloadGuardKey);
    }
  } catch (_) {}
}

async function performFullReload(nextVersion) {
  try {
    await Promise.allSettled([
      fetch("./index.html", { cache: "reload" }),
      fetch(`./styles.css?v=${encodeURIComponent(nextVersion)}`, { cache: "reload" }),
      fetch(`./app.js?v=${encodeURIComponent(nextVersion)}`, { cache: "reload" })
    ]);
  } catch (_) {}
  const targetUrl = new URL(window.location.href);
  targetUrl.searchParams.set("_v", nextVersion);
  window.location.replace(targetUrl.toString());
}

async function applyPendingUpdate(force = false) {
  if (!pendingUpdate || applyingUpdate) return;
  const update = pendingUpdate;
  applyingUpdate = true;

  try {
    if (update.cssOnly) {
      await hotReloadStylesheet(update.nextVersion, update.serverData && update.serverData.files);
      pendingUpdate = null;
      autoReloadPaused = false;
      if (idleCheckTimer) {
        clearInterval(idleCheckTimer);
        idleCheckTimer = null;
      }
      setUpdateBanner(`Estilos actualizados (v ${update.nextVersion})`, {
        variant: "applied",
        showButton: false,
        autoHideMs: 3500
      });
      return;
    }

    if (!force && !canAutoReloadVersion(update.nextVersion)) {
      autoReloadPaused = true;
      setUpdateBanner(`Nueva versión lista (v ${update.nextVersion}). Tocá recargar cuando quieras.`, {
        variant: "warn",
        showButton: true,
        buttonText: "Recargar ahora"
      });
      return;
    }

    if (!force) {
      recordAutoReloadAttempt(update.nextVersion);
    } else {
      try { sessionStorage.removeItem(UPDATE_CFG.reloadGuardKey); } catch (_) {}
    }

    setUpdateBanner(`Actualizando a v ${update.nextVersion}...`, { showButton: false });
    await performFullReload(update.nextVersion);
  } catch (err) {
    console.warn("Error aplicando actualización:", err);
    if (update.cssOnly) {
      update.cssOnly = false;
      setUpdateBanner(`Nueva versión disponible (v ${update.nextVersion}). Tocá para recargar.`, {
        variant: "warn",
        showButton: true,
        buttonText: "Recargar ahora"
      });
    }
  } finally {
    applyingUpdate = false;
  }
}

function applyPendingUpdateNow() {
  applyPendingUpdate(true);
}

function maybeApplyPendingUpdate() {
  if (!pendingUpdate || applyingUpdate || autoReloadPaused) return;
  if (isAppIdle()) {
    applyPendingUpdate(false);
  }
}

function ensureIdleWatcher() {
  if (idleCheckTimer) return;
  idleCheckTimer = setInterval(() => {
    if (!pendingUpdate) {
      clearInterval(idleCheckTimer);
      idleCheckTimer = null;
      return;
    }
    maybeApplyPendingUpdate();
  }, UPDATE_CFG.idleCheckIntervalMs);
}

function initVersionUpdater() {
  const cleanUrl = new URL(window.location.href);
  if (cleanUrl.searchParams.has("_v")) {
    cleanUrl.searchParams.delete("_v");
    window.history.replaceState({}, "", cleanUrl.toString());
  }

  const verMeta = document.querySelector('meta[name="app-build-version"]');
  currentBuildVersion = (verMeta && verMeta.getAttribute("content")) ? verMeta.getAttribute("content").trim() : "dev";
  const hashMeta = document.querySelector('meta[name="app-build-hashes"]');
  currentBuildHashes = parseHashesMeta(hashMeta ? hashMeta.getAttribute("content") : "");

  updateBuildBadge(currentBuildVersion);
  clearReloadGuardIfMatched();
  bindActivityListeners();

  if (window.location.protocol === "file:" || typeof Worker === "undefined") {
    return;
  }

  try {
    const workerUrl = new URL("./version-worker.js", window.location.href).toString();
    const versionUrl = new URL("./version.json", window.location.href).toString();
    updateWorker = new Worker(workerUrl);

    updateWorker.addEventListener("message", (event) => {
      const msg = event.data || {};
      if (msg.type !== "update-available") return;
      if (msg.nextVersion === currentBuildVersion) return;

      if (pendingUpdate && pendingUpdate.nextVersion === msg.nextVersion && pendingUpdate.cssOnly === msg.cssOnly) {
        maybeApplyPendingUpdate();
        return;
      }

      pendingUpdate = {
        nextVersion: msg.nextVersion,
        cssOnly: Boolean(msg.cssOnly),
        changed: msg.changed || { html: true, css: true, js: true },
        serverData: msg.serverData || null
      };
      autoReloadPaused = false;

      if (isAppIdle()) {
        applyPendingUpdate(false);
      } else {
        const label = pendingUpdate.cssOnly
          ? `Nuevos estilos (v ${msg.nextVersion}). Se aplicarán al quedar libre.`
          : `Nueva versión disponible (v ${msg.nextVersion}). Se recargará cuando la app esté libre.`;
        setUpdateBanner(label, {
          showButton: true,
          buttonText: pendingUpdate.cssOnly ? "Aplicar ahora" : "Recargar ahora"
        });
        ensureIdleWatcher();
      }
    });

    updateWorker.postMessage({
      type: "init",
      versionUrl,
      currentVersion: currentBuildVersion,
      currentHashes: currentBuildHashes,
      intervalMs: UPDATE_CFG.pollIntervalMs
    });
  } catch (err) {
    console.warn("No se pudo iniciar version-worker:", err);
  }
}

function restoreSavedTab() {
  try {
    const saved = sessionStorage.getItem("pos_active_tab_v1");
    if (saved) switchTab(saved);
  } catch (_) {}
}

// Repair any duplicate IDs already in localStorage on startup
const startupFixes = repairDuplicateIds(products);
if (startupFixes.length > 0) {
  persist();
  showMsg("invNotice", `Se repararon ${startupFixes.length} ID(s) duplicado(s) locales: ${startupFixes.map(c => `${c.name} (${c.oldCode}→${c.newCode})`).join(", ")}`, "warn");
}

initOriginHelper();
loadConfigForm();
restoreAuthSession();
bindAuthStorageSync();
restoreSavedTab();
renderAll();
initVersionUpdater();
