#!/usr/bin/env python3
"""
Luz Cívica — carga de datos desde Excel (SINIM, Contraloría, alcaldes).

Lee los Excel de datos/excel/, los normaliza al esquema estrella de Luz Cívica
(geo_*, dim_*, hecho_comuna_indicador) y genera:

  datos/base/     -> la "base de datos" en CSV (se guarda en GitHub, con historial)
  datos/web/      -> JSON livianos para la página (uno por comuna y uno por indicador)

Uso:
  python3 scripts/pipeline/cargar_excel.py            # base + web
  python3 scripts/pipeline/cargar_excel.py --solo-base

Para agregar un tema nuevo: copia el Excel en datos/excel/ y agrega una línea en
FUENTES_SINIM (o una función propia si el formato es distinto).
"""
from __future__ import annotations

import argparse
import csv
import gzip
import io
import json
import re
import sys
import unicodedata
import uuid
from collections import Counter
from pathlib import Path

import pandas as pd

RAIZ = Path(__file__).resolve().parents[2]
EXCEL = RAIZ / "datos" / "excel"
BASE = RAIZ / "datos" / "base"
WEB = RAIZ / "datos" / "web"

# Espacio de nombres para UUID deterministas (mismo código => mismo id siempre).
NS = uuid.UUID("6f1c2b1e-4c1a-4d8e-9b55-7a0c4c1e1a01")

# ----------------------------------------------------------------------------
# Catálogos fijos
# ----------------------------------------------------------------------------
# Excel SINIM con formato "una fila por comuna y año, una columna por indicador".
# archivo -> (slug del tema, nombre del tema)
FUENTES_SINIM = {
    "1-Administracion_finanzas.xlsx": ("administracion_finanzas", "Administracion y Finanzas"),
    "2-Recursos_H.xlsx": ("recursos_humanos", "Recursos Humanos"),
    "3-Educacion.xlsx": ("educacion", "Educacion"),
    "4-SALUD.xlsx": ("salud", "Salud"),
    "5-Social_y_comunitaria.xlsx": ("social_comunitaria", "Social y comunitaria"),
    "6-Desarrollo_gestion_territorial.xlsx": ("desarrollo_gestion_territorial", "Desarrollo gestion territorial"),
    "7-caracterizacion_comunal.xlsx": ("caracterizacion_comunal", "Caracterizacion comunal"),
    "8-Genero.xlsx": ("genero", "Genero"),
    "9-Cementerio.xlsx": ("cementerio", "Cementerio"),
}
FUENTE_CONTRALORIA = "contraloria_.xlsx"
FUENTE_ALCALDES = "Panel_unificado_alcalde_remuneracion.xlsx"

# Ids ya usados en Supabase, para que la base nueva sea compatible con la actual.
TEMA_IDS_SUPABASE = {
    "recursos_humanos": "4aeb1966-a93b-4c4e-8f0e-59e7924bfedb",
    "social_comunitaria": "4d6d57ef-78ef-4213-92d0-91eedf0b90fb",
    "genero": "604f2035-a080-4eea-8762-763d07c08d9c",
    "cementerio": "bef48641-4e5d-4153-9b73-454fc37b58fc",
    "desarrollo_gestion_territorial": "c0c5a2bc-1031-4c89-ab2c-f9bd26252a74",
    "administracion_finanzas": "c8fefb62-85a7-4c97-b9aa-a48c63409599",
    "educacion": "dc63bbce-e15f-4085-aba3-9616c1dfe10a",
    "salud": "e20ba63f-4d36-447a-b48a-6162f983d4dd",
}

ESTADOS = [
    (1, "OK", "Dato disponible"),
    (2, "NO_RECEPCIONADO", "No recepcionado"),
    (3, "NO_APLICA", "No aplica"),
    (4, "SIN_SERVICIO", "Sin servicio"),
    (5, "SIN_DATO_OFICIAL", "Sin dato oficial"),
    (6, "DESCONTINUADO", "Descontinuado"),
]
TEXTO_A_ESTADO = {
    "no recepcionado": 2,
    "no aplica": 3,
    "sin servicio": 4,
    "sin dato oficial": 5,
    "descontinuado": 6,
}

