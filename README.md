# POS & Stock — GitHub Pages

Aplicación web estática de punto de venta, inventario y registro de ventas conectada a Google Sheets (OAuth 2.0) con persistencia en `localStorage`.

## Despliegue rápido en GitHub Pages

1. Creá un repositorio nuevo en GitHub (por ejemplo `pos-negocio`).
2. Subí el contenido de este ZIP a la rama `main` (incluyendo `index.html`, `.nojekyll` y `.github/workflows/deploy-pages.yml`).
3. En GitHub: **Settings → Pages → Build and deployment → Source** elegí **GitHub Actions**.
4. Esperá a que termine el workflow y entrá a `https://<tu-usuario>.github.io/<tu-repo>/`.

## Conectar Google Sheets

1. Importá `control_negocio_google_sheets.xlsx` en Google Drive y abrilo como Google Sheet.
2. En Google Cloud Console habilitá **Google Sheets API** y creá un **OAuth 2.0 Client ID (Web application)**.
3. En la pestaña **Conectar Google Sheets** de la app, usá el botón **Copiar origen** para pegarlo en *Authorized JavaScript origins* de Google Cloud.
4. Pegá tu **Client ID** y la **URL de tu Google Sheet**, guardá y autorizá.

## Tests (local, pre-commit y GitHub Actions)

La batería de tests (`tests/`) usa solo librería estándar de Python 3 + Chrome headless (sin `npm` ni `pip`). Verifica integridad estática (`index.html`, IDs, handlers, sin API keys hardcodeadas) y flujos E2E reales (helpers, IDs `n+1`, reparación de duplicados, POS/carrito decimal, ventas/anulación, inventario, exportaciones CSV/XLSX, IA/LLM, importación Excel y sincronización con Google Sheets simulada).

- Correr manualmente: `python3 tests/run_tests.py` (en Windows: `py tests/run_tests.py`).
- Activar el hook pre-commit en un clon nuevo: `git config core.hooksPath .githooks`.
- En GitHub Actions: `.github/workflows/tests.yml` corre en cada `push`/`pull_request`, y `.github/workflows/deploy-pages.yml` bloquea el despliegue si los tests fallan.
