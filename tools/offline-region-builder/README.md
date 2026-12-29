# Generador de Paquetes Regionales Offline (Aureon Drive)

Herramienta independiente fuera del módulo Android (`tools/offline-region-builder/`) para generar y publicar paquetes regionales compatibles **byte a byte** con el launcher (`personal`):

- `<regionId>.pmtiles`: mapa vectorial 2D liviano (recortado con la CLI oficial `pmtiles extract`).
- `<regionId>.aroute`: grafo vial binario contraído v2 (`"AROUTE01"`, Big-Endian, tabla de geometría ZigZag/LEB128) para ruteo offline A\* bidireccional.
- `catalog.json`: índice versionado (`schemaVersion = 1`) con tamaños y hashes `SHA-256`.

---

## 1. Generar una región en PC

### Requisitos
1. **Python 3.9+**
2. Para archivos `.osm.pbf` de Geofabrik:
   ```bash
   pip install -r tools/offline-region-builder/requirements.txt
   ```
3. CLI oficial `pmtiles` en el `PATH` ([go-pmtiles releases](https://github.com/protomaps/go-pmtiles/releases)).

### Ejemplo (`cl-araucania` o `cl-biobio`)
El archivo `regions_config.json` incluye las **16 regiones oficiales de Chile** (de norte a sur) más el paquete **`cl-completo`** (`isCountryPack: true`), además de 5 ejemplos opcionales de Latinoamérica (`enabled: false`).
```bash
python tools/offline-region-builder/build_region_pack.py \
  --region cl-araucania \
  --pmtiles-source /ruta/al/chile.pmtiles \
  --osm-input /ruta/al/chile-latest.osm.pbf \
  --base-url https://tu-dominio-publico.example/offline \
  --out-dir /ruta/temporal/dist \
  --merge-existing-catalog
```

*(Para pruebas rápidas solo de `.aroute` usando un `.osm` XML local, agrega `--skip-pmtiles`.)*

---

## 2. Publicar gratis: GitHub Releases vs. Cloudflare R2

Copia `tools/offline-region-builder/github-actions-template.yml` a `.github/workflows/build-offline-maps.yml` y ejecútalo desde la pestaña **Actions → Build Offline Regional Maps → Run workflow**.

- **GitHub Releases (`publish_target: github-releases`):**
  - Gratis, sin configurar cuentas externas.
  - Publica los archivos en `https://github.com/<usuario>/<repo>/releases/download/<release_tag>/catalog.json`.
- **Cloudflare R2 (`publish_target: cloudflare-r2`):**
  - Capa gratuita de `10 GB` sin cobro por tráfico de salida (*egress*).
  - **Importante:** configura por separado los *secrets* del repositorio:
    - `R2_ENDPOINT`: endpoint S3 privado usado por `aws s3 sync` (subida).
    - `R2_PUBLIC_BASE_URL`: dominio público HTTPS usado en `catalog.json` (descarga desde la app).
    - `R2_BUCKET`, `R2_ACCESS_KEY_ID`, `R2_SECRET_ACCESS_KEY`.

---

## 3. Agregar nuevos países o regiones

Edita únicamente `tools/offline-region-builder/regions_config.json` añadiendo un objeto con:
- `id`: minúsculas, dígitos, `-` o `_` (`^[a-z0-9][a-z0-9_-]{1,47}$`).
- `countryCode`, `countryName`, `name`, `enabled`.
- `osmSourceUrl`: URL HTTPS del `.osm.pbf` correspondiente (ej. Geofabrik).
- `bbox`: `minLat`, `maxLat`, `minLon`, `maxLon`.

No es necesario recompilar el launcher.

---

## 4. Conectar `catalog.json` en Aureon Drive

Una vez publicado `catalog.json` en una URL pública `https://`, actualiza la constante **`DEFAULT_CATALOG_URL`** en:

`app/src/personal/java/com/aureondrive/launcher/core/navigation/MapLibreOfflineCatalogPolicy.kt`

---

## 5. Cobertura mundial de respaldo

Cualquier ciudad o zona fuera de `catalog.json` sigue disponible en todo el mundo mediante la opción **"Zona alrededor"** (`OfflineManager` nativo en el launcher).