# Unidad tal como viene en el Excel -> unidad normalizada.
UNIDADES = {
    "N°": "N°", "Nº": "N°", "N": "N°",
    "%": "%",
    "M$": "M$",
    "PERS": "PERS",
    "S-N": "S-N",
    "TEXT": "TEXT",
    "KMS": "KMS", "KMS²": "KMS²", "MTS²": "MTS²",
    "TAS": "TASA", "REG": "N°",
}
UNIDAD_NOMBRE = {
    "N°": "Número", "%": "Porcentaje", "M$": "Miles de pesos", "PERS": "Personas",
    "S-N": "Sí / No", "TEXT": "Texto", "KMS": "Kilómetros", "KMS²": "Kilómetros cuadrados",
    "MTS²": "Metros cuadrados", "TASA": "Tasa",
}


# ----------------------------------------------------------------------------
# Utilidades
# ----------------------------------------------------------------------------
def limpiar(s) -> str:
    return re.sub(r"\s+", " ", str(s)).strip()


def slug(s: str) -> str:
    s = unicodedata.normalize("NFKD", s).encode("ascii", "ignore").decode()
    return re.sub(r"[^a-z0-9]+", "_", s.lower()).strip("_")


def codigo_comuna(v) -> str | None:
    s = re.sub(r"\D", "", str(v).split(".")[0])
    return s.zfill(5) if s else None


def normalizar_unidad(u: str) -> str:
    u = limpiar(u).replace(" ", "")
    return UNIDADES.get(u, u or "N°")


def parsear_encabezado(col: str):
    """Devuelve (codigo, unidad, nombre) desde los dos formatos de SINIM:
       'ICAR003 (KMS) Distancia ...'   y   'Grado del Alcalde(N°  )MGRADALC'."""
    c = limpiar(col)
    m = re.match(r"^([A-Z][A-Za-z0-9_.=]*(?: \d+)?) ?\(([^)]*)\)\s*(.+)$", c)
    if m:
        codigo = m.group(1).replace(" ", "").replace("=", "_")
        return codigo, normalizar_unidad(m.group(2)), limpiar(m.group(3))
    m = re.match(r"^(.*)\(([^()]*)\)\s*([A-Z][A-Za-z0-9_]*)$", c)
    if m:
        return m.group(3), normalizar_unidad(m.group(2)), limpiar(m.group(1))
    return None


def a_numero(s: str):
    try:
        f = float(s.replace(",", ".")) if isinstance(s, str) else float(s)
    except (TypeError, ValueError):
        return None
    if f != f:  # NaN
        return None
    return f


def interpretar(valor, unidad: str):
    """valor crudo -> (id_estado, numero, texto, booleano)."""
    if valor is None or (isinstance(valor, float) and valor != valor):
        return None
    crudo = limpiar(valor)
    if crudo == "" or crudo.lower() == "nan":
        return None
    est = TEXTO_A_ESTADO.get(crudo.lower())
    if est:
        return est, None, None, None
    if unidad == "S-N":
        low = crudo.lower()
        if low in ("si", "sí"):
            return 1, None, None, True
        if low == "no":
            return 1, None, None, False
    n = a_numero(crudo)
    if n is not None and unidad != "TEXT":
        return 1, n, None, None
    return 1, None, crudo, None


def num_json(n):
    if n is None:
        return None
    return int(n) if float(n).is_integer() else round(n, 4)


