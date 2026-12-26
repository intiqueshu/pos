"""End-to-end tests executing index.html in real headless Chrome via CDP."""

import json
import os
import re
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from cdp_client import HeadlessChrome

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
INDEX_PATH = os.path.join(REPO_ROOT, "index.html")

MOCK_GSI_JS = r"""
window.__gsiConfig = { mode: "success", token: "mock-access-token", expires_in: 3600, error: "access_denied" };
window.__gsiCalls = [];
window.google = {
  accounts: {
    oauth2: {
      initTokenClient(opts) {
        const call = { client_id: opts.client_id, scope: opts.scope, prompt: null };
        window.__gsiCalls.push(call);
        return {
          requestAccessToken(reqOpts) {
            call.prompt = reqOpts && reqOpts.prompt !== undefined ? reqOpts.prompt : null;
            if (window.__gsiConfig.mode === "success") {
              opts.callback({
                access_token: window.__gsiConfig.token,
                expires_in: window.__gsiConfig.expires_in
              });
            } else {
              opts.callback({ error: window.__gsiConfig.error });
            }
          }
        };
      }
    }
  }
};
"""

MOCK_XLSX_JS = r"""
window.__xlsxLog = [];
window.__xlsxReadData = [];
window.XLSX = {
  read(bytes, opts) {
    window.__xlsxLog.push({ op: "read", opts });
    return { SheetNames: ["Hoja1"], Sheets: { Hoja1: { __mock: true } } };
  },
  utils: {
    sheet_to_json(ws, opts) {
      window.__xlsxLog.push({ op: "sheet_to_json", opts });
      return window.__xlsxReadData.slice();
    },
    json_to_sheet(data) {
      window.__xlsxLog.push({ op: "json_to_sheet", data });
      return { __sheetData: data };
    },
    book_new() {
      return { SheetNames: [], Sheets: {} };
    },
    book_append_sheet(wb, ws, name) {
      wb.SheetNames.push(name);
      wb.Sheets[name] = ws;
      window.__xlsxLog.push({ op: "book_append_sheet", name, ws });
    }
  },
  writeFile(wb, filename) {
    window.__xlsxLog.push({ op: "writeFile", filename, wb });
  }
};
"""

HARNESS_HELPERS_JS = r"""
window.__installTestHooks = function() {
  window.__downloads = [];
  window.__fetchLog = [];
  window.__fetchHandler = null;
  window.__copiedText = null;
  window.__origBlob = window.__origBlob || window.Blob;
  window.__blobMap = new Map();

  if (!window.__hooksInstalled) {
    window.__hooksInstalled = true;

    const origCreate = URL.createObjectURL.bind(URL);
    URL.createObjectURL = function(blob) {
      const url = "mock-blob://" + (window.__blobMap.size + 1);
      window.__blobMap.set(url, blob);
      return url;
    };

    const origClick = HTMLAnchorElement.prototype.click;
    HTMLAnchorElement.prototype.click = function() {
      if (this.download && this.href && this.href.startsWith("mock-blob://")) {
        const blob = window.__blobMap.get(this.href);
        window.__downloads.push({ filename: this.download, blob });
        return;
      }
      return origClick.apply(this, arguments);
    };

    window.__origFetch = window.fetch.bind(window);
    window.fetch = async function(url, opts = {}) {
      const entry = {
        url: String(url),
        method: (opts.method || "GET").toUpperCase(),
        headers: opts.headers || {},
        body: opts.body ? JSON.parse(opts.body) : null
      };
      window.__fetchLog.push(entry);
      if (typeof window.__fetchHandler === "function") {
        const resp = await window.__fetchHandler(entry);
        return {
          ok: resp.ok !== false,
          status: resp.status || (resp.ok === false ? 500 : 200),
          async json() { return resp.json !== undefined ? resp.json : {}; },
          async text() { return resp.text !== undefined ? resp.text : JSON.stringify(resp.json || {}); }
        };
      }
      throw new Error("Unexpected real fetch in offline test: " + url);
    };

    if (!navigator.clipboard) {
      Object.defineProperty(navigator, "clipboard", {
        value: { writeText: async (txt) => { window.__copiedText = txt; } },
        configurable: true
      });
    } else {
      navigator.clipboard.writeText = async (txt) => { window.__copiedText = txt; };
    }
  }
};
"""


def _build_served_html():
    with open(INDEX_PATH, "r", encoding="utf-8") as f:
        html = f.read()
    # Rewrite ONLY external CDN script tags to local offline mocks (index.html untouched on disk)
    html = re.sub(
        r'<script[^>]+src="https://accounts\.google\.com/gsi/client"[^>]*></script>',
        '<script src="/__mock__/gsi.js"></script>',
        html,
    )
    html = re.sub(
        r'<script[^>]+src="https://cdn\.sheetjs\.com/[^"]+"[^>]*></script>',
        '<script src="/__mock__/xlsx.js"></script>',
        html,
    )
    html = html.replace("</head>", f"<script>{HARNESS_HELPERS_JS}</script></head>", 1)
    return html.encode("utf-8")


class _TestHTTPServer(ThreadingHTTPServer):
    daemon_threads = True


def _make_handler(served_html):
    static_files = {
        "/app.js": ("application/javascript; charset=utf-8", os.path.join(REPO_ROOT, "app.js")),
        "/styles.css": ("text/css; charset=utf-8", os.path.join(REPO_ROOT, "styles.css")),
        "/version-worker.js": ("application/javascript; charset=utf-8", os.path.join(REPO_ROOT, "version-worker.js")),
        "/version.json": ("application/json; charset=utf-8", os.path.join(REPO_ROOT, "version.json")),
    }

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format, *args):
            pass  # keep test output clean

        def do_GET(self):
            clean_path = self.path.split("?", 1)[0]
            if clean_path in ("/", "/index.html"):
                self._send(200, "text/html; charset=utf-8", served_html)
            elif clean_path == "/__mock__/gsi.js":
                self._send(200, "application/javascript; charset=utf-8", MOCK_GSI_JS.encode("utf-8"))
            elif clean_path == "/__mock__/xlsx.js":
                self._send(200, "application/javascript; charset=utf-8", MOCK_XLSX_JS.encode("utf-8"))
            elif clean_path in static_files:
                ctype, fpath = static_files[clean_path]
                with open(fpath, "rb") as f:
                    self._send(200, ctype, f.read())
            else:
                self._send(404, "text/plain; charset=utf-8", b"Not found")

        def _send(self, code, content_type, data):
            self.send_response(code)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

    return Handler


SAMPLE_PRODUCTS = [
    {
        "code": "P-001",
        "name": "Pan francés",
        "category": "Panadería",
        "price": 2200,
        "stockInit": 10,
        "cost": 1200,
        "unit": "kg",
        "notes": "",
        "row": 5,
    },
    {
        "code": "P-002",
        "name": "Coca Cola 500cc",
        "category": "Bebidas",
        "price": 1500,
        "stockInit": 3,
        "cost": 900,
        "unit": "u",
        "notes": "",
        "row": 6,
    },
    {
        "code": "P-005",
        "name": "Yerba Mate 500g",
        "category": "Almacén",
        "price": 3200,
        "stockInit": 0,
        "cost": 2100,
        "unit": "u",
        "notes": "",
        "row": 7,
    },
    {
        "code": "P-008",
        "name": "Queso Cremoso",
        "category": "Lácteos",
        "price": None,
        "stockInit": 5,
        "cost": 4000,
        "unit": "kg",
        "notes": "",
        "row": 8,
    },
]


