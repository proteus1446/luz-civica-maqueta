# Datos de Luz Cívica

Toda la base vive aquí, en GitHub: gratis, con historial de cada cambio y sin depender de nadie.

```
datos/excel/   ← los Excel originales (SINIM, Contraloría, alcaldes). Tú solo tocas esta carpeta.
datos/base/    ← la base de datos en CSV, con el mismo esquema que Supabase (se genera sola)
datos/web/     ← JSON livianos para la página (se genera, no se guarda en GitHub)
```

## Cómo actualizar los datos

1. Entra al repositorio en github.com → carpeta `datos/excel` → **Add file → Upload files**.
2. Sube el Excel nuevo con **el mismo nombre** que el que reemplaza (ej. `4-SALUD.xlsx`) y pulsa **Commit changes**.
3. GitHub ejecuta solo la acción **Actualizar datos** (pestaña *Actions*): convierte los Excel y guarda `datos/base/` actualizado. Tarda 1–2 minutos.

Si algo sale mal, el historial de GitHub permite volver a la versión anterior.

### Formato que espera cada Excel SINIM

- Una fila por comuna y año. Primera columna = código de comuna (ej. `13120` o `1101`), segunda = nombre.
- Una columna `Año` (o `AÑO`).
- Cada indicador en una columna con su código y unidad, en cualquiera de los dos formatos de SINIM:
  `ICAR003 (KMS) Distancia ...` o `Grado del Alcalde(N°  )MGRADALC`.
- Textos de estado reconocidos: `No Recepcionado`, `No Aplica`, `Sin Servicio`, `Sin dato oficial`, `Descontinuado`.

### Agregar un tema nuevo

Copia el Excel en `datos/excel/` y agrega una línea en `FUENTES_SINIM` dentro de
`scripts/pipeline/cargar_excel.py`. Si el formato es distinto (como Contraloría o alcaldes),
se agrega una función de carga propia.

## Correrlo en tu computador

```bash
pip install pandas openpyxl
python3 scripts/pipeline/cargar_excel.py
```

## Qué hay en `datos/base/`

| Archivo | Contenido |
|---|---|
| `geo_region.csv`, `geo_provincia.csv`, `geo_comuna.csv` | División territorial (16 regiones, 345 comunas) |
| `dim_tema.csv` | Temas (ids iguales a Supabase) |
| `dim_indicador.csv` | ~490 indicadores: código, nombre, tema, unidad, tipo. Los ids se mantienen entre cargas |
| `dim_estado_valor.csv` | OK, No recepcionado, No aplica, Sin servicio, Sin dato oficial, Descontinuado |
| `lote_importacion.csv` | De qué Excel salió cada dato |
| `hechos/<tema>.csv.gz` | Los valores: comuna × indicador × año (≈3 millones) |
| `alcaldes_remuneracion.csv` | Alcalde por comuna y año, con remuneraciones |

## Qué hay en `datos/web/` (para la página)

- `catalogo.json`: temas, indicadores, regiones, comunas y años.
- `comunas/<codigo>.json`: todos los indicadores de una comuna (≈70 KB, ≈15 KB comprimido). Para el panel comunal.
- `indicadores/<codigo>.json`: un indicador en las 345 comunas. Para rankings, mapas y comparaciones.

Cada serie `v` es una lista alineada con `anios`. Si algún año no tiene dato, `e` dice por qué
(1 = OK, 2 = No recepcionado, 3 = No aplica, 4 = Sin servicio, 5 = Sin dato oficial, 6 = Descontinuado).

## Remuneraciones (proceso aparte)

Las remuneraciones salen del CSV nacional de Transparencia (`TA_PersonalMunicipal_*.csv`, ~12 GB, 31 millones
de pagos). Es demasiado grande para GitHub, así que **esta parte no se actualiza sola**: se corre una vez
al año en tu computador y se suben los resultados.

```bash
python3 -m venv .venv && source .venv/bin/activate
pip install -r scripts/remuneraciones/requirements.txt
python scripts/remuneraciones/preparar_entrega.py \
  --fuente "/ruta/TA_PersonalMunicipal_2008_2025_NUEVO_LIMPIO.csv" \
  --salida "salida/entrega_2026" --desde 2017 --hasta 2026 --casos-desde 2015 \
  --web "."
```

Eso actualiza `data/data_distribucion_registros.js` y `data/data_remuneraciones.js` (lo que usa
`remuneraciones.html`). Después sube esos archivos y los CSV de `salida/` comprimidos a
`datos/base/remuneraciones/`. Detalle completo en `docs/INSTRUCCIONES_TECNICO.md`.

| Archivo en `datos/base/remuneraciones/` | Una fila es |
|---|---|
| `rem_organismos.csv.gz` | Un municipio (código MU) |
| `rem_distribuciones.csv.gz` | Comuna/año/área/vínculo: conteo, suma y percentiles |
| `rem_mensual.csv.gz` | Comuna/año/mes |
| `rem_histogramas.csv.gz` | Un tramo de montos de cada distribución |
| `rem_casos_puntuales.csv.gz` | Los 5 mayores pagos de 1–2 meses por comuna/año |
| `manifiesto.json` | Método, conteos y hashes de la entrega |

`supabase/remuneraciones.sql` crea estas tablas en Supabase si algún día se quieren cargar allí (opcional).