# ----------------------------------------------------------------------------
# Lectura de fuentes
# ----------------------------------------------------------------------------
class Base:
    def __init__(self):
        self.temas: dict[str, dict] = {}
        self.indicadores: dict[str, dict] = {}   # codigo -> fila dim_indicador
        self.hechos: dict[tuple, dict] = {}       # (comuna, codigo, anio) -> fila
        self.lotes: list[dict] = []
        self.alcaldes: list[dict] = []
        self.avisos: list[str] = []

    def tema(self, slug_, nombre):
        if slug_ not in self.temas:
            tid = TEMA_IDS_SUPABASE.get(slug_) or str(uuid.uuid5(NS, "tema:" + slug_))
            self.temas[slug_] = {"id": tid, "slug": slug_, "nombre": nombre}
        return self.temas[slug_]

    def indicador(self, codigo, nombre, unidad, tema_slug, encabezado, ids_previos):
        if codigo in self.indicadores:
            ind = self.indicadores[codigo]
            if ind["tema"] != tema_slug:
                self.avisos.append(f"Indicador {codigo} aparece en {ind['tema']} y {tema_slug}; se deja en {ind['tema']}")
            return ind
        ind = {
            "id": ids_previos.get(codigo) or str(uuid.uuid5(NS, "indicador:" + codigo)),
            "codigo": codigo,
            "nombre": nombre,
            "unidad": unidad,
            "tema": tema_slug,
            "encabezado_original": encabezado,
            "tipos": Counter(),
        }
        self.indicadores[codigo] = ind
        return ind

    def lote(self, tema_slug, archivo, anios):
        lid = str(uuid.uuid5(NS, f"lote:{archivo}"))
        self.lotes.append({"id": lid, "tema": tema_slug, "archivo_origen": archivo,
                           "anio_desde": min(anios) if anios else None,
                           "anio_hasta": max(anios) if anios else None})
        return lid

    def hecho(self, comuna, ind, anio, valor, lote_id):
        r = interpretar(valor, ind["unidad"])
        if r is None:
            return
        est, n, t, b = r
        if est == 1:
            ind["tipos"]["num" if n is not None else "bool" if b is not None else "txt"] += 1
            if n is not None and not float(n).is_integer():
                ind["tipos"]["dec"] += 1
        self.hechos[(comuna, ind["codigo"], anio)] = {
            "codigo_comuna": comuna, "codigo_indicador": ind["codigo"], "anio": anio,
            "id_estado": est, "valor_numerico": n, "valor_texto": t, "valor_booleano": b,
            "valor_crudo": limpiar(valor), "id_lote": lote_id,
        }


def columna_anio(df):
    for c in reversed(list(df.columns)):
        if limpiar(c).lower() in ("año", "ano", "anio"):
            return c
    raise ValueError("No encontré la columna Año")


def cargar_sinim(base: Base, archivo: str, tema_slug: str, tema_nombre: str, comunas, ids_previos):
    ruta = EXCEL / archivo
    if not ruta.exists():
        base.avisos.append(f"Falta {archivo}, se omite")
        return
    base.tema(tema_slug, tema_nombre)
    df = pd.read_excel(ruta, dtype=str)
    col_cod = df.columns[0]
    col_anio = columna_anio(df)
    ignorar = {col_cod, df.columns[1], col_anio}
    ignorar |= {c for c in df.columns if limpiar(c).lower() in ("region", "región") or str(c).startswith("Unnamed")}

    # Filas válidas: código numérico y año de 4 dígitos (descarta encabezados repetidos).
    df["_comuna"] = df[col_cod].map(codigo_comuna)
    df["_anio"] = pd.to_numeric(df[col_anio], errors="coerce")
    df = df[df["_comuna"].isin(comunas) & df["_anio"].between(1990, 2100)]
    desconocidas = set(df[col_cod].map(codigo_comuna)) - set(comunas)
    if desconocidas:
        base.avisos.append(f"{archivo}: códigos de comuna desconocidos {sorted(desconocidas)[:5]}")
    anios = sorted(int(a) for a in df["_anio"].unique())
    lote_id = base.lote(tema_slug, archivo, anios)

    for col in df.columns:
        if col in ignorar or col in ("_comuna", "_anio"):
            continue
        p = parsear_encabezado(col)
        if not p:
            base.avisos.append(f"{archivo}: no pude leer el encabezado '{col}', se omite")
            continue
        codigo, unidad, nombre = p
        ind = base.indicador(codigo, nombre, unidad, tema_slug, limpiar(col), ids_previos)
        for comuna, anio, valor in zip(df["_comuna"], df["_anio"], df[col]):
            base.hecho(comuna, ind, int(anio), valor, lote_id)


