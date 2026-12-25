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