class POSE2ETests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        served = _build_served_html()
        cls.server = _TestHTTPServer(("127.0.0.1", 0), _make_handler(served))
        cls.base_url = f"http://127.0.0.1:{cls.server.server_address[1]}"
        cls.server_thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.server_thread.start()

        cls.chrome = HeadlessChrome()
        cls.chrome.start()
        cls.chrome.navigate_and_wait(f"{cls.base_url}/index.html")
        cls.chrome.eval_js("window.__installTestHooks()")

    @classmethod
    def tearDownClass(cls):
        if getattr(cls, "chrome", None):
            cls.chrome.stop()
        if getattr(cls, "server", None):
            cls.server.shutdown()
            cls.server.server_close()

    def setUp(self):
        self.chrome.clear_errors()
        self.reload_clean()

    def tearDown(self):
        self.assertEqual(self.chrome.exceptions, [], f"Excepciones JS inesperadas: {self.chrome.exceptions}")
        self.assertEqual(self.chrome.console_errors, [], f"Errores en console.error: {self.chrome.console_errors}")

    def reload_clean(self, ls_data=None):
        """Clear localStorage & sessionStorage, optionally seed keys, and reload index.html."""
        seed_js = ""
        if ls_data:
            for k, v in ls_data.items():
                seed_js += f"localStorage.setItem({json.dumps(k)}, {json.dumps(json.dumps(v))});\n"
        self.chrome.eval_js(f"localStorage.clear();\nsessionStorage.clear();\n{seed_js}")
        self.chrome.navigate_and_wait(f"{self.base_url}/index.html")
        self.chrome.eval_js("window.__installTestHooks()")

    def js(self, expr):
        return self.chrome.eval_js(expr)

    # ------------------------------------------------------------------
    # 1. STARTUP, NAVIGATION & DUPLICATE REPAIR
    # ------------------------------------------------------------------
    def test_startup_empty_state_and_no_errors(self):
        state = self.js("""({
            title: document.querySelector("header h1").textContent.trim(),
            connText: document.getElementById("connText").textContent.trim(),
            salesCount: document.getElementById("salesCount").textContent,
            invCount: document.getElementById("invCount").textContent,
            posText: document.getElementById("posGrid").textContent,
            invText: document.getElementById("invBody").textContent,
            salesText: document.getElementById("salesBody").textContent,
            originText: document.getElementById("currentOrigin").textContent
        })""")
        self.assertEqual(state["title"], "POS & Control de Stock")
        self.assertEqual(state["connText"], "Sin conectar a Google Sheets")
        self.assertEqual(state["salesCount"], "0")
        self.assertEqual(state["invCount"], "0")
        self.assertIn("No se encontraron productos", state["posText"])
        self.assertIn("No hay productos", state["invText"])
        self.assertIn("No hay ventas", state["salesText"])
        self.assertEqual(state["originText"], self.base_url)

    def test_navigation_tabs_and_badge_click(self):
        for tab in ("sales", "inv", "llm", "sheets", "pos"):
            self.js(f'document.querySelector(\'nav button[data-tab="{tab}"]\').click()')
            active_view = self.js('document.querySelector(".view.active").id')
            active_btn = self.js('document.querySelector("nav button.active").dataset.tab')
            self.assertEqual(active_view, f"view-{tab}")
            self.assertEqual(active_btn, tab)

        self.js('document.getElementById("connBadge").click()')
        self.assertEqual(self.js('document.querySelector(".view.active").id'), "view-sheets")

    def test_startup_repairs_duplicate_ids_in_local_storage(self):
        duped = [
            {"code": "P-001", "name": "Prod A", "category": "Gen", "price": 100, "stockInit": 5, "cost": 50, "unit": "u", "row": 5},
            {"code": "p-001", "name": "Prod B", "category": "Gen", "price": 200, "stockInit": 5, "cost": 100, "unit": "u", "row": 6},
            {"code": "", "name": "Prod C", "category": "Gen", "price": 300, "stockInit": 5, "cost": 150, "unit": "u", "row": 7},
            {"code": "P-010", "name": "Prod D", "category": "Gen", "price": 400, "stockInit": 5, "cost": 200, "unit": "u", "row": 8},
        ]
        self.reload_clean({"pos_negocio_products_v3": duped})
        codes = self.js("products.map(p => p.code)")
        saved_codes = self.js("JSON.parse(localStorage.getItem('pos_negocio_products_v3')).map(p => p.code)")
        notice = self.js('document.getElementById("invNotice").textContent')

        # Keeps first occurrence (P-001), moves later duplicates & empties to n+1 (> P-010)
        self.assertEqual(codes, ["P-001", "P-011", "P-012", "P-010"])
        self.assertEqual(saved_codes, codes)
        self.assertIn("2 ID(s) duplicado(s)", notice)
        self.assertIn("Prod B (p-001→P-011)", notice)
        self.assertIn("Prod C ((vacío)→P-012)", notice)

    # ------------------------------------------------------------------
    # 2. PURE HELPER FUNCTIONS
    # ------------------------------------------------------------------
    def test_fmt_ars_and_fmt_qty(self):
        res = self.js("""({
            arsNull: fmtARS(null),
            arsUndef: fmtARS(undefined),
            arsEmpty: fmtARS(""),
            arsNaN: fmtARS(NaN),
            arsZero: fmtARS(0),
            arsInt: fmtARS(1500),
            arsDec: fmtARS(1500.5),
            qtyInt: fmtQty(2.0),
            qtyDec: fmtQty(1.25),
            qtyRound: fmtQty(1.23456),
            qtyBad: fmtQty("abc")
        })""")
        self.assertEqual(res["arsNull"], "—")
        self.assertEqual(res["arsUndef"], "—")
        self.assertEqual(res["arsEmpty"], "—")
        self.assertEqual(res["arsNaN"], "—")
        self.assertEqual(res["arsZero"], "$ 0")
        self.assertTrue(res["arsInt"].startswith("$ "))
        self.assertIn("500", res["arsInt"])
        self.assertTrue(res["arsDec"].startswith("$ "))
        self.assertEqual(res["qtyInt"], "2")
        self.assertEqual(res["qtyDec"], "1.25")
        self.assertEqual(res["qtyRound"], "1.235")
        self.assertEqual(res["qtyBad"], "0")

    def test_parse_num(self):
        res = self.js("""({
            nNull: parseNum(null),
            nEmpty: parseNum(""),
            nSpace: parseNum("   "),
            nUndef: parseNum(undefined),
            nInt: parseNum("42"),
            nDotDec: parseNum("1.25"),
            nZeroDec3: parseNum("0.250"),
            nLongDec: parseNum("1234.567"),
            nNegDot: parseNum("-3.5"),
            nARThousands: parseNum("2.000"),
            nARMillions: parseNum("1.250.000"),
            nNegThousands: parseNum("-15.500"),
            nARS: parseNum("$ 1.500,50"),
            nARSInt: parseNum("1.500,00"),
            nCommaDec: parseNum("0,75"),
            nNum: parseNum(123.45),
            nNumInt: parseNum(2000)
        })""")
        self.assertIsNone(res["nNull"])
        self.assertIsNone(res["nEmpty"])
        self.assertIsNone(res["nSpace"])
        self.assertIsNone(res["nUndef"])
        self.assertEqual(res["nInt"], 42)
        self.assertEqual(res["nDotDec"], 1.25)
        self.assertEqual(res["nZeroDec3"], 0.25)
        self.assertEqual(res["nLongDec"], 1234.567)
        self.assertEqual(res["nNegDot"], -3.5)
        self.assertEqual(res["nARThousands"], 2000)
        self.assertEqual(res["nARMillions"], 1250000)
        self.assertEqual(res["nNegThousands"], -15500)
        self.assertEqual(res["nARS"], 1500.5)
        self.assertEqual(res["nARSInt"], 1500)
        self.assertEqual(res["nCommaDec"], 0.75)
        self.assertEqual(res["nNum"], 123.45)
        self.assertEqual(res["nNumInt"], 2000)

    def test_extract_sheet_id(self):
        res = self.js("""({
            empty: extractSheetId(""),
            url: extractSheetId("https://docs.google.com/spreadsheets/d/1AbC_2dEf-3GhI/edit#gid=0"),
            bare: extractSheetId("  1AbC_2dEf-3GhI  ")
        })""")
        self.assertEqual(res["empty"], "")
        self.assertEqual(res["url"], "1AbC_2dEf-3GhI")
        self.assertEqual(res["bare"], "1AbC_2dEf-3GhI")

    def test_code_generation_and_repair_helpers(self):
        res = self.js("""({
            p1: parseCodeNum("P-001"),
            p42: parseCodeNum("P-42"),
            pBare: parseCodeNum("123"),
            pEmpty: parseCodeNum(""),
            pAlpha: parseCodeNum("ABC"),
            f1: formatCode(1),
            f42: formatCode(42),
            f1000: formatCode(1000),
            nextEmpty: getNextProductCode([]),
            nextGap: getNextProductCode([{code:"P-001"}, {code:"P-010"}, {code:"P-003"}]),
            nextMixed: getNextProductCode([{code:"A-005"}, {code:"P-002"}])
        })""")
        self.assertEqual(res["p1"], 1)
        self.assertEqual(res["p42"], 42)
        self.assertEqual(res["pBare"], 123)
        self.assertEqual(res["pEmpty"], 0)
        self.assertEqual(res["pAlpha"], 0)
        self.assertEqual(res["f1"], "P-001")
        self.assertEqual(res["f42"], "P-042")
        self.assertEqual(res["f1000"], "P-1000")
        self.assertEqual(res["nextEmpty"], "P-001")
        self.assertEqual(res["nextGap"], "P-011")
        self.assertEqual(res["nextMixed"], "P-006")

    # ------------------------------------------------------------------
    # 3. POS VIEW, FILTERS, FRACTIONAL CART & CHECKOUT
    # ------------------------------------------------------------------
    def test_pos_categories_search_and_stock_pills(self):
        self.reload_clean({"pos_negocio_products_v3": SAMPLE_PRODUCTS})
        cats = self.js('Array.from(document.querySelectorAll("#posCat option")).map(o => o.value)')
        self.assertEqual(cats, ["", "Almacén", "Bebidas", "Lácteos", "Panadería"])

        # Search by name, code, category
        self.js('document.getElementById("posSearch").value = "coca"; renderPosGrid();')
        self.assertEqual(self.js('document.querySelectorAll("#posGrid .prod-item").length'), 1)

        self.js('document.getElementById("posSearch").value = "p-005"; renderPosGrid();')
        self.assertIn("Sin stock", self.js('document.getElementById("posGrid").textContent'))

        self.js('document.getElementById("posSearch").value = ""; document.getElementById("posCat").value = "Lácteos"; renderPosGrid();')
        text = self.js('document.getElementById("posGrid").textContent')
        self.assertIn("Queso Cremoso", text)
        self.assertIn("Sin precio", text)
        self.assertIn("/kg", text)

        # Preserve selected category across renderAll
        self.js("renderAll();")
        self.assertEqual(self.js('document.getElementById("posCat").value'), "Lácteos")

        # Empty search result
        self.js('document.getElementById("posSearch").value = "zzzzz"; renderPosGrid();')
        self.assertIn("No se encontraron productos", self.js('document.getElementById("posGrid").textContent'))

    def test_cart_unit_and_fractional_controls(self):
        self.reload_clean({"pos_negocio_products_v3": SAMPLE_PRODUCTS})

        # Unit product: first add 1, second add +1 => 2, no quick buttons
        self.js('addToCart("P-002"); addToCart("P-002");')
        self.assertEqual(self.js("cart[0].qty"), 2)
        self.assertEqual(self.js('document.querySelectorAll("#cartItems .btn-ghost").length'), 0)

        # Fractional product (kg): first add 1, second add +0.5 => 1.5, has 4 quick buttons
        self.js('addToCart("P-001"); addToCart("P-001");')
        self.assertEqual(self.js("cart[1].qty"), 1.5)
        self.assertEqual(self.js('document.querySelectorAll("#cartItems .btn-ghost").length'), 4)

        # Direct decimal input with comma
        self.js('setQtyDirect("P-001", "1,25");')
        self.assertEqual(self.js("cart[1].qty"), 1.25)

        # Step adjustment via changeQty (-0.25 for kg, -1 for u)
        self.js('changeQty("P-001", -0.25); changeQty("P-002", -1);')
        self.assertEqual(self.js("cart[1].qty"), 1)
        self.assertEqual(self.js("cart[0].qty"), 1)

        # Total: 1 * 1500 + 1 * 2200 = 3700
        total_txt = self.js('document.getElementById("cartTotal").textContent')
        self.assertIn("3.700", total_txt)

        # Setting 0 or negative removes item
        self.js('setQtyDirect("P-001", "0");')
        self.assertEqual(self.js("cart.length"), 1)
        self.js('setQtyDirect("P-002", "abc");')
        self.assertEqual(self.js("cart.length"), 0)

        # Clear cart button
        self.js('addToCart("P-002"); clearCart();')
        self.assertEqual(self.js("cart.length"), 0)
        self.assertEqual(self.js('document.getElementById("cartTotal").textContent'), "$ 0")

    def test_confirm_sale_empty_cart_shows_error(self):
        self.js("confirmSale();")
        msg = self.js('document.getElementById("posMsg").textContent')
        cls = self.js('document.getElementById("posMsg").firstChild.className')
        self.assertIn("Agregá al menos un producto", msg)
        self.assertIn("msg-err", cls)

    def test_confirm_sale_local_and_undo_restores_stock(self):
        self.reload_clean({"pos_negocio_products_v3": SAMPLE_PRODUCTS})
        self.js("""
            addToCart("P-001");
            setQtyDirect("P-001", "0.75");
            document.getElementById("payMethod").value = "Mercado Pago";
            document.getElementById("saleNote").value = "cliente habitual";
            confirmSale();
        """)
        state = self.js("""({
            cartLen: cart.length,
            noteVal: document.getElementById("saleNote").value,
            salesLen: sales.length,
            firstSale: sales[0],
            salesCountBadge: document.getElementById("salesCount").textContent,
            panStock: 10 - getSoldCount("Pan francés"),
            posMsg: document.getElementById("posMsg").textContent,
            persistedLen: JSON.parse(localStorage.getItem("pos_negocio_sales_v3")).length
        })""")
        self.assertEqual(state["cartLen"], 0)
        self.assertEqual(state["noteVal"], "")
        self.assertEqual(state["salesLen"], 1)
        self.assertEqual(state["persistedLen"], 1)
        self.assertEqual(state["salesCountBadge"], "1")
        self.assertEqual(state["firstSale"]["qty"], 0.75)
        self.assertEqual(state["firstSale"]["total"], 1650)
        self.assertEqual(state["firstSale"]["pay"], "Mercado Pago")
        self.assertEqual(state["firstSale"]["note"], "cliente habitual")
        self.assertEqual(state["firstSale"]["status"], "Vendido")
        self.assertFalse(state["firstSale"]["synced"])
        self.assertEqual(state["panStock"], 9.25)
        self.assertIn("localStorage", state["posMsg"])

        # Undo sale restores stock and updates UI
        sale_id = state["firstSale"]["id"]
        self.js(f'undoSale("{sale_id}");')
        self.assertEqual(self.js("sales.length"), 0)
        self.assertEqual(self.js('document.getElementById("salesCount").textContent'), "0")
        self.assertEqual(self.js('getSoldCount("Pan francés")'), 0)

    def test_confirm_sale_connected_syncs_and_handles_error(self):
        self.reload_clean({
            "pos_negocio_products_v3": SAMPLE_PRODUCTS,
            "pos_negocio_gs_cfg_v3": {
                "clientId": "cid.apps.googleusercontent.com",
                "sheetId": "SHEET123",
                "invTab": "Inventario y Buscador",
                "salesTab": "Registro de Ventas",
            },
        })
        # Success sync
        res = self.js("""(async () => {
            accessToken = "tok-123";
            window.__fetchHandler = async () => ({ ok: true, status: 200, json: {} });
            addToCart("P-002");
            await confirmSale();
            return {
                synced: sales[0].synced,
                msg: document.getElementById("posMsg").textContent,
                req: window.__fetchLog[0]
            };
        })()""")
        self.assertTrue(res["synced"])
        self.assertIn("sincronizada", res["msg"])
        self.assertEqual(res["req"]["method"], "POST")
        self.assertIn("/SHEET123/values/", res["req"]["url"])
        self.assertIn(":append?valueInputOption=USER_ENTERED", res["req"]["url"])
        self.assertEqual(res["req"]["headers"]["Authorization"], "Bearer tok-123")
        self.assertEqual(res["req"]["body"]["values"][0][1], "P-002")

        # Error sync keeps sale local
        res_err = self.js("""(async () => {
            window.__fetchLog = [];
            window.__fetchHandler = async () => ({ ok: false, status: 500, text: "Boom" });
            addToCart("P-001");
            await confirmSale();
            return {
                synced: sales[0].synced,
                msg: document.getElementById("posMsg").textContent
            };
        })()""")
        self.assertFalse(res_err["synced"])
        self.assertIn("Error al subir a Sheets", res_err["msg"])

    # ------------------------------------------------------------------
    # 4. INVENTORY, ADD PRODUCT & STOCK ADJUSTMENT
    # ------------------------------------------------------------------
    def test_add_product_validation_auto_id_and_duplicate_override(self):
        self.reload_clean({"pos_negocio_products_v3": SAMPLE_PRODUCTS})

        # Open form pre-fills n+1 (P-008 exists => P-009)
        self.js("toggleAddProdForm();")
        self.assertEqual(self.js('document.getElementById("addProdForm").style.display'), "block")
        self.assertEqual(self.js('document.getElementById("npCode").value'), "P-009")

        # Missing name/price shows error
        self.js("addProduct();")
        self.assertIn("Completá al menos el Nombre", self.js('document.getElementById("npMsg").textContent'))

        # Trying to save duplicate code P-002 auto-reassigns to P-009
        self.js("""(async () => {
            document.getElementById("npCode").value = "P-002";
            document.getElementById("npName").value = "Fideos 500g";
            document.getElementById("npPrice").value = "1100";
            document.getElementById("npCost").value = "700";
            document.getElementById("npStock").value = "12,5";
            document.getElementById("npUnit").value = "kg";
            await addProduct();
        })()""")
        added = self.js("products[products.length - 1]")
        self.assertEqual(added["code"], "P-009")
        self.assertEqual(added["category"], "General")
        self.assertEqual(added["stockInit"], 12.5)
        self.assertEqual(added["unit"], "kg")
        # Next code automatically advances to P-010
        self.assertEqual(self.js('document.getElementById("npCode").value'), "P-010")

    def test_add_product_connected_appends_11_columns(self):
        self.reload_clean({
            "pos_negocio_products_v3": SAMPLE_PRODUCTS,
            "pos_negocio_gs_cfg_v3": {
                "clientId": "cid",
                "sheetId": "S1",
                "invTab": "Inventario y Buscador",
                "salesTab": "Registro de Ventas",
            },
        })
        req = self.js("""(async () => {
            accessToken = "tok";
            window.__fetchHandler = async () => ({ ok: true, json: {} });
            document.getElementById("npCode").value = "";
            document.getElementById("npName").value = "Leche Entera";
            document.getElementById("npCat").value = "Lácteos";
            document.getElementById("npPrice").value = "1800";
            document.getElementById("npCost").value = "1200";
            document.getElementById("npStock").value = "20";
            document.getElementById("npUnit").value = "L";
            await addProduct();
            return window.__fetchLog[0];
        })()""")
        self.assertEqual(req["method"], "POST")
        row = req["body"]["values"][0]
        self.assertEqual(len(row), 11)
        self.assertEqual(row[0], "P-009")
        self.assertEqual(row[1], "Leche Entera")
        self.assertEqual(row[10], "L")

    def test_inventory_table_and_adjust_stock(self):
        self.reload_clean({
            "pos_negocio_products_v3": SAMPLE_PRODUCTS,
            "pos_negocio_sales_v3": [
                {"id": "1", "date": "26/12/2026", "code": "P-001", "product": "Pan francés", "price": 2200, "qty": 1.25, "total": 2750, "pay": "Efectivo", "status": "Vendido", "synced": False},
                {"id": "2", "date": "26/12/2026", "code": "P-001", "product": "Pan francés", "price": 2200, "qty": 5, "total": 11000, "pay": "Efectivo", "status": "Anulado", "synced": False},
            ],
        })
        self.assertEqual(self.js('document.getElementById("invCount").textContent'), "4")
        # Non-Vendido sales must not reduce stock
        self.assertEqual(self.js('getSoldCount("Pan francés")'), 1.25)

        # Filter inventory
        self.js('document.getElementById("invSearch").value = "coca"; renderInvTable();')
        self.assertEqual(self.js('document.querySelectorAll("#invBody tr").length'), 1)
        self.assertIn("Bajo Stock", self.js('document.getElementById("invBody").textContent'))

        # Adjust stock clamps at 0 and persists
        self.js("adjustStock('P-002', -5);")
        self.assertEqual(self.js('products.find(p => p.code === "P-002").stockInit'), 0)
        self.assertEqual(self.js('JSON.parse(localStorage.getItem("pos_negocio_products_v3")).find(p => p.code === "P-002").stockInit'), 0)

        # Connected adjustStock PUTs cell E{row}
        self.js("""
            gsConfig.sheetId = "SH1";
            gsConfig.invTab = "Inventario y Buscador";
            accessToken = "tok";
            window.__fetchLog = [];
            window.__fetchHandler = async () => ({ ok: true, json: {} });
        """)
        req = self.js("""(async () => {
            await adjustStock("P-001", 0.5);
            return window.__fetchLog[0];
        })()""")
        self.assertEqual(req["method"], "PUT")
        self.assertIn("E5", req["url"])
        self.assertEqual(req["body"]["values"], [[10.5]])

    # ------------------------------------------------------------------
    # 5. CSV & XLSX EXPORTS
    # ------------------------------------------------------------------
    def test_csv_and_xlsx_exports(self):
        self.reload_clean({
            "pos_negocio_products_v3": SAMPLE_PRODUCTS[:2],
            "pos_negocio_sales_v3": [
                {"id": "1", "date": "26/12/2026", "code": "P-001", "product": "Pan francés", "price": 2200, "qty": 0.5, "total": 1100, "pay": "Efectivo", "status": "Vendido", "note": "sin bolsa", "synced": False},
            ],
        })
        csvs = self.js("""(async () => {
            window.__downloads = [];
            exportSalesCSV();
            exportInvCSV();
            const out = [];
            for (const d of window.__downloads) {
                out.push({ filename: d.filename, text: await d.blob.text() });
            }
            return out;
        })()""")
        self.assertEqual(csvs[0]["filename"], "registro_ventas.csv")
        self.assertIn("Fecha,Código,Producto,Precio Unit.,Cantidad,Total,Medio de Pago,Estado,Nota", csvs[0]["text"])
        self.assertIn('"Pan francés",2200,0.5,1100,Efectivo,Vendido,"sin bolsa"', csvs[0]["text"])

        self.assertEqual(csvs[1]["filename"], "inventario.csv")
        self.assertIn("Código,Producto,Categoría,Unidad,Precio Venta,Costo Unit.,Stock Inicial,Vendidos,Stock Actual", csvs[1]["text"])
        self.assertIn('P-001,"Pan francés","Panadería",kg,2200,1200,10,0.5,9.5', csvs[1]["text"])

        xlsx = self.js("""(() => {
            window.__xlsxLog = [];
            exportInvXLSX();
            downloadTemplateXLSX();
            return window.__xlsxLog.filter(x => x.op === "writeFile").map(x => ({
                filename: x.filename,
                sheet: x.wb.SheetNames[0],
                rows: x.wb.Sheets[x.wb.SheetNames[0]].__sheetData
            }));
        })()""")
        self.assertEqual(xlsx[0]["filename"], "inventario_estandar.xlsx")
        self.assertEqual(xlsx[0]["rows"][0]["cantidad_compra"], 9.5)
        self.assertEqual(xlsx[1]["filename"], "plantilla_compra_stock.xlsx")
        self.assertEqual(len(xlsx[1]["rows"]), 2)

    # ------------------------------------------------------------------
    # 6. LLM TICKET PROCESSING & EXCEL IMPORT
    # ------------------------------------------------------------------
    def test_llm_settings_and_prompt_copy(self):
        self.js("""(async () => {
            document.getElementById("llmProvider").value = "openai";
            document.getElementById("llmApiKey").value = "test-key-123";
            saveLlmSettings();
            document.getElementById("llmExtraPrompt").value = "Aplicar 30% margen";
            copyStandardPrompt();
        })()""")
        copied = self.js("window.__copiedText")
        self.assertIn('"codigo"', copied)
        self.assertIn('"cantidad_compra"', copied)
        self.assertIn("Instrucciones extra: Aplicar 30% margen", copied)
        self.assertIn("Prompt copiado", self.js('document.getElementById("llmMsg").textContent'))

        # Verify persisted across reload
        self.chrome.navigate_and_wait(f"{self.base_url}/index.html")
        self.chrome.eval_js("window.__installTestHooks()")
        self.assertEqual(self.js('document.getElementById("llmProvider").value'), "openai")
        self.assertEqual(self.js('document.getElementById("llmApiKey").value'), "test-key-123")

    def test_process_tickets_with_gemini_and_openai_and_errors(self):
        # Missing API key validation
        self.js("processTicketsWithLLM();")
        self.assertIn("Ingresá tu API Key", self.js('document.getElementById("llmMsg").textContent'))

        # Missing tickets validation
        self.js('document.getElementById("llmApiKey").value = "dummy-key"; processTicketsWithLLM();')
        self.assertIn("Subí al menos una foto", self.js('document.getElementById("llmMsg").textContent'))

        # Gemini success with fenced JSON
        res_g = self.js("""(async () => {
            document.getElementById("llmProvider").value = "gemini";
            document.getElementById("llmApiKey").value = "gem-key";
            uploadedTickets = [{ name: "t1.jpg", mimeType: "image/jpeg", dataUrl: "data:image/jpeg;base64,AA==", base64: "AA==" }];
            window.__fetchLog = [];
            window.__fetchHandler = async () => ({
                ok: true,
                json: {
                    candidates: [{
                        content: {
                            parts: [{
                                text: "```json\\n[{\\"codigo\\":\\"\\",\\"nombre\\":\\"Azúcar 1kg\\",\\"categoria\\":\\"Almacén\\",\\"unidad\\":\\"u\\",\\"costo_unit\\":900,\\"precio_venta\\":1400,\\"cantidad_compra\\":10}]\\n```"
                            }]
                        }
                    }]
                }
            });
            await processTicketsWithLLM();
            return {
                req: window.__fetchLog[0],
                rows: pendingImportRows,
                btnDisabled: document.getElementById("btnProcessLlm").disabled,
                previewDisplay: document.getElementById("previewCard").style.display
            };
        })()""")
        self.assertIn("generativelanguage.googleapis.com", res_g["req"]["url"])
        self.assertEqual(res_g["rows"][0]["nombre"], "Azúcar 1kg")
        self.assertFalse(res_g["btnDisabled"])
        self.assertEqual(res_g["previewDisplay"], "block")

        # OpenAI success
        res_o = self.js("""(async () => {
            document.getElementById("llmProvider").value = "openai";
            document.getElementById("llmApiKey").value = "oa-key";
            window.__fetchLog = [];
            window.__fetchHandler = async () => ({
                ok: true,
                json: {
                    choices: [{
                        message: {
                            content: JSON.stringify([
                                { codigo: "", nombre: "Harina 1kg", categoria: "Almacén", unidad: "u", costo_unit: 700, precio_venta: 1100, cantidad_compra: 5 }
                            ])
                        }
                    }]
                }
            });
            await processTicketsWithLLM();
            return { req: window.__fetchLog[0], rows: pendingImportRows };
        })()""")
        self.assertEqual(res_o["req"]["url"], "https://api.openai.com/v1/chat/completions")
        self.assertEqual(res_o["req"]["headers"]["Authorization"], "Bearer oa-key")
        self.assertEqual(res_o["rows"][0]["nombre"], "Harina 1kg")

        # Non-array JSON handled cleanly and button re-enabled
        res_bad = self.js("""(async () => {
            window.__fetchHandler = async () => ({
                ok: true,
                json: { choices: [{ message: { content: "{}" } }] }
            });
            await processTicketsWithLLM();
            return {
                msg: document.getElementById("llmMsg").textContent,
                btnDisabled: document.getElementById("btnProcessLlm").disabled
            };
        })()""")
        self.assertIn("no es una lista JSON válida", res_bad["msg"])
        self.assertFalse(res_bad["btnDisabled"])

    def test_import_xls_preview_and_apply_batch(self):
        self.reload_clean({
            "pos_negocio_products_v3": SAMPLE_PRODUCTS,
            "pos_negocio_gs_cfg_v3": {
                "clientId": "cid",
                "sheetId": "SH99",
                "invTab": "Inventario y Buscador",
                "salesTab": "Registro de Ventas",
            },
        })

        # Simulate SheetJS parsing Spanish/accented headers
        res = self.js("""(() => {
            window.__xlsxReadData = [
                { "código": "P-001", "producto": "Pan francés", "categoría": "Panadería", "unidad": "kg", "costo": "1.300,00", "precio": "2.500,00", "cantidad": "2,5" },
                { "code": "", "name": "coca cola 500cc", "category": "Bebidas", "unit": "u", "cost": 0, "price": 0, "qty": 10 },
                { "codigo": "", "nombre": "Arroz 1kg", "categoria": "Almacén", "unidad": "u", "costo_unit": 1000, "precio_venta": 1600, "cantidad_compra": 8 },
                { "codigo": "", "nombre": "", "cantidad": 99 }
            ];
            const ev = { target: { files: [new File(["x"], "compra.xlsx")], value: "compra.xlsx" } };
            return new Promise((resolve) => {
                handleImportXLS(ev);
                setTimeout(() => resolve({
                    rows: pendingImportRows,
                    badges: Array.from(document.querySelectorAll("#pendingBody .pill")).map(el => el.textContent.trim()),
                    count: document.getElementById("pendingCount").textContent
                }), 150);
            });
        })()""")
        self.assertEqual(res["count"], "3")  # blank nombre row filtered out
        self.assertEqual(res["badges"], ["Sumar a P-001", "Sumar a P-002", "Nuevo (n+1)"])

        # Apply batch while connected to Sheets
        applied = self.js("""(async () => {
            accessToken = "tok-batch";
            window.__fetchLog = [];
            window.__fetchHandler = async () => ({ ok: true, json: {} });
            await applyPendingImport();
            return {
                pan: products.find(p => p.code === "P-001"),
                coca: products.find(p => p.code === "P-002"),
                arroz: products.find(p => p.name === "Arroz 1kg"),
                pendingLen: pendingImportRows.length,
                previewDisplay: document.getElementById("previewCard").style.display,
                msg: document.getElementById("importMsg").textContent,
                reqs: window.__fetchLog
            };
        })()""")
        # Pan summed stock & updated cost/price
        self.assertEqual(applied["pan"]["stockInit"], 12.5)
        self.assertEqual(applied["pan"]["cost"], 1300)
        self.assertEqual(applied["pan"]["price"], 2500)
        # Coca matched by case-insensitive name, summed stock, kept existing cost/price when import is 0
        self.assertEqual(applied["coca"]["stockInit"], 13)
        self.assertEqual(applied["coca"]["cost"], 900)
        self.assertEqual(applied["coca"]["price"], 1500)
        # Arroz added as new n+1 (P-009)
        self.assertEqual(applied["arroz"]["code"], "P-009")
        self.assertEqual(applied["arroz"]["stockInit"], 8)
        self.assertEqual(applied["pendingLen"], 0)
        self.assertEqual(applied["previewDisplay"], "none")
        self.assertIn("2 producto(s) sumado(s) y 1 nuevo(s) agregado(s)", applied["msg"])
        # 2 PUT updates + 1 POST append
        self.assertEqual([r["method"] for r in applied["reqs"]], ["PUT", "PUT", "POST"])

    def test_clear_pending_and_export_pending_xlsx(self):
        out = self.js("""(() => {
            pendingImportRows = [{ codigo: "", nombre: "Sal", categoria: "Almacén", unidad: "u", costo_unit: 500, precio_venta: 900, cantidad_compra: 4 }];
            renderPendingImport();
            window.__xlsxLog = [];
            exportPendingToXLSX();
            const file = window.__xlsxLog.find(x => x.op === "writeFile").filename;
            clearPendingImport();
            return {
                file,
                pendingLen: pendingImportRows.length,
                display: document.getElementById("previewCard").style.display
            };
        })()""")
        self.assertRegex(out["file"], r"^compra_stock_\d{4}-\d{2}-\d{2}\.xlsx$")
        self.assertEqual(out["pendingLen"], 0)
        self.assertEqual(out["display"], "none")

    # ------------------------------------------------------------------
    # 7. GOOGLE SHEETS WIZARD, OAUTH & SYNC
    # ------------------------------------------------------------------
    def test_sheets_config_authorize_sync_and_duplicate_repair(self):
        # Save config extracts sheetId from full URL and defaults tab names
        self.js("""
            document.getElementById("gsClientId").value = "12345.apps.googleusercontent.com";
            document.getElementById("gsSheetUrl").value = "https://docs.google.com/spreadsheets/d/ABC_DEF-99/edit#gid=0";
            document.getElementById("gsInvTab").value = "";
            document.getElementById("gsSalesTab").value = "";
            saveSheetsConfig();
        """)
        cfg_state = self.js("""({
            cfg: JSON.parse(localStorage.getItem("pos_negocio_gs_cfg_v3")),
            badge: document.getElementById("connText").textContent.trim()
        })""")
        self.assertEqual(cfg_state["cfg"]["sheetId"], "ABC_DEF-99")
        self.assertEqual(cfg_state["cfg"]["invTab"], "Inventario y Buscador")
        self.assertEqual(cfg_state["cfg"]["salesTab"], "Registro de Ventas")
        self.assertEqual(cfg_state["badge"], "Configurado (clic para autorizar)")

        # Calling syncFromSheets without token shows error
        self.js("syncFromSheets();")
        self.assertIn("Autorizar con Google", self.js('document.getElementById("sheetsMsg").textContent'))

        # Authorize triggers sync, infers "kg" for "pan", repairs dup IDs & PUTs column A, reverses sales
        sync_res = self.js("""(async () => {
            window.__fetchLog = [];
            window.__fetchHandler = async (req) => {
                if (req.method === "GET" && req.url.includes("Inventario")) {
                    return {
                        ok: true,
                        json: {
                            values: [
                                ["P-001", "Pan casero", "Panadería", "2.000", "5", "", "", "", "", "1.100", ""],
                                ["P-001", "Gaseosa", "Bebidas", "1.500", "8", "", "", "", "", "900", "u"],
                                ["P-004", "", "Ignorar", "100", "1"]
                            ]
                        }
                    };
                }
                if (req.method === "GET" && req.url.includes("Registro")) {
                    return {
                        ok: true,
                        json: {
                            values: [
                                ["25/12/2026", "P-001", "Pan casero", "2000", "1", "2000", "Efectivo", "Vendido", "primera"],
                                ["26/12/2026", "P-005", "Gaseosa", "1500", "2", "3000", "Débito", "Vendido", "segunda"]
                            ]
                        }
                    };
                }
                return { ok: true, json: {} };
            };
            authorizeGoogle();
            await new Promise(r => setTimeout(r, 100));
            return {
                badge: document.getElementById("connText").textContent.trim(),
                badgeCls: document.getElementById("connBadge").className,
                products,
                sales,
                notice: document.getElementById("invNotice").textContent,
                msg: document.getElementById("sheetsMsg").textContent,
                putReqs: window.__fetchLog.filter(r => r.method === "PUT")
            };
        })()""")
        self.assertEqual(sync_res["badge"], "Conectado a Google Sheets")
        self.assertIn("conn-on", sync_res["badgeCls"])
        # Blank-name row filtered out
        self.assertEqual(len(sync_res["products"]), 2)
        # "Pan casero" auto-inferred as kg and AR thousands parsed correctly
        self.assertEqual(sync_res["products"][0]["unit"], "kg")
        self.assertEqual(sync_res["products"][0]["price"], 2000)
        self.assertEqual(sync_res["products"][0]["cost"], 1100)
        # Duplicate P-001 moved to P-002 (n+1) and PUT back to A6
        self.assertEqual(sync_res["products"][1]["code"], "P-002")
        self.assertEqual(len(sync_res["putReqs"]), 1)
        self.assertIn("A6", sync_res["putReqs"][0]["url"])
        self.assertEqual(sync_res["putReqs"][0]["body"]["values"], [["P-002"]])
        self.assertIn("1 ID(s) duplicado(s)", sync_res["notice"])
        # Sales reversed (newest first) and synced=true
        self.assertEqual(sync_res["sales"][0]["note"], "segunda")
        self.assertTrue(sync_res["sales"][0]["synced"])

        # Disconnect clears token but preserves local data
        self.js("disconnectGoogle();")
        disc = self.js("""({
            token: accessToken,
            productsLen: products.length,
            badge: document.getElementById("connText").textContent.trim()
        })""")
        self.assertIsNone(disc["token"])
        self.assertEqual(disc["productsLen"], 2)
        self.assertEqual(disc["badge"], "Configurado (clic para autorizar)")

        # OAuth error callback handled cleanly
        err_msg = self.js("""(() => {
            window.__gsiConfig.mode = "error";
            window.__gsiConfig.error = "popup_closed_by_user";
            authorizeGoogle();
            window.__gsiConfig.mode = "success";
            return document.getElementById("sheetsMsg").textContent;
        })()""")
        self.assertIn("popup_closed_by_user", err_msg)

    def test_auth_session_persists_across_reload_and_handles_expiry_and_401(self):
        cfg = {
            "clientId": "cid-persist.apps.googleusercontent.com",
            "sheetId": "SHEET-PERSIST",
            "invTab": "Inventario y Buscador",
            "salesTab": "Registro de Ventas",
        }
        # Authorize and verify token + metadata stored in localStorage
        self.reload_clean({"pos_negocio_gs_cfg_v3": cfg})
        self.js("""(async () => {
            window.__gsiCalls = [];
            window.__gsiConfig.token = "tok-persisted-1";
            window.__gsiConfig.expires_in = 3600;
            window.__fetchHandler = async () => ({ ok: true, json: { values: [] } });
            authorizeGoogle();
            await new Promise(r => setTimeout(r, 100));
        })()""")
        auth = self.js('JSON.parse(localStorage.getItem("pos_negocio_gs_auth_v1"))')
        self.assertEqual(self.js("window.__gsiCalls[0].prompt"), "consent")
        self.assertEqual(auth["accessToken"], "tok-persisted-1")
        self.assertEqual(auth["clientId"], cfg["clientId"])
        self.assertTrue(auth["authorized"])
        self.assertGreater(auth["expiresAt"], 0)
        self.assertGreater(auth["lastSyncAt"], 0)

        # Reload page WITHOUT clearing localStorage: token & connected badge restore automatically
        self.chrome.navigate_and_wait(f"{self.base_url}/index.html")
        self.chrome.eval_js("window.__installTestHooks()")
        restored = self.js("""({
            token: accessToken,
            badge: document.getElementById("connText").textContent.trim(),
            badgeCls: document.getElementById("connBadge").className,
            msg: document.getElementById("sheetsMsg").textContent
        })""")
        self.assertEqual(restored["token"], "tok-persisted-1")
        self.assertEqual(restored["badge"], "Conectado a Google Sheets")
        self.assertIn("conn-on", restored["badgeCls"])
        self.assertIn("restaurada automáticamente", restored["msg"])

        # HTTP 401 clears token but keeps authorized flag for prompt-less renewal
        err_401 = self.js("""(async () => {
            window.__fetchHandler = async () => ({ ok: false, status: 401, text: "Unauthorized" });
            let thrown = "";
            try {
                await sheetsFetch("https://sheets.googleapis.com/v4/test");
            } catch (e) {
                thrown = e.message;
            }
            return {
                thrown,
                token: accessToken,
                badge: document.getElementById("connText").textContent.trim(),
                auth: JSON.parse(localStorage.getItem("pos_negocio_gs_auth_v1"))
            };
        })()""")
        self.assertIn("401", err_401["thrown"])
        self.assertIsNone(err_401["token"])
        self.assertEqual(err_401["badge"], "Configurado (clic para autorizar)")
        self.assertTrue(err_401["auth"]["authorized"])
        self.assertEqual(err_401["auth"]["accessToken"], "")

        # Re-authorizing with authorized=true uses prompt="" (no forced consent)
        self.js("""(async () => {
            window.__gsiCalls = [];
            window.__gsiConfig.token = "tok-renewed-2";
            window.__fetchHandler = async () => ({ ok: true, json: { values: [] } });
            authorizeGoogle();
            await new Promise(r => setTimeout(r, 100));
        })()""")
        self.assertEqual(self.js("window.__gsiCalls[0].prompt"), "")
        self.assertEqual(self.js("accessToken"), "tok-renewed-2")

        # Expired token on reload is not restored, keeps authorized=true
        self.js("""(() => {
            const a = JSON.parse(localStorage.getItem("pos_negocio_gs_auth_v1"));
            a.expiresAt = Date.now() - 5000;
            localStorage.setItem("pos_negocio_gs_auth_v1", JSON.stringify(a));
        })()""")
        self.chrome.navigate_and_wait(f"{self.base_url}/index.html")
        self.chrome.eval_js("window.__installTestHooks()")
        exp_state = self.js("""({
            token: accessToken,
            badge: document.getElementById("connText").textContent.trim(),
            msg: document.getElementById("sheetsMsg").textContent,
            auth: JSON.parse(localStorage.getItem("pos_negocio_gs_auth_v1"))
        })""")
        self.assertIsNone(exp_state["token"])
        self.assertEqual(exp_state["badge"], "Configurado (clic para autorizar)")
        self.assertIn("venció", exp_state["msg"])
        self.assertTrue(exp_state["auth"]["authorized"])

        # Changing clientId invalidates stored auth session
        self.js("""(() => {
            document.getElementById("gsClientId").value = "other-client.apps.googleusercontent.com";
            saveSheetsConfig();
        })()""")
        self.assertIsNone(self.js('localStorage.getItem("pos_negocio_gs_auth_v1")'))

    def test_auth_disconnect_removes_storage_and_consent_required_resets_flag(self):
        cfg = {
            "clientId": "cid-disc.apps.googleusercontent.com",
            "sheetId": "SHEET-DISC",
            "invTab": "Inventario y Buscador",
            "salesTab": "Registro de Ventas",
        }
        self.reload_clean({
            "pos_negocio_gs_cfg_v3": cfg,
            "pos_negocio_gs_auth_v1": {
                "accessToken": "tok-old",
                "expiresAt": 9999999999999,
                "clientId": cfg["clientId"],
                "authorized": True,
                "authorizedAt": 1000
            }
        })
        self.assertEqual(self.js("accessToken"), "tok-old")

        # Disconnect removes auth storage completely
        self.js("disconnectGoogle();")
        self.assertIsNone(self.js("accessToken"))
        self.assertIsNone(self.js('localStorage.getItem("pos_negocio_gs_auth_v1")'))

        # Next authorize uses prompt="consent"
        self.js("""(async () => {
            window.__gsiCalls = [];
            window.__gsiConfig.mode = "success";
            window.__fetchHandler = async () => ({ ok: true, json: { values: [] } });
            authorizeGoogle();
            await new Promise(r => setTimeout(r, 100));
        })()""")
        self.assertEqual(self.js("window.__gsiCalls[0].prompt"), "consent")

        # Simulate expired token + consent_required error => clears authorized flag
        self.js("""(() => {
            clearAuthSession(true);
            window.__gsiConfig.mode = "error";
            window.__gsiConfig.error = "consent_required";
            authorizeGoogle();
            window.__gsiConfig.mode = "success";
        })()""")
        self.assertIsNone(self.js('localStorage.getItem("pos_negocio_gs_auth_v1")'))
        self.assertIn("confirmar permisos nuevamente", self.js('document.getElementById("sheetsMsg").textContent'))

    def test_copy_origin(self):
        self.js("copyOrigin();")
        self.assertEqual(self.js("window.__copiedText"), self.base_url)
        self.assertIn(self.base_url, self.js('document.getElementById("sheetsMsg").textContent'))

    # ------------------------------------------------------------------
    # 8. TAB RESTORE, VERSION UPDATER, IDLE GUARD & CSS HOT RELOAD
    # ------------------------------------------------------------------
    def test_restore_saved_tab_and_ignore_invalid(self):
        self.js("switchTab('inv');")
        self.assertEqual(self.js('sessionStorage.getItem("pos_active_tab_v1")'), "inv")
        self.chrome.navigate_and_wait(f"{self.base_url}/index.html")
        self.chrome.eval_js("window.__installTestHooks()")
        self.assertEqual(self.js('document.querySelector(".view.active").id'), "view-inv")

        # Invalid tab must keep current active view and saved tab intact
        self.js("switchTab('inexistente');")
        self.assertEqual(self.js('document.querySelector(".view.active").id'), "view-inv")
        self.assertEqual(self.js('sessionStorage.getItem("pos_active_tab_v1")'), "inv")

    def test_build_badge_and_parse_hashes_meta(self):
        res = self.js("""({
            badge: document.getElementById("buildVersionBadge").textContent.trim(),
            valid: parseHashesMeta("html=aaa,css=bbb,js=ccc"),
            partial: parseHashesMeta("html=aaa,css=bbb"),
            empty: parseHashesMeta("")
        })""")
        self.assertEqual(res["badge"], "v dev")
        self.assertEqual(res["valid"], {"html": "aaa", "css": "bbb", "js": "ccc"})
        self.assertIsNone(res["partial"])
        self.assertIsNone(res["empty"])

    def test_is_app_idle_guards(self):
        self.reload_clean({"pos_negocio_products_v3": SAMPLE_PRODUCTS})
        res = self.js("""(() => {
            lastActivityAt = Date.now() - UPDATE_CFG.idleTimeoutMs - 500;
            const idleClean = isAppIdle();

            beginBusy();
            const busyBlocked = isAppIdle();
            endBusy();

            setOAuthInProgress(true);
            const oauthBlocked = isAppIdle();
            setOAuthInProgress(false);

            addToCart("P-002");
            const cartBlocked = isAppIdle();
            clearCart();

            document.getElementById("saleNote").value = "pendiente";
            const noteBlocked = isAppIdle();
            document.getElementById("saleNote").value = "";

            toggleAddProdForm();
            const formBlocked = isAppIdle();
            toggleAddProdForm();

            pendingImportRows = [{ nombre: "X" }];
            const importBlocked = isAppIdle();
            pendingImportRows = [];

            lastActivityAt = Date.now();
            const activeBlocked = isAppIdle();

            return { idleClean, busyBlocked, oauthBlocked, cartBlocked, noteBlocked, formBlocked, importBlocked, activeBlocked };
        })()""")
        self.assertTrue(res["idleClean"])
        for k in ("busyBlocked", "oauthBlocked", "cartBlocked", "noteBlocked", "formBlocked", "importBlocked", "activeBlocked"):
            self.assertFalse(res[k], f"{k} debería impedir auto-reload")

    def test_reload_guard_and_update_banner(self):
        res = self.js("""(() => {
            sessionStorage.removeItem(UPDATE_CFG.reloadGuardKey);
            const c0 = canAutoReloadVersion("9-abc1234");
            recordAutoReloadAttempt("9-abc1234");
            const c1 = canAutoReloadVersion("9-abc1234");
            recordAutoReloadAttempt("9-abc1234");
            const c2 = canAutoReloadVersion("9-abc1234");
            const otherVer = canAutoReloadVersion("10-def5678");

            setUpdateBanner("Actualizando...", { variant: "warn", showButton: true, buttonText: "Aplicar" });
            const bannerShown = !document.getElementById("updateBanner").hidden;
            const bannerCls = document.getElementById("updateBanner").className;
            const btnText = document.getElementById("updateBannerApplyBtn").textContent;
            hideUpdateBanner();
            const bannerHidden = document.getElementById("updateBanner").hidden;

            return { c0, c1, c2, otherVer, bannerShown, bannerCls, btnText, bannerHidden };
        })()""")
        self.assertTrue(res["c0"])
        self.assertTrue(res["c1"])
        self.assertFalse(res["c2"])
        self.assertTrue(res["otherVer"])
        self.assertTrue(res["bannerShown"])
        self.assertIn("is-warn", res["bannerCls"])
        self.assertEqual(res["btnText"], "Aplicar")
        self.assertTrue(res["bannerHidden"])

    def test_hot_reload_stylesheet_updates_version_and_meta(self):
        res = self.js("""(async () => {
            await hotReloadStylesheet("42-deadbee", { html: "h1", css: "c2", js: "j1" });
            return {
                href: document.getElementById("app-styles").getAttribute("href"),
                badge: document.getElementById("buildVersionBadge").textContent.trim(),
                verMeta: document.querySelector('meta[name="app-build-version"]').getAttribute("content"),
                hashMeta: document.querySelector('meta[name="app-build-hashes"]').getAttribute("content")
            };
        })()""")
        self.assertIn("styles.css?v=42-deadbee", res["href"])
        self.assertEqual(res["badge"], "v 42-deadbee")
        self.assertEqual(res["verMeta"], "42-deadbee")
        self.assertEqual(res["hashMeta"], "html=h1,css=c2,js=j1")

    def test_version_worker_diff_assets_logic(self):
        res = self.js("""(async () => {
            const resp = await window.__origFetch("./version-worker.js");
            const code = await resp.text();
            const fn = new Function(code + "\\nreturn { diffAssets, hasValidHashes };");
            const mod = fn();
            return {
                cssOnly: mod.diffAssets({ html: "a", css: "b", js: "c" }, { html: "a", css: "b2", js: "c" }),
                jsChanged: mod.diffAssets({ html: "a", css: "b", js: "c" }, { html: "a", css: "b2", js: "c2" }),
                missingHashes: mod.diffAssets(null, { html: "a", css: "b", js: "c" })
            };
        })()""")
        self.assertTrue(res["cssOnly"]["cssOnly"])
        self.assertFalse(res["jsChanged"]["cssOnly"])
        self.assertTrue(res["jsChanged"]["changed"]["js"])
        self.assertFalse(res["missingHashes"]["cssOnly"])


if __name__ == "__main__":
    unittest.main()