def cargar_contraloria(base: Base, comunas, ids_previos):
    ruta = EXCEL / FUENTE_CONTRALORIA
    if not ruta.exists():
        return
    tema = "contraloria_finanzas"
    base.tema(tema, "Contraloria: finanzas municipales")
    df = pd.read_excel(ruta, dtype=str)
    df["_comuna"] = df["Codigo M"].map(codigo_comuna)
    df["_anio"] = pd.to_numeric(df["Año"], errors="coerce")
    df = df[df["_comuna"].isin(comunas) & df["_anio"].between(1990, 2100)]
    lote_id = base.lote(tema, FUENTE_CONTRALORIA, sorted(int(a) for a in df["_anio"].unique()))
    columnas = {
        "Deficit/super": ("CGR_RESULTADO", "Resultado presupuestario (déficit/superávit)", "M$"),
        "Situacion": ("CGR_SITUACION", "Situación presupuestaria", "TEXT"),
        "Ingreso para fondo comun": ("CGR_FCM", "Ingreso para Fondo Común Municipal", "M$"),
        "Organizaciones Comunitarias": ("CGR_ORGCOM", "Transferencias a organizaciones comunitarias", "M$"),
        "Deuda Flotante": ("CGR_DEUDA_FLOT", "Deuda flotante", "M$"),
        "Deuda Flotante pagado": ("CGR_DEUDA_FLOT_PAG", "Deuda flotante pagada", "M$"),
        "Bencina Vehículos": ("CGR_BENCINA", "Gasto en combustible de vehículos", "M$"),
        "Arriendo Edificios Municipales": ("CGR_ARRIENDO", "Arriendo de edificios municipales", "M$"),
        "Servicios de Aseo": ("CGR_ASEO", "Gasto en servicios de aseo", "M$"),
        "Servicios de Vigilancia": ("CGR_VIGILANCIA", "Gasto en servicios de vigilancia", "M$"),
    }
    for col, (codigo, nombre, unidad) in columnas.items():
        if col not in df.columns:
            base.avisos.append(f"{FUENTE_CONTRALORIA}: falta la columna '{col}'")
            continue
        ind = base.indicador(codigo, nombre, unidad, tema, col, ids_previos)
        for comuna, anio, valor in zip(df["_comuna"], df["_anio"], df[col]):
            base.hecho(comuna, ind, int(anio), valor, lote_id)


def cargar_alcaldes(base: Base, comunas):
    ruta = EXCEL / FUENTE_ALCALDES
    if not ruta.exists():
        return
    df = pd.read_excel(ruta, dtype=str)
    for _, r in df.iterrows():
        comuna = codigo_comuna(r["Codigo_SINIM"])
        if comuna not in comunas:
            base.avisos.append(f"{FUENTE_ALCALDES}: comuna desconocida {r['Codigo_SINIM']}")
            continue
        fila = {"codigo_comuna": comuna, "anio": int(r["año"]),
                "organismo_codigo": limpiar(r["organismo_codigo"]),
                "nombre_completo": limpiar(r["nombre_completo"]),
                "estatus_electoral": limpiar(r["estatus_electoral"])}
        for c in ["meses_como_titular", "ultimo_mes_del_anyo",
                  "mediana_remuneracion_bruta", "maximo_remuneracion_bruta", "minimo_remuneracion_bruta",
                  "mediana_remuneracion_liquida", "maximo_remuneracion_liquida", "minimo_remuneracion_liquida"]:
            fila[c] = num_json(a_numero(r[c]))
        base.alcaldes.append(fila)


# ----------------------------------------------------------------------------
# Escritura
# ----------------------------------------------------------------------------
def tipo_valor(ind) -> str:
    """Tipo dominante. Algunos indicadores numéricos traen textos sueltos
    ('Costo Fijo', 'Entre 1-100'): se guardan en valor_texto sin cambiar el tipo."""
    t = ind["tipos"]
    if ind["unidad"] == "TEXT" or t["txt"] > t["num"] + t["bool"]:
        return "texto"
    if ind["unidad"] == "S-N" and t["bool"] >= t["num"]:
        return "booleano"
    if ind["unidad"] == "%":
        return "porcentaje"
    if "dec" in t:
        return "numerico"
    return "entero" if t["num"] else "numerico"


def escribir_csv(ruta: Path, filas, campos, comprimir=False):
    ruta.parent.mkdir(parents=True, exist_ok=True)
    if comprimir:
        # mtime=0: el .gz sale idéntico si los datos no cambian (sin commits vacíos).
        with open(ruta, "wb") as crudo, gzip.GzipFile(fileobj=crudo, mode="wb", mtime=0, filename="") as gz, \
                io.TextIOWrapper(gz, encoding="utf-8", newline="") as f:
            w = csv.DictWriter(f, fieldnames=campos, extrasaction="ignore")
            w.writeheader()
            w.writerows(filas)
        return
    with open(ruta, "w", encoding="utf-8", newline="") as f:
        w = csv.DictWriter(f, fieldnames=campos, extrasaction="ignore")
        w.writeheader()
        w.writerows(filas)


