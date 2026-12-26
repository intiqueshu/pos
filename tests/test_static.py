"""Static integrity checks for the POS GitHub Pages repository."""

import json
import os
import re
import unittest
from collections import Counter
from html.parser import HTMLParser

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
INDEX_PATH = os.path.join(REPO_ROOT, "index.html")
APP_JS_PATH = os.path.join(REPO_ROOT, "app.js")
STYLES_CSS_PATH = os.path.join(REPO_ROOT, "styles.css")
WORKER_JS_PATH = os.path.join(REPO_ROOT, "version-worker.js")
VERSION_JSON_PATH = os.path.join(REPO_ROOT, "version.json")


class _DOMInspector(HTMLParser):
    def __init__(self):
        super().__init__()
        self.ids = []
        self.inline_handlers = []
        self.scripts = []
        self.meta_names = set()
        self.links = []
        self._in_script = False
        self._current_script = []
        self._current_script_attrs = {}

    def handle_starttag(self, tag, attrs):
        attr_map = dict(attrs)
        if "id" in attr_map:
            self.ids.append(attr_map["id"])
        if tag == "meta" and "name" in attr_map:
            self.meta_names.add(attr_map["name"])
        if tag == "link":
            self.links.append(attr_map)
        for name, value in attrs:
            if name in ("onclick", "onchange", "oninput") and value:
                self.inline_handlers.append((tag, name, value))
        if tag == "script":
            self._in_script = True
            self._current_script = []
            self._current_script_attrs = attr_map

    def handle_data(self, data):
        if self._in_script:
            self._current_script.append(data)

    def handle_endtag(self, tag):
        if tag == "script" and self._in_script:
            self.scripts.append((self._current_script_attrs, "".join(self._current_script)))
            self._in_script = False
            self._current_script = []
            self._current_script_attrs = {}


class StaticIntegrityTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        with open(INDEX_PATH, "r", encoding="utf-8") as f:
            cls.html = f.read()
        with open(APP_JS_PATH, "r", encoding="utf-8") as f:
            cls.app_js = f.read()
        with open(STYLES_CSS_PATH, "r", encoding="utf-8") as f:
            cls.styles_css = f.read()
        with open(WORKER_JS_PATH, "r", encoding="utf-8") as f:
            cls.worker_js = f.read()
        cls.inspector = _DOMInspector()
        cls.inspector.feed(cls.html)
        cls.inline_js = "\n".join(
            code for attrs, code in cls.inspector.scripts if "src" not in attrs
        )
        cls.combined_js = cls.inline_js + "\n" + cls.app_js

    def test_required_repo_files_exist(self):
        required = [
            "index.html",
            "app.js",
            "styles.css",
            "version-worker.js",
            "version.json",
            ".nojekyll",
            "README.md",
            os.path.join(".github", "workflows", "deploy-pages.yml"),
            os.path.join(".github", "workflows", "tests.yml"),
            os.path.join(".githooks", "pre-commit"),
        ]
        for rel in required:
            full = os.path.join(REPO_ROOT, rel)
            self.assertTrue(os.path.isfile(full), f"Falta archivo requerido: {rel}")

    def test_version_json_schema(self):
        with open(VERSION_JSON_PATH, "r", encoding="utf-8") as f:
            data = json.load(f)
        self.assertIn("version", data)
        self.assertIn("files", data)
        for key in ("html", "css", "js"):
            self.assertIn(key, data["files"], f"version.json debe incluir files.{key}")

    def test_html_document_structure_and_asset_stamping_hooks(self):
        stripped = self.html.lstrip()
        self.assertTrue(stripped.lower().startswith("<!doctype html>"))
        self.assertIn("<html", self.html.lower())
        self.assertIn("</html>", self.html.lower())
        self.assertIn("<head>", self.html.lower())
        self.assertIn("</head>", self.html.lower())
        self.assertIn("<body>", self.html.lower())
        self.assertIn("</body>", self.html.lower())
        self.assertEqual(
            self.html.count("<script"),
            self.html.count("</script>"),
            "Etiquetas <script> desbalanceadas",
        )
        # Ensure CI stamping meta tags and versioned asset links stay intact
        self.assertIn("app-build-version", self.inspector.meta_names)
        self.assertIn("app-build-hashes", self.inspector.meta_names)
        self.assertTrue(
            any(l.get("id") == "app-styles" and "./styles.css" in l.get("href", "") for l in self.inspector.links),
            "Falta <link id='app-styles' href='./styles.css...'>",
        )
        self.assertTrue(
            any("./app.js" in attrs.get("src", "") for attrs, _ in self.inspector.scripts),
            "Falta <script src='./app.js...'>",
        )

    def test_no_duplicate_static_dom_ids(self):
        counts = Counter(self.inspector.ids)
        dups = {k: v for k, v in counts.items() if v > 1}
        self.assertEqual(dups, {}, f"IDs HTML duplicados encontrados: {dups}")

    def test_get_element_by_id_targets_exist(self):
        referenced_ids = set(re.findall(r'getElementById\("([A-Za-z0-9_-]+)"\)', self.combined_js))
        existing_ids = set(self.inspector.ids)
        # Hot-reload dynamically creates #app-styles-next
        allowed_dynamic = {"app-styles-next"}
        missing = sorted(referenced_ids - existing_ids - allowed_dynamic)
        self.assertEqual(missing, [], f"getElementById apunta a IDs inexistentes: {missing}")

    def test_inline_event_handlers_reference_defined_functions(self):
        defined_fns = set(re.findall(r"\bfunction\s+([A-Za-z_$][A-Za-z0-9_$]*)\s*\(", self.combined_js))
        all_handlers = list(self.inspector.inline_handlers)
        for match in re.finditer(r'on(?:click|change|input)="([^"]+)"', self.combined_js):
            all_handlers.append(("dynamic", "inline", match.group(1)))

        allowed_builtins = {"document", "window", "pendingImportRows", "navigator", "Number"}
        missing = []
        for tag, attr, expr in all_handlers:
            for call in re.finditer(r"(?<![.\w])([A-Za-z_$][A-Za-z0-9_$]*)\s*\(", expr):
                fn = call.group(1)
                if fn in allowed_builtins:
                    continue
                if fn not in defined_fns:
                    missing.append(f"{tag}[{attr}]: {fn}")
        self.assertEqual(missing, [], f"Handlers llaman a funciones no definidas: {missing}")

    def test_local_storage_keys_present(self):
        expected_keys = [
            "pos_negocio_products_v3",
            "pos_negocio_sales_v3",
            "pos_negocio_gs_cfg_v3",
            "pos_negocio_gs_auth_v1",
            "pos_negocio_llm_cfg_v1",
        ]
        for key in expected_keys:
            self.assertIn(key, self.combined_js, f"Falta clave de localStorage: {key}")

    def test_no_hardcoded_api_keys(self):
        patterns = [
            (r"AIza[0-9A-Za-z\-_]{30,}", "Posible API Key de Google/Gemini hardcodeada"),
            (r"sk-[A-Za-z0-9]{20,}", "Posible API Key de OpenAI hardcodeada"),
            (r"-----BEGIN [A-Z ]+PRIVATE KEY-----", "Posible clave privada hardcodeada"),
        ]
        sources = {
            "index.html": self.html,
            "app.js": self.app_js,
            "styles.css": self.styles_css,
            "version-worker.js": self.worker_js,
        }
        for name, content in sources.items():
            for pat, desc in patterns:
                self.assertIsNone(re.search(pat, content), f"{desc} en {name}")

    def test_github_pages_deploy_requires_tests(self):
        deploy_path = os.path.join(REPO_ROOT, ".github", "workflows", "deploy-pages.yml")
        with open(deploy_path, "r", encoding="utf-8") as f:
            content = f.read()
        self.assertIn("run_tests.py", content, "deploy-pages.yml debe ejecutar tests/run_tests.py")
        self.assertIn("needs: test", content, "El job deploy debe depender del job test")

    def test_pre_commit_hook_uses_lf_and_runs_suite(self):
        hook_path = os.path.join(REPO_ROOT, ".githooks", "pre-commit")
        with open(hook_path, "rb") as f:
            raw = f.read()
        self.assertNotIn(b"\r\n", raw, ".githooks/pre-commit debe usar finales de línea LF")
        text = raw.decode("utf-8")
        self.assertTrue(text.startswith("#!/bin/sh"), "El hook debe comenzar con #!/bin/sh")
        self.assertIn("tests/run_tests.py", text, "El hook debe ejecutar tests/run_tests.py")


if __name__ == "__main__":
    unittest.main()