def leer_geo():
    def leer(nombre):
        with open(BASE / nombre, encoding="utf-8") as f:
            return list(csv.DictReader(f))
    return leer("geo_region.csv"), leer("geo_provincia.csv"), leer("geo_comuna.csv")


def ids_indicadores_previos():
    """Mantiene los ids de dim_indicador entre corridas (y los de Supabase)."""
    ruta = BASE / "dim_indicador.csv"
    if not ruta.exists():
        return {}
    with open(ruta, encoding="utf-8") as f:
        return {r["codigo"]: r["id"] for r in csv.DictReader(f)}


def escribir_base(base: Base):
    escribir_csv(BASE / "dim_tema.csv", sorted(base.temas.values(), key=lambda t: t["slug"]), ["id", "slug", "nombre"])
    escribir_csv(BASE / "dim_estado_valor.csv",
                 [{"id": i, "codigo": c, "etiqueta": e} for i, c, e in ESTADOS], ["id", "codigo", "etiqueta"])
    unidades = sorted({i["unidad"] for i in base.indicadores.values()})
    escribir_csv(BASE / "dim_unidad.csv",
                 [{"simbolo": u, "nombre": UNIDAD_NOMBRE.get(u, "")} for u in unidades], ["simbolo", "nombre"])
    filas_ind = []
    for ind in sorted(base.indicadores.values(), key=lambda i: (i["tema"], i["codigo"])):
        filas_ind.append({**ind, "id_tema": base.temas[ind["tema"]]["id"], "tipo_valor": tipo_valor(ind)})
    escribir_csv(BASE / "dim_indicador.csv", filas_ind,
                 ["id", "codigo", "nombre", "tema", "id_tema", "unidad", "tipo_valor", "encabezado_original"])
    escribir_csv(BASE / "lote_importacion.csv", base.lotes, ["id", "tema", "archivo_origen", "anio_desde", "anio_hasta"])

    # Hechos: un archivo comprimido por tema (cada uno queda muy bajo el límite de GitHub).
    campos = ["codigo_comuna", "codigo_indicador", "anio", "id_estado",
              "valor_numerico", "valor_texto", "valor_booleano", "valor_crudo", "id_lote"]
    por_tema: dict[str, list] = {}
    for h in base.hechos.values():
        por_tema.setdefault(base.indicadores[h["codigo_indicador"]]["tema"], []).append(h)
    destino = BASE / "hechos"
    for viejo in destino.glob("*.csv.gz"):
        viejo.unlink()
    for tema, filas in por_tema.items():
        filas.sort(key=lambda h: (h["codigo_indicador"], h["codigo_comuna"], h["anio"]))
        escribir_csv(destino / f"{tema}.csv.gz", filas, campos, comprimir=True)

    if base.alcaldes:
        escribir_csv(BASE / "alcaldes_remuneracion.csv",
                     sorted(base.alcaldes, key=lambda a: (a["codigo_comuna"], a["anio"])),
                     list(base.alcaldes[0].keys()))


def valor_web(h):
    if h["id_estado"] != 1:
        return None
    if h["valor_numerico"] is not None:
        return num_json(h["valor_numerico"])
    if h["valor_booleano"] is not None:
        return h["valor_booleano"]
    return h["valor_texto"]


def escribir_web(base: Base, regiones, provincias, comunas_geo):
    """JSON para la página.
       catalogo.json            temas, indicadores, comunas y años
       comunas/<codigo>.json    todos los indicadores de una comuna  (ficha / panel comunal)
       indicadores/<codigo>.json un indicador en todas las comunas    (rankings, mapas, comparaciones)
    Cada serie es una lista alineada con 'anios'. Si hay estados distintos de OK
    (no recepcionado, sin servicio...), van en 'e' con el mismo largo (1 = OK)."""
    anios = sorted({h["anio"] for h in base.hechos.values()})
    pos = {a: i for i, a in enumerate(anios)}
    n = len(anios)

    series: dict[tuple, dict] = {}  # (comuna, codigo) -> {"v": [...], "e": [...]}
    for h in base.hechos.values():
        s = series.setdefault((h["codigo_comuna"], h["codigo_indicador"]), {"v": [None] * n, "e": [1] * n})
        s["v"][pos[h["anio"]]] = valor_web(h)
        s["e"][pos[h["anio"]]] = h["id_estado"]

    def compacta(s):
        out = {"v": s["v"]}
        if any(e != 1 for e in s["e"]):
            out["e"] = s["e"]
        return out

    for carpeta in ("comunas", "indicadores"):
        d = WEB / carpeta
        d.mkdir(parents=True, exist_ok=True)
        for viejo in d.glob("*.json"):
            viejo.unlink()

    por_comuna: dict[str, dict] = {}
    por_indicador: dict[str, dict] = {}
    for (comuna, codigo), s in series.items():
        por_comuna.setdefault(comuna, {})[codigo] = compacta(s)
        por_indicador.setdefault(codigo, {})[comuna] = compacta(s)

    nombre_comuna = {c["codigo_comuna"]: c["nombre_comuna"] for c in comunas_geo}
    alcaldes_por_comuna: dict[str, list] = {}
    for a in base.alcaldes:
        alcaldes_por_comuna.setdefault(a["codigo_comuna"], []).append(
            {k: v for k, v in a.items() if k != "codigo_comuna"})

    def guardar(ruta, obj):
        with open(ruta, "w", encoding="utf-8") as f:
            json.dump(obj, f, ensure_ascii=False, separators=(",", ":"))

    for comuna, datos in por_comuna.items():
        guardar(WEB / "comunas" / f"{comuna}.json", {
            "codigo": comuna, "nombre": nombre_comuna.get(comuna), "anios": anios,
            "indicadores": datos,
            "alcaldes": sorted(alcaldes_por_comuna.get(comuna, []), key=lambda a: a["anio"]),
        })
    for codigo, datos in por_indicador.items():
        guardar(WEB / "indicadores" / f"{codigo}.json", {"codigo": codigo, "anios": anios, "comunas": datos})

    guardar(WEB / "catalogo.json", {
        "anios": anios,
        "estados": {i: e for i, _, e in ESTADOS},
        "temas": [{"slug": t["slug"], "nombre": t["nombre"]} for t in sorted(base.temas.values(), key=lambda t: t["slug"])],
        "indicadores": [{"codigo": i["codigo"], "nombre": i["nombre"], "tema": i["tema"],
                         "unidad": i["unidad"], "tipo": tipo_valor(i)}
                        for i in sorted(base.indicadores.values(), key=lambda i: (i["tema"], i["codigo"]))],
        "regiones": [{"codigo": r["codigo_region"], "nombre": r["nombre_region"]} for r in regiones],
        "provincias": [{"codigo": p["codigo_provincia"], "nombre": p["nombre_provincia"], "region": p["codigo_region"]}
                       for p in provincias],
        "comunas": [{"codigo": c["codigo_comuna"], "nombre": c["nombre_comuna"],
                     "provincia": c["codigo_provincia"], "region": c["codigo_region"]} for c in comunas_geo],
    })


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--solo-base", action="store_true", help="no generar datos/web/")
    args = ap.parse_args()

    regiones, provincias, comunas_geo = leer_geo()
    comunas = {c["codigo_comuna"] for c in comunas_geo}
    ids_previos = ids_indicadores_previos()

    base = Base()
    for archivo, (tema_slug, tema_nombre) in FUENTES_SINIM.items():
        print(f"· {archivo}")
        cargar_sinim(base, archivo, tema_slug, tema_nombre, comunas, ids_previos)
    print(f"· {FUENTE_CONTRALORIA}")
    cargar_contraloria(base, comunas, ids_previos)
    print(f"· {FUENTE_ALCALDES}")
    cargar_alcaldes(base, comunas)

    escribir_base(base)
    if not args.solo_base:
        escribir_web(base, regiones, provincias, comunas_geo)

    ok = sum(1 for h in base.hechos.values() if h["id_estado"] == 1)
    print(f"\nTemas: {len(base.temas)} · Indicadores: {len(base.indicadores)} · "
          f"Valores: {len(base.hechos):,} ({ok:,} con dato) · Alcaldes: {len(base.alcaldes):,}")
    for a in base.avisos:
        print("  aviso:", a)
    return 0


if __name__ == "__main__":
    sys.exit(main())
