"""
Carga por lotes de ciberinteligencia: trae solo las novedades de datos.gov.co.

No usa el agente ni la API key de Anthropic: es un proceso determinista y gratuito,
pensado para correr cada cierto tiempo (ver programar_ciber.ps1).

    uv run ciber_lotes.py               # un lote: revisa las fuentes y trae lo nuevo
    uv run ciber_lotes.py --forzar      # vuelve a revisar aunque el portal no haya publicado nada
    uv run ciber_lotes.py --reiniciar   # borra lo acumulado y hace la carga inicial de nuevo
    uv run ciber_lotes.py --con-agente  # si hubo novedades, el agente escribe una alerta (gasta créditos)
    uv run ciber_lotes.py --probar-agente  # corre el agente siempre, sobre el último lote guardado

Las IP de los indicadores se ubican con ip-api.com (gratis, sin llave): solo se envían las
IP públicas del dataset, y cada una una sola vez (quedan en geo_ip.json). CIBER_GEO=0 lo apaga.

Cómo sabe qué es nuevo (cada fuente se publica distinto):

| Fuente                      | Cómo publica el portal         | Qué trae este script                        |
|-----------------------------|--------------------------------|---------------------------------------------|
| Delitos informáticos        | Reemplaza todo el dataset      | Solo los últimos meses, agregados por mes,  |
| Incidentes ColCERT          | Reemplaza todo el dataset      | departamento y tipo (recoge correcciones)   |
| Indicadores de compromiso   | Agrega filas nuevas por lotes  | Solo filas con :updated_at > última marca   |

Antes de consultar nada, mira la fecha de publicación del dataset (rowsUpdatedAt): si no
cambió desde el último lote, no descarga nada.

Deja todo en salidas/ciber/:
    estado.json                  marcas de agua de cada fuente (la memoria entre lotes)
    delitos_mensual.csv          acumulado de delitos por mes, departamento y conducta
    incidentes_mensual.csv       acumulado de incidentes ColCERT por mes y clasificación
    ioc.csv                      indicadores de compromiso acumulados (sin duplicados)
    novedades/lote_*.md          qué trajo cada lote
    novedades_ultimo.md          el último lote (lo puede leer el agente)
    dashboard_ciber.html         dashboard que se regenera en cada lote
    globo_ciber.html             globo 3D con las IP de los indicadores y los eventos en Colombia
    geo_ip.json                  caché de ubicaciones de IP
    primicias.json               resumen compacto de lo nuevo (lo lee el agente)
    alerta_ultima.md, alertas/   alertas escritas por el agente (con --con-agente)
    lotes.log                    bitácora de ejecuciones
"""

from __future__ import annotations

import csv
import ipaddress
import json
import os
import shutil
import subprocess
import sys
import time
import unicodedata
from collections import Counter, defaultdict
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable

import httpx

RAIZ = Path(__file__).resolve().parent
try:
    from dotenv import load_dotenv

    load_dotenv(RAIZ / ".env")
except ImportError:
    pass

# =========================================================================== #
# 1. CONFIGURACIÓN
# =========================================================================== #

URL = "https://www.datos.gov.co"
CARPETA = RAIZ / "salidas" / "ciber"
CARPETA_NOVEDADES = CARPETA / "novedades"
ARCHIVO_ESTADO = CARPETA / "estado.json"
ARCHIVO_LOG = CARPETA / "lotes.log"
ARCHIVO_DELITOS = CARPETA / "delitos_mensual.csv"
ARCHIVO_INCIDENTES = CARPETA / "incidentes_mensual.csv"
ARCHIVO_IOC = CARPETA / "ioc.csv"
ARCHIVO_DASHBOARD = CARPETA / "dashboard_ciber.html"
ARCHIVO_GLOBO = CARPETA / "globo_ciber.html"
ARCHIVO_GEO = CARPETA / "geo_ip.json"  # caché: cada IP se geolocaliza una sola vez
ARCHIVO_PRIMICIAS = CARPETA / "primicias.json"  # resumen compacto que lee el agente
ARCHIVO_ALERTA = CARPETA / "alerta_ultima.md"  # lo escribe el agente
CARPETA_ALERTAS = CARPETA / "alertas"
MISION_ALERTA = RAIZ / "mision_ciber_alerta.md"

GEO_ACTIVO = os.environ.get("CIBER_GEO", "1") != "0"
URL_GEO = "http://ip-api.com/batch"  # gratuito, sin llave, 100 IP por petición, 15 peticiones/min
DIAS_PRIMICIA = int(os.environ.get("CIBER_DIAS_PRIMICIA", "14"))  # solo para la carga inicial
TIPOS_IP = ("IP Address", "IPv4", "IPv6")

DELITOS, INCIDENTES, IOC = "4v6r-wu98", "agi2-ekag", "8zmi-ic7j"
FUENTES = {
    DELITOS: "Delitos informáticos (Policía Nacional / MinDefensa)",
    INCIDENTES: "Gestión de incidentes (ColCERT / MinTIC)",
    IOC: "Indicadores de compromiso (MinTIC)",
}

DESDE_INICIAL = os.environ.get("CIBER_DESDE", "2019-01-01")  # carga inicial de delitos e incidentes
VENTANA_MESES = int(os.environ.get("CIBER_VENTANA_MESES", "3"))  # meses que se vuelven a revisar
DIAS_IOC_INICIAL = int(os.environ.get("CIBER_DIAS_IOC", "90"))  # IoC de la carga inicial
PAGINA = 50_000

CAMPOS_DELITOS = ["mes", "departamento", "conducta", "casos"]
CAMPOS_INCIDENTES = ["mes", "departamento", "sector", "orden", "taxonomia", "tipo", "importancia", "n"]
CAMPOS_IOC = ["value", "type", "created_at", "updated_at", "tags", "sources", "adversaries"]


# =========================================================================== #
# 2. UTILIDADES
# =========================================================================== #


def ahora() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def log(mensaje: str) -> None:
    linea = f"[{ahora()}] {mensaje}"
    print(linea)
    CARPETA.mkdir(parents=True, exist_ok=True)
    with ARCHIVO_LOG.open("a", encoding="utf-8") as f:
        f.write(linea + "\n")


def cliente() -> httpx.Client:
    cabeceras = {"User-Agent": "taller-agentes-datos-colombia/1.0 (lotes)"}
    if os.environ.get("SOCRATA_APP_TOKEN"):
        cabeceras["X-App-Token"] = os.environ["SOCRATA_APP_TOKEN"]
    return httpx.Client(base_url=URL, headers=cabeceras, timeout=180, follow_redirects=True)


def pedir_json(c: httpx.Client, ruta: str, params: dict[str, Any] | None = None, intentos: int = 4) -> Any:
    """GET con reintentos ante límites (429) o fallas temporales del portal."""
    for intento in range(1, intentos + 1):
        try:
            r = c.get(ruta, params=params)
            if r.status_code in (429, 500, 502, 503, 504) and intento < intentos:
                time.sleep(10 * intento)
                continue
            if r.status_code != 200:
                raise RuntimeError(f"HTTP {r.status_code} en {ruta}: {r.text[:300]}")
            return r.json()
        except httpx.TransportError as e:
            if intento == intentos:
                raise RuntimeError(f"No se pudo conectar a datos.gov.co ({type(e).__name__})") from e
            time.sleep(10 * intento)
    raise RuntimeError(f"Sin respuesta de {ruta}")


def consultar_todo(c: httpx.Client, dataset: str, params: dict[str, Any]) -> list[dict[str, Any]]:
    """Consulta SoQL paginada: trae todas las filas del resultado, de PAGINA en PAGINA."""
    filas: list[dict[str, Any]] = []
    while True:
        pagina = pedir_json(c, f"/resource/{dataset}.json", {**params, "$limit": PAGINA, "$offset": len(filas)})
        filas.extend(pagina)
        if len(pagina) < PAGINA:
            return filas


def publicado_en(c: httpx.Client, dataset: str) -> int:
    """Fecha (epoch) de la última publicación de filas del dataset en el portal."""
    return int(pedir_json(c, f"/api/views/{dataset}.json").get("rowsUpdatedAt") or 0)


def leer_csv(ruta: Path, numericos: tuple[str, ...] = ()) -> list[dict[str, Any]]:
    if not ruta.exists():
        return []
    with ruta.open(encoding="utf-8", newline="") as f:
        filas = list(csv.DictReader(f))
    for fila in filas:
        for campo in numericos:
            fila[campo] = int(fila[campo] or 0)
    return filas


def escribir_csv(ruta: Path, filas: list[dict[str, Any]], campos: list[str]) -> None:
    temporal = ruta.with_suffix(".tmp")
    with temporal.open("w", encoding="utf-8", newline="") as f:
        escritor = csv.DictWriter(f, fieldnames=campos, extrasaction="ignore")
        escritor.writeheader()
        escritor.writerows(filas)
    temporal.replace(ruta)  # escritura atómica: un lote cortado no deja el CSV a medias


def restar_meses(mes: str, n: int) -> str:
    anio, m = map(int, mes.split("-"))
    total = anio * 12 + (m - 1) - n
    return f"{total // 12:04d}-{total % 12 + 1:02d}"


def entero(valor: Any) -> int:
    try:
        return int(float(valor))
    except (TypeError, ValueError):
        return 0


def normalizar(texto: Any) -> str:
    """'Contenido dañino' y 'Contenido Dañino' cuentan como lo mismo."""
    t = " ".join(str(texto or "").split())
    return (t[:1].upper() + t[1:].lower()) if t else "Sin dato"


def miles(n: int) -> str:
    return f"{n:,}".replace(",", ".")


def cambio(antes: int, despues: int) -> str:
    d = despues - antes
    return f"{miles(antes)} → {miles(despues)} ({'+' if d >= 0 else ''}{miles(d)})"


# =========================================================================== #
# 3. FUENTES QUE SE REEMPLAZAN COMPLETAS: delitos e incidentes
# =========================================================================== #


def traer_delitos(c: httpx.Client, desde: str) -> list[dict[str, Any]]:
    filas = consultar_todo(c, DELITOS, {
        "$select": "date_trunc_ym(fecha_hecho) as mes, departamento, descripcion_conducta as conducta, "
                   "sum(cantidad) as casos",
        "$where": f"fecha_hecho >= '{desde}T00:00:00'",
        "$group": "mes, departamento, conducta",
        "$order": "mes, departamento, conducta",
    })
    return [{
        "mes": f["mes"][:7],
        "departamento": (f.get("departamento") or "SIN DATO").strip(),
        "conducta": (f.get("conducta") or "SIN DATO").strip(),
        "casos": entero(f.get("casos")),
    } for f in filas if f.get("mes")]


def traer_incidentes(c: httpx.Client, desde: str) -> list[dict[str, Any]]:
    filas = consultar_todo(c, INCIDENTES, {
        "$select": "date_trunc_ym(fecha_de_solicitud) as mes, departamento, sector, "
                   "orden_de_la_entidad as orden, clasificaci_n_taxonom_a as taxonomia, "
                   "tipo_de_incidente as tipo, importancia, count(*) as n",
        "$where": f"fecha_de_solicitud >= '{desde}T00:00:00'",
        "$group": "mes, departamento, sector, orden, taxonomia, tipo, importancia",
        "$order": "mes",
    })
    # Se agrupa de nuevo en Python porque normalizar mayúsculas puede juntar filas
    acumulado: dict[tuple, int] = defaultdict(int)
    for f in filas:
        if not f.get("mes"):
            continue
        clave = (f["mes"][:7], normalizar(f.get("departamento")), normalizar(f.get("sector")),
                 normalizar(f.get("orden")), normalizar(f.get("taxonomia")), normalizar(f.get("tipo")),
                 normalizar(f.get("importancia")))
        acumulado[clave] += entero(f.get("n"))
    return [dict(zip(CAMPOS_INCIDENTES, (*k, n))) for k, n in acumulado.items()]


def comparar_meses(viejas: list[dict], nuevas: list[dict], desde_mes: str, valor: str, dimension: str) -> list[str]:
    """Explica en palabras qué cambió dentro de la ventana revisada."""
    antes, despues = Counter(), Counter()
    detalle = defaultdict(Counter)
    for f in viejas:
        if f["mes"] >= desde_mes:
            antes[f["mes"]] += f[valor]
    for f in nuevas:
        despues[f["mes"]] += f[valor]
        detalle[f["mes"]][etiqueta_conducta(f[dimension])] += f[valor]

    lineas = []
    for mes in sorted(set(antes) | set(despues)):
        if mes not in antes:
            top = ", ".join(f"{k} ({miles(v)})" for k, v in detalle[mes].most_common(3))
            lineas.append(f"**Mes nuevo {mes}:** {miles(despues[mes])} en total. Principales: {top}.")
        elif antes[mes] != despues[mes]:
            lineas.append(f"**Corrección en {mes}:** {cambio(antes[mes], despues[mes])}. "
                          "Llegaron reportes tardíos o el portal ajustó cifras.")
    return lineas


def procesar_mensual(c: httpx.Client, estado: dict, dataset: str, archivo: Path, campos: list[str],
                     traer: Callable[[httpx.Client, str], list[dict]], valor: str, dimension: str,
                     forzar: bool) -> dict[str, Any]:
    publicado = publicado_en(c, dataset)
    previo = estado.get(dataset, {})
    viejas = leer_csv(archivo, (valor,))

    if viejas and not forzar and previo.get("publicado") == publicado:
        return {"cambios": False, "lineas": ["Sin publicación nueva en el portal."]}

    if viejas:
        desde_mes = restar_meses(max(f["mes"] for f in viejas), VENTANA_MESES)
        nuevas = traer(c, f"{desde_mes}-01")
        lineas = comparar_meses(viejas, nuevas, desde_mes, valor, dimension)
        filas = [f for f in viejas if f["mes"] < desde_mes] + nuevas
        estado[dataset] = {"publicado": publicado, "ultima_carga": ahora()}
        resumen = (f"Lote incremental: se revisaron los meses desde {desde_mes} "
                   f"({miles(len(nuevas))} filas agregadas descargadas).")
        if not lineas:
            motivo = "Revisión forzada" if forzar and previo.get("publicado") == publicado else "El portal publicó de nuevo"
            return {"cambios": False, "lineas": [f"{resumen} {motivo}, pero las cifras no cambiaron."]}
        lineas.insert(0, resumen)
    else:
        filas = traer(c, DESDE_INICIAL)
        meses = sorted({f["mes"] for f in filas})
        lineas = [f"Carga inicial desde {DESDE_INICIAL}: {miles(sum(f[valor] for f in filas))} en total, "
                  f"de {meses[0]} a {meses[-1]}." if meses else "Carga inicial sin datos."]

    filas.sort(key=lambda f: tuple(str(f[k]) for k in campos[:-1]))
    escribir_csv(archivo, filas, campos)
    estado[dataset] = {"publicado": publicado, "ultima_carga": ahora()}
    return {"cambios": True, "lineas": lineas}


# =========================================================================== #
# 4. FUENTE QUE CRECE POR LOTES: indicadores de compromiso
# =========================================================================== #


def procesar_ioc(c: httpx.Client, estado: dict, forzar: bool) -> dict[str, Any]:
    publicado = publicado_en(c, IOC)
    previo = estado.get(IOC, {})
    existentes = leer_csv(ARCHIVO_IOC)

    if existentes and not forzar and previo.get("publicado") == publicado:
        return {"cambios": False, "lineas": ["Sin publicación nueva en el portal."]}

    if existentes and previo.get("marca"):
        filtro = f":updated_at > '{previo['marca']}'"
        modo = f"Lote incremental: indicadores publicados después de {previo['marca']}"
    else:
        desde = (date.today() - timedelta(days=DIAS_IOC_INICIAL)).isoformat()
        filtro = f"created_at >= '{desde}T00:00:00'"
        modo = f"Carga inicial: indicadores creados desde {desde}"

    filas = consultar_todo(c, IOC, {
        "$select": "value, type, created_at, tags, sources, adversaries, :updated_at",
        "$where": filtro,
        "$order": ":updated_at, value, type",
    })
    marca = pedir_json(c, f"/resource/{IOC}.json", {"$select": "max(:updated_at) as m"})[0].get("m")

    por_clave = {(f["type"], f["value"]): f for f in existentes}
    nuevos = []
    for f in filas:
        fila = {
            "value": f.get("value", ""), "type": f.get("type", ""),
            "created_at": (f.get("created_at") or "")[:19], "updated_at": f.get(":updated_at", ""),
            "tags": f.get("tags", ""), "sources": f.get("sources", ""),
            "adversaries": f.get("adversaries") or "Actor no Asociado",
        }
        clave = (fila["type"], fila["value"])
        if clave not in por_clave:
            nuevos.append(fila)
        por_clave[clave] = fila  # si ya existía, queda la versión más reciente

    todas = sorted(por_clave.values(), key=lambda f: f["created_at"], reverse=True)
    escribir_csv(ARCHIVO_IOC, todas, CAMPOS_IOC)
    estado[IOC] = {
        "publicado": publicado, "marca": marca, "ultima_carga": ahora(),
        # Lo publicado después de marca_anterior es la "primicia" que resalta el globo
        "marca_anterior": previo.get("marca") if nuevos else previo.get("marca_anterior"),
    }

    lineas = [f"{modo}: {miles(len(filas))} filas descargadas, **{miles(len(nuevos))} indicadores nuevos** "
              f"({miles(len(todas))} acumulados)."]
    if not nuevos and existentes:
        return {"cambios": False, "lineas": lineas}
    if nuevos:
        tipos = Counter(f["type"] for f in nuevos).most_common(5)
        actores = Counter(f["adversaries"] for f in nuevos if f["adversaries"] != "Actor no Asociado")
        lineas.append("Por tipo: " + ", ".join(f"{t} ({miles(n)})" for t, n in tipos) + ".")
        if actores:
            lineas.append("Actores asociados: " + ", ".join(f"{a} ({miles(n)})" for a, n in actores.most_common(5)) + ".")
    return {"cambios": True, "lineas": lineas}


# =========================================================================== #
# 5. NOVEDADES Y DASHBOARD
# =========================================================================== #


def escribir_novedades(secciones: list[dict[str, Any]]) -> Path:
    CARPETA_NOVEDADES.mkdir(parents=True, exist_ok=True)
    texto = [f"# Lote de ciberinteligencia, {ahora()}", ""]
    for s in secciones:
        texto += [f"## {s['titulo']} ({s['id']})", "", *[f"- {l}" for l in s["lineas"]], ""]
    contenido = "\n".join(texto)
    ruta = CARPETA_NOVEDADES / f"lote_{datetime.now():%Y%m%d_%H%M%S}.md"
    ruta.write_text(contenido, encoding="utf-8")
    (CARPETA / "novedades_ultimo.md").write_text(contenido, encoding="utf-8")
    return ruta


def acumulado_anual(filas: list[dict], valor: str) -> tuple[str, int, int, Callable[[dict], int]]:
    """Último mes completo con datos, total del año hasta ese mes y mismo periodo del año anterior.

    El mes calendario en curso siempre está incompleto: compararlo con el mes completo del
    año anterior subestimaría el año actual, así que se deja por fuera.
    """
    meses = sorted({f["mes"] for f in filas})
    mes_en_curso = date.today().strftime("%Y-%m")
    ultimo = meses[-2] if meses[-1] >= mes_en_curso and len(meses) > 1 else meses[-1]
    anio, mes = ultimo[:4], ultimo[5:]
    previo = str(int(anio) - 1)
    actual = sum(f[valor] for f in filas if f["mes"][:4] == anio and f["mes"][5:] <= mes)
    anterior = sum(f[valor] for f in filas if f["mes"][:4] == previo and f["mes"][5:] <= mes)

    def periodo(f: dict) -> int:  # 1 = año actual, 0 = mismo periodo año anterior, -1 = fuera
        if f["mes"][5:] > mes:
            return -1
        return {anio: 1, previo: 0}.get(f["mes"][:4], -1)

    return ultimo, actual, anterior, periodo


def etiqueta_conducta(texto: str) -> str:
    """'ARTICULO 269I. HURTO POR MEDIOS INFORMATICOS...' -> '269I · Hurto por medios informaticos...'"""
    if texto.upper().startswith("ARTICULO ") and ". " in texto:
        articulo, resto = texto[9:].split(". ", 1)
        return f"{articulo} · {resto[:1].upper()}{resto[1:].lower()}"
    return texto


def datos_dashboard(estado: dict) -> dict[str, Any]:
    delitos = leer_csv(ARCHIVO_DELITOS, ("casos",))
    incidentes = leer_csv(ARCHIVO_INCIDENTES, ("n",))
    iocs = leer_csv(ARCHIVO_IOC)
    d: dict[str, Any] = {"generado": ahora(), "fuentes": [], "lote": estado.get("ultimo_lote", {})}

    for did, nombre in FUENTES.items():
        d["fuentes"].append({"id": did, "nombre": nombre, "url": f"{URL}/d/{did}",
                             "carga": estado.get(did, {}).get("ultima_carga", "—")})

    if delitos:
        ultimo, actual, anterior, periodo = acumulado_anual(delitos, "casos")
        mensual = Counter()
        conductas = defaultdict(lambda: [0, 0])
        deptos = Counter()
        for f in delitos:
            mensual[f["mes"]] += f["casos"]
            p = periodo(f)
            if p >= 0:
                conductas[etiqueta_conducta(f["conducta"])][p] += f["casos"]
            if p == 1:
                deptos[f["departamento"].title()] += f["casos"]
        meses = sorted(mensual)[-24:]
        top = sorted(conductas.items(), key=lambda kv: kv[1][1], reverse=True)[:8]
        d["delitos"] = {
            "corte": ultimo, "actual": actual, "anterior": anterior,
            "mensual": {"meses": meses, "valores": [mensual[m] for m in meses]},
            "conductas": {"etiquetas": [k for k, _ in top], "actual": [v[1] for _, v in top],
                          "anterior": [v[0] for _, v in top]},
            "deptos": [[k, v] for k, v in deptos.most_common(10)],
        }

    if incidentes:
        ultimo, actual, anterior, periodo = acumulado_anual(incidentes, "n")
        mensual, taxonomia, por_anio, sectores = Counter(), Counter(), defaultdict(Counter), Counter()
        graves = 0
        for f in incidentes:
            mensual[f["mes"]] += f["n"]
            por_anio[f["mes"][:4]][f["importancia"]] += f["n"]
            if periodo(f) == 1:
                taxonomia[f["taxonomia"]] += f["n"]
                sectores[f["sector"]] += f["n"]
                if f["importancia"] in ("Grave", "Muy grave"):
                    graves += f["n"]
        meses = sorted(mensual)[-24:]
        anios = sorted(por_anio)
        niveles = ["Muy grave", "Grave", "Menor", "Solicitud"]
        d["incidentes"] = {
            "corte": ultimo, "actual": actual, "anterior": anterior,
            "pct_graves": round(100 * graves / actual, 1) if actual else None,
            "mensual": {"meses": meses, "valores": [mensual[m] for m in meses]},
            "taxonomia": taxonomia.most_common(8),
            "sectores": sectores.most_common(8),
            "importancia": {"anios": anios, "series": {n: [por_anio[a][n] for a in anios] for n in niveles}},
        }

    if iocs:
        anio = str(date.today().year)
        actores = Counter(f["adversaries"] for f in iocs if f["adversaries"] != "Actor no Asociado")
        d["ioc"] = {
            "total": len(iocs),
            "este_anio": sum(1 for f in iocs if f["created_at"][:4] == anio),
            "anio": anio,
            "desde": min(f["created_at"][:10] for f in iocs),
            "tipos": Counter(f["type"] or "Sin tipo" for f in iocs).most_common(8),
            "actores": actores.most_common(10),
            "sin_actor": sum(1 for f in iocs if f["adversaries"] == "Actor no Asociado"),
            "recientes": [{k: f[k] for k in ("created_at", "type", "value", "adversaries", "sources")}
                          for f in iocs[:15]],
        }
    return d


def generar_dashboard(estado: dict) -> None:
    datos = json.dumps(datos_dashboard(estado), ensure_ascii=False).replace("</", "<\\/")
    ARCHIVO_DASHBOARD.write_text(PLANTILLA.replace("__DATOS__", datos), encoding="utf-8")


PLANTILLA = r"""<!doctype html>
<html lang="es">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Ciberinteligencia Colombia</title>
<script src="https://cdnjs.cloudflare.com/ajax/libs/Chart.js/4.4.1/chart.umd.min.js"></script>
<style>
  :root {
    --fondo: #0b1120; --panel: #111a2e; --panel-2: #16213a; --borde: #1f2c47;
    --texto: #e2e8f0; --suave: #8b9bb8; --acento: #22d3ee;
    --sube: #f87171; --baja: #4ade80;
  }
  * { box-sizing: border-box; }
  body { margin: 0; background: var(--fondo); color: var(--texto);
         font: 14px/1.5 system-ui, -apple-system, "Segoe UI", Roboto, sans-serif; }
  .contenedor { max-width: 1400px; margin: 0 auto; padding: 24px 16px 48px; }
  header { display: flex; flex-wrap: wrap; justify-content: space-between; align-items: end; gap: 12px;
           border-bottom: 1px solid var(--borde); padding-bottom: 16px; margin-bottom: 20px; }
  h1 { margin: 0; font-size: 22px; letter-spacing: .2px; }
  h1 span { color: var(--acento); }
  .sub { color: var(--suave); font-size: 13px; }
  .estado { display: inline-flex; align-items: center; gap: 8px; color: var(--suave); font-size: 13px; }
  .punto { width: 8px; height: 8px; border-radius: 50%; background: var(--baja); box-shadow: 0 0 8px var(--baja); }
  .grid { display: grid; gap: 16px; grid-template-columns: repeat(12, 1fr); }
  .tarjeta { background: var(--panel); border: 1px solid var(--borde); border-radius: 12px; padding: 16px;
             min-width: 0; grid-column: span 12; }
  .kpi { grid-column: span 12; }
  @media (min-width: 640px) { .kpi { grid-column: span 6; } .m6 { grid-column: span 6; } }
  @media (min-width: 1100px) { .kpi { grid-column: span 3; } .m4 { grid-column: span 4; } .m8 { grid-column: span 8; } }
  .tarjeta h2 { margin: 0 0 12px; font-size: 13px; font-weight: 600; color: var(--suave);
                text-transform: uppercase; letter-spacing: .6px; }
  .valor { font-size: 32px; font-weight: 700; font-variant-numeric: tabular-nums; }
  .delta { font-size: 13px; font-weight: 600; }
  .delta.sube { color: var(--sube); } .delta.baja { color: var(--baja); }
  .nota { color: var(--suave); font-size: 12px; margin-top: 4px; }
  .lienzo { position: relative; height: 280px; }
  .lienzo.alto { height: 340px; }
  .lote { background: var(--panel-2); }
  .lote h3 { font-size: 13px; margin: 12px 0 4px; color: var(--acento); }
  .lote ul { margin: 0; padding-left: 18px; color: var(--texto); }
  .lote li { margin: 2px 0; }
  .tabla { overflow-x: auto; }
  table { width: 100%; border-collapse: collapse; font-size: 13px; }
  th, td { text-align: left; padding: 8px 10px; border-bottom: 1px solid var(--borde); white-space: nowrap; }
  th { color: var(--suave); font-weight: 600; }
  td.valor-ioc { font-family: ui-monospace, Consolas, monospace; max-width: 320px; overflow: hidden; text-overflow: ellipsis; }
  .chip { display: inline-block; padding: 1px 8px; border-radius: 999px; background: var(--panel-2);
          border: 1px solid var(--borde); font-size: 12px; }
  footer { margin-top: 24px; color: var(--suave); font-size: 12px; }
  footer a { color: var(--acento); }
  .vacio { color: var(--suave); padding: 24px 0; text-align: center; }
  .globo-btn { color: var(--fondo); background: var(--acento); font-weight: 700; text-decoration: none;
               padding: 6px 14px; border-radius: 999px; font-size: 13px; }
</style>
</head>
<body>
<div class="contenedor">
  <header>
    <div>
      <h1>Ciber<span>inteligencia</span> Colombia</h1>
      <div class="sub">Delitos informáticos, incidentes ColCERT e indicadores de compromiso, datos.gov.co</div>
    </div>
    <div style="display:flex;flex-wrap:wrap;gap:12px;align-items:center">
      <a class="globo-btn" href="globo_ciber.html">🌐 Globo de amenazas</a>
      <div class="estado"><span class="punto"></span><span id="generado"></span></div>
    </div>
  </header>

  <section class="grid" id="kpis"></section>

  <section class="grid" style="margin-top:16px">
    <div class="tarjeta lote m4" id="lote"></div>
    <div class="tarjeta m8"><h2>Delitos informáticos por mes</h2><div class="lienzo"><canvas id="gDelitosMes"></canvas></div></div>

    <div class="tarjeta m8"><h2>Principales conductas, mismo periodo del año</h2><div class="lienzo alto"><canvas id="gConductas"></canvas></div></div>
    <div class="tarjeta m4"><h2>Departamentos con más delitos, año en curso</h2><div class="lienzo alto"><canvas id="gDeptos"></canvas></div></div>

    <div class="tarjeta m6"><h2>Incidentes ColCERT por mes</h2><div class="lienzo"><canvas id="gIncMes"></canvas></div></div>
    <div class="tarjeta m6"><h2>Incidentes por importancia y año</h2><div class="lienzo"><canvas id="gImportancia"></canvas></div></div>

    <div class="tarjeta m4"><h2>Incidentes por taxonomía, año en curso</h2><div class="lienzo"><canvas id="gTaxonomia"></canvas></div></div>
    <div class="tarjeta m4"><h2>Indicadores por tipo</h2><div class="lienzo"><canvas id="gTipos"></canvas></div></div>
    <div class="tarjeta m4"><h2>Actores de amenaza con más indicadores</h2><div class="lienzo"><canvas id="gActores"></canvas></div></div>

    <div class="tarjeta"><h2>Indicadores de compromiso más recientes</h2><div class="tabla" id="tablaIoc"></div></div>
  </section>

  <footer id="fuentes"></footer>
</div>

<script id="datos" type="application/json">__DATOS__</script>
<script>
const D = JSON.parse(document.getElementById('datos').textContent);
const fmt = n => (n == null ? 'sin dato' : new Intl.NumberFormat('es-CO').format(n));
const PALETA = ['#22d3ee','#a78bfa','#f472b6','#fb923c','#facc15','#4ade80','#60a5fa','#f87171','#94a3b8','#2dd4bf'];
const esc = s => String(s ?? '').replace(/[&<>"]/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c]));

document.getElementById('generado').textContent = 'Actualizado ' + D.generado;

if (window.Chart) {
  Chart.defaults.color = '#8b9bb8';
  Chart.defaults.borderColor = '#1f2c47';
  Chart.defaults.font.family = 'system-ui, -apple-system, "Segoe UI", Roboto, sans-serif';
  Chart.defaults.plugins.legend.labels.boxWidth = 10;
  Chart.defaults.maintainAspectRatio = false;
}

function grafica(id, config) {
  const lienzo = document.getElementById(id);
  if (!window.Chart) { lienzo.parentElement.innerHTML = '<div class="vacio">No se pudo cargar Chart.js (sin internet).</div>'; return; }
  new Chart(lienzo, config);
}
function vacio(id, texto) { document.getElementById(id).parentElement.innerHTML = '<div class="vacio">' + texto + '</div>'; }

function kpi(titulo, valor, actual, anterior, nota) {
  let delta = '';
  if (actual != null && anterior) {
    const p = (actual - anterior) / anterior * 100;
    delta = `<span class="delta ${p >= 0 ? 'sube' : 'baja'}">${p >= 0 ? '▲' : '▼'} ${Math.abs(p).toFixed(1)}%</span> `;
  }
  return `<div class="tarjeta kpi"><h2>${titulo}</h2><div class="valor">${valor}</div>
          <div class="nota">${delta}${nota}</div></div>`;
}

const k = [];
if (D.delitos) k.push(kpi('Delitos informáticos ' + D.delitos.corte.slice(0,4), fmt(D.delitos.actual),
  D.delitos.actual, D.delitos.anterior, `vs ${fmt(D.delitos.anterior)} en el mismo periodo de ${+D.delitos.corte.slice(0,4)-1} (corte ${D.delitos.corte})`));
if (D.incidentes) k.push(kpi('Incidentes ColCERT ' + D.incidentes.corte.slice(0,4), fmt(D.incidentes.actual),
  D.incidentes.actual, D.incidentes.anterior, `vs ${fmt(D.incidentes.anterior)} en el mismo periodo de ${+D.incidentes.corte.slice(0,4)-1} (corte ${D.incidentes.corte})`));
if (D.incidentes) k.push(kpi('Incidentes graves o muy graves', D.incidentes.pct_graves == null ? 'sin dato' : D.incidentes.pct_graves + '%',
  null, null, 'del total de incidentes del año en curso'));
if (D.ioc) k.push(kpi('Indicadores de compromiso cargados', fmt(D.ioc.total), null, null,
  `creados desde ${D.ioc.desde}; crecen con cada lote`));
document.getElementById('kpis').innerHTML = k.join('');

// Panel del último lote
const lote = D.lote || {};
document.getElementById('lote').innerHTML = '<h2>Último lote</h2>' +
  `<div class="nota">Ejecutado: ${esc(lote.fecha || '—')}${lote.chequeo && lote.chequeo !== lote.fecha ? ' · último chequeo: ' + esc(lote.chequeo) : ''}</div>` +
  (lote.secciones || []).map(s => `<h3>${esc(s.titulo)}</h3><ul>${s.lineas.map(l =>
     '<li>' + esc(l).replace(/\*\*(.+?)\*\*/g, '<strong>$1</strong>') + '</li>').join('')}</ul>`).join('');

// Delitos
if (D.delitos) {
  grafica('gDelitosMes', { type: 'line', data: { labels: D.delitos.mensual.meses, datasets: [{
    label: 'Casos', data: D.delitos.mensual.valores, borderColor: '#22d3ee', backgroundColor: 'rgba(34,211,238,.12)',
    fill: true, tension: .3, pointRadius: 2 }] }, options: { plugins: { legend: { display: false } } } });
  grafica('gConductas', { type: 'bar', data: { labels: D.delitos.conductas.etiquetas, datasets: [
    { label: 'Año en curso', data: D.delitos.conductas.actual, backgroundColor: '#22d3ee' },
    { label: 'Mismo periodo año anterior', data: D.delitos.conductas.anterior, backgroundColor: '#334155' }] },
    options: { indexAxis: 'y', scales: { y: { ticks: { autoSkip: false, callback(v) { const t = this.getLabelForValue(v); return t.length > 42 ? t.slice(0, 40) + '…' : t; } } } } } });
  grafica('gDeptos', { type: 'bar', data: { labels: D.delitos.deptos.map(x => x[0]), datasets: [{
    label: 'Casos', data: D.delitos.deptos.map(x => x[1]), backgroundColor: '#a78bfa' }] },
    options: { indexAxis: 'y', plugins: { legend: { display: false } } } });
} else { ['gDelitosMes','gConductas','gDeptos'].forEach(id => vacio(id, 'Sin datos de delitos todavía')); }

// Incidentes
if (D.incidentes) {
  grafica('gIncMes', { type: 'bar', data: { labels: D.incidentes.mensual.meses, datasets: [{
    label: 'Incidentes', data: D.incidentes.mensual.valores, backgroundColor: '#f472b6', borderRadius: 4 }] },
    options: { plugins: { legend: { display: false } } } });
  const colores = { 'Muy grave': '#f87171', 'Grave': '#fb923c', 'Menor': '#60a5fa', 'Solicitud': '#94a3b8' };
  grafica('gImportancia', { type: 'bar', data: { labels: D.incidentes.importancia.anios,
    datasets: Object.entries(D.incidentes.importancia.series).map(([n, v]) => ({ label: n, data: v, backgroundColor: colores[n] })) },
    options: { scales: { x: { stacked: true }, y: { stacked: true } } } });
  grafica('gTaxonomia', { type: 'doughnut', data: { labels: D.incidentes.taxonomia.map(x => x[0]), datasets: [{
    data: D.incidentes.taxonomia.map(x => x[1]), backgroundColor: PALETA, borderColor: '#111a2e' }] },
    options: { cutout: '62%', plugins: { legend: { position: 'right' } } } });
} else { ['gIncMes','gImportancia','gTaxonomia'].forEach(id => vacio(id, 'Sin datos de incidentes todavía')); }

// IoC
if (D.ioc) {
  grafica('gTipos', { type: 'doughnut', data: { labels: D.ioc.tipos.map(x => x[0]), datasets: [{
    data: D.ioc.tipos.map(x => x[1]), backgroundColor: PALETA, borderColor: '#111a2e' }] },
    options: { cutout: '62%', plugins: { legend: { position: 'right' } } } });
  if (D.ioc.actores.length) {
    grafica('gActores', { type: 'bar', data: { labels: D.ioc.actores.map(x => x[0]), datasets: [{
      label: 'Indicadores', data: D.ioc.actores.map(x => x[1]), backgroundColor: '#fb923c' }] },
      options: { indexAxis: 'y', plugins: { legend: { display: false } } } });
  } else { vacio('gActores', 'Ningún indicador tiene actor asociado'); }
  document.getElementById('tablaIoc').innerHTML = '<table><thead><tr><th>Creado</th><th>Tipo</th><th>Indicador</th><th>Actor</th><th>Fuente</th></tr></thead><tbody>' +
    D.ioc.recientes.map(r => `<tr><td>${esc(r.created_at.replace('T', ' '))}</td><td><span class="chip">${esc(r.type)}</span></td>
      <td class="valor-ioc" title="${esc(r.value)}">${esc(r.value)}</td><td>${esc(r.adversaries)}</td><td>${esc(r.sources)}</td></tr>`).join('') +
    '</tbody></table>' + `<div class="nota">${fmt(D.ioc.sin_actor)} indicadores sin actor asociado no aparecen en la gráfica de actores.</div>`;
} else { ['gTipos','gActores'].forEach(id => vacio(id, 'Sin indicadores todavía')); }

document.getElementById('fuentes').innerHTML = 'Fuentes: ' + D.fuentes.map(f =>
  `<a href="${f.url}" target="_blank" rel="noopener">${esc(f.nombre)} (${f.id})</a>, cargado ${esc(f.carga)}`).join(' · ') +
  '. Datos abiertos de datos.gov.co, licencia CC BY-SA 4.0. Más casos registrados pueden reflejar más denuncias o reportes, no necesariamente más ataques.';
</script>
</body>
</html>
"""


# =========================================================================== #
# 6. GEOLOCALIZACIÓN Y GLOBO DE AMENAZAS
# =========================================================================== #

# Capital (o centro aproximado) de cada departamento, para ubicar los eventos de Colombia
COORDENADAS_DEPTOS = {
    "AMAZONAS": (-4.215, -69.940), "ANTIOQUIA": (6.244, -75.581), "ARAUCA": (7.084, -70.759),
    "ATLANTICO": (10.964, -74.796), "BOGOTA D.C.": (4.711, -74.072), "BOLIVAR": (10.391, -75.479),
    "BOYACA": (5.535, -73.367), "CALDAS": (5.069, -75.517), "CAQUETA": (1.614, -75.606),
    "CASANARE": (5.337, -72.395), "CAUCA": (2.444, -76.614), "CESAR": (10.463, -73.253),
    "CHOCO": (5.692, -76.658), "CORDOBA": (8.748, -75.881), "CUNDINAMARCA": (5.030, -74.030),
    "GUAINIA": (3.865, -67.924), "GUAVIARE": (2.570, -72.645), "HUILA": (2.927, -75.282),
    "LA GUAJIRA": (11.544, -72.907), "MAGDALENA": (11.241, -74.199), "META": (4.142, -73.627),
    "NARINO": (1.214, -77.281), "NORTE DE SANTANDER": (7.894, -72.508), "PUTUMAYO": (1.152, -76.648),
    "QUINDIO": (4.534, -75.681), "RISARALDA": (4.813, -75.696), "SAN ANDRES": (12.584, -81.700),
    "SANTANDER": (7.119, -73.123), "SUCRE": (9.304, -75.398), "TOLIMA": (4.439, -75.232),
    "VALLE DEL CAUCA": (3.452, -76.532), "VAUPES": (1.198, -70.173), "VICHADA": (6.189, -67.486),
}


def clave_depto(nombre: str) -> str:
    """'Bogotá d.c.' -> 'BOGOTA D.C.'; 'Archipiélago de San Andrés...' -> 'SAN ANDRES'."""
    sin_tildes = unicodedata.normalize("NFKD", nombre).encode("ascii", "ignore").decode().upper().strip()
    return "SAN ANDRES" if "SAN ANDRES" in sin_tildes else sin_tildes


def limpiar_ip(valor: Any) -> str | None:
    """Acepta IP 'desarmadas' (1[.]2[.]3[.]4 o 1,2,3,4) y descarta las privadas o reservadas."""
    v = str(valor or "").strip().replace("[.]", ".").replace("(.)", ".")
    if v.count(",") == 3 and "." not in v:
        v = v.replace(",", ".")
    try:
        ip = ipaddress.ip_address(v)
    except ValueError:
        return None
    return str(ip) if ip.is_global else None


def leer_geo() -> dict[str, dict]:
    return json.loads(ARCHIVO_GEO.read_text(encoding="utf-8")) if ARCHIVO_GEO.exists() else {}


def geolocalizar_ioc() -> str:
    """Ubica las IP de los indicadores que aún no están en la caché (ip-api.com, por lotes de 100)."""
    if not GEO_ACTIVO:
        return "Geolocalización desactivada (CIBER_GEO=0)."
    cache = leer_geo()
    ips = {limpiar_ip(f["value"]) for f in leer_csv(ARCHIVO_IOC) if f["type"] in TIPOS_IP}
    faltan = sorted(ip for ip in ips if ip and ip not in cache)
    if not faltan:
        return f"Geolocalización: {miles(len(cache))} IP en caché, ninguna nueva."

    campos = "status,country,countryCode,city,lat,lon,isp,as,query"
    hechas, i, reintentos = 0, 0, 0
    with httpx.Client(timeout=30, headers={"User-Agent": "taller-agentes-datos-colombia/1.0"}) as c:
        while i < len(faltan):
            lote = faltan[i:i + 100]
            try:
                r = c.post(URL_GEO, params={"fields": campos}, json=lote)
            except httpx.HTTPError as e:
                log(f"Geolocalización interrumpida ({type(e).__name__}); sigue en el próximo lote.")
                break
            espera = int(r.headers.get("X-Ttl", "60")) + 1
            if r.status_code == 429 and reintentos < 3:
                reintentos += 1
                time.sleep(espera)
                continue
            if r.status_code != 200:
                log(f"Geolocalización: HTTP {r.status_code}; sigue en el próximo lote.")
                break
            for res in r.json():
                if res.get("status") == "success":
                    cache[res["query"]] = {k: res.get(k) for k in ("country", "countryCode", "city", "lat", "lon", "isp", "as")}
                else:
                    cache[res.get("query", "")] = {"fallo": True}
            hechas += len(lote)
            i += 100
            reintentos = 0
            if r.headers.get("X-Rl") == "0" and i < len(faltan):  # respetar el límite gratuito
                time.sleep(espera)
    ARCHIVO_GEO.write_text(json.dumps(cache, ensure_ascii=False), encoding="utf-8")
    return f"Geolocalización: {miles(hechas)} IP nuevas ubicadas ({miles(len(cache))} en caché)."


def datos_globo(estado: dict) -> dict[str, Any]:
    geo = leer_geo()
    marca_anterior = estado.get(IOC, {}).get("marca_anterior")
    limite = (date.today() - timedelta(days=DIAS_PRIMICIA)).isoformat()

    # 1. Infraestructura asociada a indicadores (IP con ubicación)
    ips = []
    for f in leer_csv(ARCHIVO_IOC):
        ip = limpiar_ip(f["value"]) if f["type"] in TIPOS_IP else None
        g = geo.get(ip) if ip else None
        if not g or g.get("fallo") or g.get("lat") is None:
            continue
        primicia = f["updated_at"] > marca_anterior if marca_anterior else f["created_at"][:10] >= limite
        ips.append({
            "tipo": "ioc", "ip": ip, "lat": g["lat"], "lng": g["lon"], "pais": g.get("country") or "",
            "cc": g.get("countryCode") or "", "ciudad": g.get("city") or "", "isp": g.get("isp") or "",
            "asn": g.get("as") or "", "actor": f["adversaries"], "fuente": f["sources"], "tags": f["tags"],
            "creado": f["created_at"], "primicia": primicia,
        })
    ips.sort(key=lambda x: x["creado"], reverse=True)

    # 2. Eventos en Colombia por departamento
    colombia = []
    incidentes = leer_csv(ARCHIVO_INCIDENTES, ("n",))
    if incidentes:
        meses = sorted({f["mes"] for f in incidentes})
        ventana, ultimo = meses[-3:], meses[-1]
        por_depto: dict[str, dict] = defaultdict(lambda: {"n": 0, "ultimo": 0, "graves": 0, "tax": Counter(), "sector": Counter()})
        for f in incidentes:
            if f["mes"] not in ventana:
                continue
            d = por_depto[clave_depto(f["departamento"])]
            d["n"] += f["n"]
            d["ultimo"] += f["n"] if f["mes"] == ultimo else 0
            d["graves"] += f["n"] if f["importancia"] in ("Grave", "Muy grave") else 0
            d["tax"][f["taxonomia"]] += f["n"]
            d["sector"][f["sector"]] += f["n"]
        for depto, d in por_depto.items():
            if depto not in COORDENADAS_DEPTOS:
                continue
            lat, lng = COORDENADAS_DEPTOS[depto]
            colombia.append({
                "tipo": "incidente", "depto": depto.title(), "lat": lat, "lng": lng, "n": d["n"],
                "graves": d["graves"], "periodo": f"{ventana[0]} a {ultimo}", "ultimo_mes": ultimo,
                "en_ultimo_mes": d["ultimo"], "top": d["tax"].most_common(3), "sectores": d["sector"].most_common(3),
                "primicia": d["ultimo"] > 0,
            })

    delitos = leer_csv(ARCHIVO_DELITOS, ("casos",))
    if delitos:
        ultimo = max(f["mes"] for f in delitos)
        por_depto2: dict[str, Counter] = defaultdict(Counter)
        for f in delitos:
            if f["mes"] == ultimo:
                por_depto2[clave_depto(f["departamento"])][etiqueta_conducta(f["conducta"])] += f["casos"]
        for depto, conductas in por_depto2.items():
            if depto not in COORDENADAS_DEPTOS:
                continue
            lat, lng = COORDENADAS_DEPTOS[depto]
            colombia.append({
                "tipo": "delito", "depto": depto.title(), "lat": lat, "lng": lng + 0.35,
                "n": sum(conductas.values()), "periodo": ultimo, "top": conductas.most_common(3), "primicia": False,
            })

    primicias = [x for x in ips if x["primicia"]]
    return {
        "generado": ahora(), "ips": ips, "colombia": colombia,
        "resumen": {
            "ips": len(ips), "primicias": len(primicias), "paises": len({x["cc"] for x in ips}),
            "actores": len({x["actor"] for x in ips if x["actor"] != "Actor no Asociado"}),
            "desde": f"{marca_anterior[:16].replace('T', ' ')} UTC" if marca_anterior else f"los últimos {DIAS_PRIMICIA} días",
            "paises_primicia": Counter(x["pais"] for x in primicias).most_common(8),
            "actores_primicia": Counter(x["actor"] for x in primicias if x["actor"] != "Actor no Asociado").most_common(8),
        },
        "alerta": ARCHIVO_ALERTA.read_text(encoding="utf-8") if ARCHIVO_ALERTA.exists() else "",
        "lote": estado.get("ultimo_lote", {}),
    }


def escribir_primicias(g: dict[str, Any]) -> None:
    """Versión compacta para el agente: lo nuevo, sin los miles de puntos del globo."""
    resumen = {
        "generado": g["generado"], "resumen": g["resumen"],
        "ip_primicia": [{k: x[k] for k in ("ip", "pais", "ciudad", "isp", "asn", "actor", "creado")}
                        for x in g["ips"] if x["primicia"]][:40],
        "incidentes_colcert_por_depto": sorted(
            ({k: x.get(k) for k in ("depto", "periodo", "n", "en_ultimo_mes", "ultimo_mes", "graves", "top", "sectores")}
             for x in g["colombia"] if x["tipo"] == "incidente"), key=lambda x: x["n"], reverse=True)[:10],
        "delitos_ultimo_mes_por_depto": sorted(
            ({k: x.get(k) for k in ("depto", "periodo", "n", "top")}
             for x in g["colombia"] if x["tipo"] == "delito"), key=lambda x: x["n"], reverse=True)[:10],
        "cobertura": (
            f"La base local de indicadores no es el dataset completo: tiene la carga inicial "
            f"(los últimos {DIAS_IOC_INICIAL} días antes de la primera corrida) más lo que trajo cada lote. "
            "Para cifras históricas, consulta el dataset 8zmi-ic7j. Los incidentes cubren los últimos "
            "3 meses con datos y los delitos el último mes publicado, que puede estar incompleto."
        ),
    }
    ARCHIVO_PRIMICIAS.write_text(json.dumps(resumen, ensure_ascii=False, indent=1), encoding="utf-8")


def generar_globo(g: dict[str, Any]) -> None:
    datos = json.dumps(g, ensure_ascii=False).replace("</", "<\\/")
    ARCHIVO_GLOBO.write_text(PLANTILLA_GLOBO.replace("__DATOS__", datos), encoding="utf-8")


def correr_agente() -> None:
    """Pide al agente una alerta corta sobre las novedades (gasta créditos de Anthropic)."""
    if not MISION_ALERTA.exists():
        log(f"Agente: no encuentro {MISION_ALERTA.name}.")
        return
    if not os.environ.get("ANTHROPIC_API_KEY"):
        log("Agente: falta ANTHROPIC_API_KEY en .env; se omite el análisis.")
        return
    entorno = {
        **os.environ, "PYTHONIOENCODING": "utf-8",
        "PRESUPUESTO_USD": os.environ.get("CIBER_PRESUPUESTO_AGENTE", "0.5"),
        "MAX_TURNOS": os.environ.get("CIBER_TURNOS_AGENTE", "15"),
    }
    log(f"Agente: analizando novedades (tope US${entorno['PRESUPUESTO_USD']}, {entorno['MAX_TURNOS']} turnos)…")
    inicio = time.time()
    try:
        r = subprocess.run([sys.executable, str(RAIZ / "agente.py"), str(MISION_ALERTA), "--sin-chat"],
                           cwd=RAIZ, env=entorno, capture_output=True, text=True, encoding="utf-8",
                           errors="replace", timeout=900)
    except subprocess.TimeoutExpired:
        log("Agente: se pasó de 15 minutos y se detuvo.")
        return
    with ARCHIVO_LOG.open("a", encoding="utf-8") as f:
        f.write((r.stdout or "")[-15000:] + (r.stderr or "")[-3000:] + "\n")
    fin = next((l for l in reversed((r.stdout or "").splitlines()) if l.startswith("=== Fin")), "sin resumen")
    log(f"Agente: {fin}")
    if ARCHIVO_ALERTA.exists() and ARCHIVO_ALERTA.stat().st_mtime >= inicio:
        CARPETA_ALERTAS.mkdir(exist_ok=True)
        shutil.copy2(ARCHIVO_ALERTA, CARPETA_ALERTAS / f"alerta_{datetime.now():%Y%m%d_%H%M%S}.md")
        log(f"Alerta: {ARCHIVO_ALERTA.relative_to(RAIZ)}")


PLANTILLA_GLOBO = r"""<!doctype html>
<html lang="es">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Globo de amenazas</title>
<script src="https://cdn.jsdelivr.net/npm/globe.gl@2.32.0/dist/globe.gl.min.js"></script>
<style>
  :root {
    --fondo: #050913; --panel: #0d1526; --panel-2: #131e35; --borde: #1f2c47;
    --texto: #e2e8f0; --suave: #8b9bb8; --acento: #22d3ee; --alerta: #f43f5e; --morado: #a78bfa;
  }
  * { box-sizing: border-box; }
  html, body { margin: 0; height: 100%; }
  body { background: var(--fondo); color: var(--texto); overflow-x: hidden;
         font: 14px/1.45 system-ui, -apple-system, "Segoe UI", Roboto, sans-serif; }
  header { display: flex; flex-wrap: wrap; gap: 12px; align-items: center; justify-content: space-between;
           padding: 12px 16px; border-bottom: 1px solid var(--borde); background: rgba(13,21,38,.85); }
  h1 { margin: 0; font-size: 18px; } h1 span { color: var(--acento); }
  .sub { color: var(--suave); font-size: 12px; }
  a { color: var(--acento); }
  .vista { display: grid; grid-template-columns: minmax(0, 1fr); }
  .vista > * { min-width: 0; }
  #lienzo canvas { max-width: 100%; }
  @media (min-width: 980px) { .vista { grid-template-columns: minmax(0, 1fr) 400px; height: calc(100vh - 62px); } }
  @media (max-width: 480px) { .kpis { grid-template-columns: repeat(2, 1fr); } .leyenda { display: none; } }
  #globo { position: relative; height: 62vh; min-height: 360px; overflow: hidden; }
  @media (min-width: 980px) { #globo { height: 100%; } }
  #lienzo { position: absolute; inset: 0; }
  .leyenda { position: absolute; left: 12px; bottom: 12px; z-index: 2; background: rgba(13,21,38,.85);
             border: 1px solid var(--borde); border-radius: 10px; padding: 10px 12px; font-size: 12px; max-width: 290px; }
  .leyenda div { display: flex; align-items: center; gap: 8px; margin: 2px 0; }
  .bola { width: 10px; height: 10px; border-radius: 50%; flex: none; }
  .vivo { position: absolute; right: 12px; top: 12px; z-index: 2; display: flex; gap: 8px; align-items: center;
          background: rgba(13,21,38,.85); border: 1px solid var(--borde); border-radius: 999px; padding: 4px 12px; font-size: 12px; }
  .pulso { width: 8px; height: 8px; border-radius: 50%; background: var(--alerta); animation: pulso 1.4s infinite; }
  @keyframes pulso { 0% { box-shadow: 0 0 0 0 rgba(244,63,94,.7); } 100% { box-shadow: 0 0 0 10px rgba(244,63,94,0); } }
  aside { background: var(--panel); border-left: 1px solid var(--borde); overflow-y: auto; padding: 14px 16px 24px; }
  .kpis { display: grid; grid-template-columns: repeat(4, 1fr); gap: 8px; margin-bottom: 12px; }
  .kpi { background: var(--panel-2); border: 1px solid var(--borde); border-radius: 10px; padding: 8px; text-align: center; }
  .kpi b { display: block; font-size: 20px; font-variant-numeric: tabular-nums; }
  .kpi span { color: var(--suave); font-size: 11px; }
  .kpi.rojo b { color: var(--alerta); }
  h2 { font-size: 12px; text-transform: uppercase; letter-spacing: .6px; color: var(--suave); margin: 16px 0 8px; }
  .filtros { display: flex; flex-wrap: wrap; gap: 6px; }
  .filtros label { display: inline-flex; gap: 6px; align-items: center; background: var(--panel-2);
                   border: 1px solid var(--borde); border-radius: 999px; padding: 4px 10px; font-size: 12px; cursor: pointer; }
  input[type=search] { width: 100%; margin-top: 8px; background: var(--panel-2); color: var(--texto);
                       border: 1px solid var(--borde); border-radius: 8px; padding: 8px 10px; font: inherit; }
  .detalle { background: var(--panel-2); border: 1px solid var(--borde); border-radius: 10px; padding: 12px; }
  .detalle .titulo { font-size: 16px; font-weight: 700; font-family: ui-monospace, Consolas, monospace; word-break: break-all; }
  .detalle dl { display: grid; grid-template-columns: auto 1fr; gap: 2px 10px; margin: 8px 0; font-size: 13px; }
  .detalle dt { color: var(--suave); } .detalle dd { margin: 0; word-break: break-word; }
  .botones { display: flex; flex-wrap: wrap; gap: 6px; margin-top: 8px; }
  .botones a, .botones button { font: inherit; font-size: 12px; color: var(--texto); background: #1a2744; border: 1px solid var(--borde);
                                border-radius: 6px; padding: 4px 10px; text-decoration: none; cursor: pointer; }
  .aviso { color: var(--suave); font-size: 11px; margin-top: 6px; }
  ul.feed { list-style: none; margin: 0; padding: 0; }
  .feed li { padding: 8px 10px; border: 1px solid transparent; border-radius: 8px; cursor: pointer; display: grid;
             grid-template-columns: auto 1fr; gap: 2px 10px; align-items: center; }
  .feed li:hover, .feed li.activo { background: var(--panel-2); border-color: var(--borde); }
  .feed .linea1 { font-weight: 600; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
  .feed .linea2 { grid-column: 2; color: var(--suave); font-size: 12px; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
  .chip { font-size: 10px; font-weight: 700; border-radius: 4px; padding: 1px 6px; text-transform: uppercase; }
  .chip.ioc { background: rgba(244,63,94,.15); color: var(--alerta); }
  .chip.ioc.viejo { background: rgba(251,146,60,.12); color: #fb923c; }
  .chip.incidente { background: rgba(34,211,238,.15); color: var(--acento); }
  .chip.delito { background: rgba(167,139,250,.15); color: var(--morado); }
  details.alerta { background: rgba(244,63,94,.08); border: 1px solid rgba(244,63,94,.35); border-radius: 10px; padding: 10px 12px; }
  details.alerta summary { cursor: pointer; font-weight: 700; color: var(--alerta); }
  details.alerta .md { font-size: 13px; margin-top: 8px; }
  details.alerta pre { white-space: pre-wrap; word-break: break-all; background: #0a1020; padding: 8px; border-radius: 6px; font-size: 12px; }
  .vacio { color: var(--suave); padding: 12px 0; }
  .falla { position: absolute; inset: 0; display: grid; place-items: center; color: var(--suave); text-align: center; padding: 24px; }
  .tooltip { background: rgba(13,21,38,.95); border: 1px solid var(--borde); border-radius: 8px; padding: 6px 10px; font-size: 12px; }
</style>
</head>
<body>
<header>
  <div>
    <h1>Globo de <span>amenazas</span></h1>
    <div class="sub" id="generado"></div>
  </div>
  <div class="sub"><a href="dashboard_ciber.html">← Volver al dashboard</a></div>
</header>

<div class="vista">
  <div id="globo">
    <div id="lienzo"></div>
    <div class="vivo"><span class="pulso"></span><span id="vivoTexto">Primicias</span></div>
    <div class="leyenda">
      <div><span class="bola" style="background:#f43f5e"></span>IP de indicador nuevo (primicia)</div>
      <div><span class="bola" style="background:#fb923c"></span>IP de indicador anterior</div>
      <div><span class="bola" style="background:#22d3ee"></span>Incidentes ColCERT por departamento</div>
      <div><span class="bola" style="background:#a78bfa"></span>Delitos informáticos por departamento</div>
      <div class="aviso">Los arcos son ilustrativos: el dataset no dice a quién atacó cada IP. La ubicación es la del servidor, no la del atacante.</div>
    </div>
  </div>

  <aside>
    <div class="kpis">
      <div class="kpi rojo"><b id="kPrimicias">0</b><span>primicias</span></div>
      <div class="kpi"><b id="kIps">0</b><span>IP ubicadas</span></div>
      <div class="kpi"><b id="kPaises">0</b><span>países</span></div>
      <div class="kpi"><b id="kActores">0</b><span>actores</span></div>
    </div>

    <div id="alerta"></div>

    <h2>Capas</h2>
    <div class="filtros">
      <label><input type="checkbox" id="fPrimicias"> Solo primicias</label>
      <label><input type="checkbox" id="fIoc" checked> IP</label>
      <label><input type="checkbox" id="fColombia" checked> Colombia</label>
      <label><input type="checkbox" id="fArcos" checked> Arcos</label>
      <label><input type="checkbox" id="fGiro" checked> Rotación</label>
    </div>
    <input type="search" id="buscar" placeholder="Buscar IP, país, actor, ISP o departamento…">

    <h2>Detalle</h2>
    <div class="detalle" id="detalle"><div class="vacio">Haz clic en un punto del globo o en un evento de la lista.</div></div>

    <h2 id="tituloFeed">Eventos</h2>
    <ul class="feed" id="feed"></ul>
  </aside>
</div>

<script id="datos" type="application/json">__DATOS__</script>
<script>
const D = JSON.parse(document.getElementById('datos').textContent);
const IMG = 'https://cdn.jsdelivr.net/npm/three-globe@2.31.0/example/img/';
const DESTINO = { lat: 4.711, lng: -74.072 };  // referencia visual de los arcos: Bogotá
const fmt = n => new Intl.NumberFormat('es-CO').format(n);
const esc = s => String(s ?? '').replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
const $ = id => document.getElementById(id);

const R = D.resumen;
$('generado').textContent = `Actualizado ${D.generado} · primicias: indicadores publicados después de ${R.desde}`;
$('kPrimicias').textContent = fmt(R.primicias); $('kIps').textContent = fmt(R.ips);
$('kPaises').textContent = fmt(R.paises); $('kActores').textContent = fmt(R.actores);
$('vivoTexto').textContent = R.primicias ? `${fmt(R.primicias)} primicias` : 'Sin primicias en el último lote';

// Alerta del agente (Markdown sencillo)
function markdown(md) {
  const bloques = esc(md).split(/```/);
  return bloques.map((b, i) => i % 2 ? `<pre>${b.replace(/^\w*\n/, '')}</pre>` : b
    .replace(/^### (.*)$/gm, '<strong>$1</strong>').replace(/^## (.*)$/gm, '<strong>$1</strong>').replace(/^# (.*)$/gm, '<strong>$1</strong>')
    .replace(/\*\*(.+?)\*\*/g, '<strong>$1</strong>').replace(/`([^`]+)`/g, '<code>$1</code>')
    .replace(/^\s*[-*] (.*)$/gm, '• $1').replace(/\n/g, '<br>')).join('');
}
if (D.alerta) $('alerta').innerHTML = `<details class="alerta" open><summary>Alerta del analista (agente)</summary><div class="md">${markdown(D.alerta)}</div></details>`;

// ---------- Datos de cada capa ----------
const maxCol = Math.max(1, ...D.colombia.map(x => x.n));
D.ips.forEach(x => { x.id = 'ip:' + x.ip; x.color = x.primicia ? '#f43f5e' : '#fb923c'; x.alt = x.primicia ? 0.05 : 0.012; x.radio = x.primicia ? 0.32 : 0.2; });
D.colombia.forEach(x => { x.id = x.tipo + ':' + x.depto; x.color = x.tipo === 'incidente' ? '#22d3ee' : '#a78bfa';
  x.alt = 0.02 + 0.25 * x.n / maxCol; x.radio = 0.35; });

const estado = { primicias: false, ioc: true, colombia: true, arcos: true, texto: '' };
const coincide = x => !estado.texto || [x.ip, x.pais, x.ciudad, x.actor, x.isp, x.asn, x.depto]
  .some(v => v && String(v).toLowerCase().includes(estado.texto));
function visibles() {
  let ips = estado.ioc ? D.ips : [];
  let col = estado.colombia ? D.colombia : [];
  if (estado.primicias) { ips = ips.filter(x => x.primicia); col = col.filter(x => x.primicia); }
  return { ips: ips.filter(coincide), col: col.filter(coincide) };
}

// ---------- Globo ----------
const contenedor = $('lienzo');  // la librería vacía su contenedor: las capas encima van fuera de él
let globo = null;
function etiqueta(x) {
  if (x.tipo === 'ioc') return `<div class="tooltip"><b>${esc(x.ip)}</b><br>${esc(x.ciudad)}${x.ciudad ? ', ' : ''}${esc(x.pais)}<br>${esc(x.actor)}</div>`;
  return `<div class="tooltip"><b>${esc(x.depto)}</b><br>${fmt(x.n)} ${x.tipo === 'incidente' ? 'incidentes' : 'delitos'} · ${esc(x.periodo)}</div>`;
}
try {
  if (!window.Globe) throw new Error('sin librería');
  globo = Globe()(contenedor)
    .globeImageUrl(IMG + 'earth-night.jpg').bumpImageUrl(IMG + 'earth-topology.png').backgroundImageUrl(IMG + 'night-sky.png')
    .atmosphereColor('#22d3ee').atmosphereAltitude(0.18)
    .pointLat('lat').pointLng('lng').pointColor('color').pointAltitude('alt').pointRadius('radio').pointsMerge(false)
    .pointLabel(etiqueta).onPointClick(x => seleccionar(x, true))
    .ringLat('lat').ringLng('lng').ringColor(x => t => x.tipo === 'ioc' ? `rgba(244,63,94,${1 - t})` : `rgba(34,211,238,${1 - t})`)
    .ringMaxRadius(3.5).ringPropagationSpeed(2.2).ringRepeatPeriod(1600)
    .arcStartLat('lat').arcStartLng('lng').arcEndLat(() => DESTINO.lat).arcEndLng(() => DESTINO.lng)
    .arcColor(() => ['rgba(244,63,94,0.85)', 'rgba(34,211,238,0.5)']).arcStroke(0.35)
    .arcDashLength(0.35).arcDashGap(0.25).arcDashInitialGap(() => Math.random()).arcDashAnimateTime(2600)
    .arcAltitudeAutoScale(0.45).arcLabel(x => etiqueta(x));
  const ctrl = globo.controls();
  ctrl.autoRotate = true; ctrl.autoRotateSpeed = 0.45;
  globo.pointOfView({ lat: 12, lng: -45, altitude: 2.3 });
  new ResizeObserver(() => globo.width(contenedor.clientWidth).height(contenedor.clientHeight)).observe(contenedor);
  let reanudar;
  contenedor.addEventListener('pointerdown', () => { ctrl.autoRotate = false; clearTimeout(reanudar);
    reanudar = setTimeout(() => { ctrl.autoRotate = $('fGiro').checked; }, 12000); });
} catch (e) {
  contenedor.insertAdjacentHTML('beforeend', '<div class="falla">No se pudo cargar el globo 3D (revisa tu conexión a internet o que el navegador tenga WebGL).<br>La lista de eventos sigue disponible.</div>');
}

function pintar() {
  const v = visibles();
  if (globo) {
    globo.pointsData([...v.ips, ...v.col]);
    const anillos = [...v.ips.filter(x => x.primicia).slice(0, 60), ...v.col.filter(x => x.primicia)];
    globo.ringsData(anillos);
    const origenArcos = v.ips.some(x => x.primicia) ? v.ips.filter(x => x.primicia) : v.ips;
    globo.arcsData(estado.arcos ? origenArcos.slice(0, 150) : []);
  }
  pintarFeed(v);
}

// ---------- Lista de eventos ----------
function pintarFeed(v) {
  // Primero lo nuevo: IP primicia y departamentos con incidentes en el último mes
  const inc = v.col.filter(x => x.tipo === 'incidente').sort((a, b) => b.en_ultimo_mes - a.en_ultimo_mes || b.n - a.n);
  const items = [...v.ips.filter(x => x.primicia), ...inc.filter(x => x.primicia), ...v.ips.filter(x => !x.primicia),
                 ...inc.filter(x => !x.primicia), ...v.col.filter(x => x.tipo === 'delito').sort((a, b) => b.n - a.n)];
  $('tituloFeed').textContent = `Eventos (${fmt(items.length)})`;
  const mostrar = items.slice(0, 300);
  $('feed').innerHTML = mostrar.length ? mostrar.map((x, i) => {
    if (x.tipo === 'ioc') return `<li data-i="${i}"><span class="chip ioc ${x.primicia ? '' : 'viejo'}">${x.primicia ? 'Nuevo' : 'IP'}</span>
      <span class="linea1">${esc(x.ip)} · ${esc(x.pais)}</span><span class="linea2">${esc(x.actor)} · ${esc(x.creado.slice(0, 10))} · ${esc(x.isp)}</span></li>`;
    const que = x.tipo === 'incidente' ? `${fmt(x.n)} incidentes (${fmt(x.en_ultimo_mes)} en ${esc(x.ultimo_mes)})` : `${fmt(x.n)} delitos en ${esc(x.periodo)}`;
    return `<li data-i="${i}"><span class="chip ${x.tipo}">${x.tipo === 'incidente' ? 'ColCERT' : 'Delitos'}</span>
      <span class="linea1">${esc(x.depto)}</span><span class="linea2">${que} · ${esc((x.top[0] || [''])[0])}</span></li>`;
  }).join('') + (items.length > 300 ? `<li class="vacio">… y ${fmt(items.length - 300)} más. Usa la búsqueda para filtrar.</li>` : '')
  : '<li class="vacio">No hay eventos con estos filtros.</li>';
  $('feed').querySelectorAll('li[data-i]').forEach(li => li.addEventListener('click', () => seleccionar(mostrar[+li.dataset.i], true)));
}

function seleccionar(x, volar) {
  document.querySelectorAll('.feed li').forEach(li => li.classList.remove('activo'));
  if (globo && volar) {
    globo.controls().autoRotate = false;
    globo.pointOfView({ lat: x.lat, lng: x.lng, altitude: x.tipo === 'ioc' ? 1.1 : 0.9 }, 1400);
  }
  if (x.tipo === 'ioc') {
    const ip = encodeURIComponent(x.ip);
    $('detalle').innerHTML = `<div class="titulo">${esc(x.ip)}</div>
      <dl><dt>Estado</dt><dd>${x.primicia ? '<span class="chip ioc">Primicia</span>' : 'Indicador anterior'}</dd>
      <dt>Ubicación</dt><dd>${esc(x.ciudad)}${x.ciudad ? ', ' : ''}${esc(x.pais)} (${esc(x.cc)})</dd>
      <dt>Proveedor</dt><dd>${esc(x.isp)}</dd><dt>ASN</dt><dd>${esc(x.asn)}</dd>
      <dt>Actor</dt><dd>${esc(x.actor)}</dd><dt>Etiquetas</dt><dd>${esc(x.tags)}</dd>
      <dt>Fuente</dt><dd>${esc(x.fuente)}</dd><dt>Creado</dt><dd>${esc(x.creado.replace('T', ' '))}</dd></dl>
      <div class="botones"><button id="copiar">Copiar IP</button>
        <a href="https://www.abuseipdb.com/check/${ip}" target="_blank" rel="noopener">AbuseIPDB</a>
        <a href="https://www.virustotal.com/gui/ip-address/${ip}" target="_blank" rel="noopener">VirusTotal</a>
        <a href="https://www.shodan.io/host/${ip}" target="_blank" rel="noopener">Shodan</a></div>
      <div class="aviso">Ubicación aproximada del servidor (ip-api.com). Puede ser una VPS, proxy o equipo comprometido: no identifica al atacante.</div>`;
    $('copiar').onclick = () => navigator.clipboard?.writeText(x.ip).then(() => { $('copiar').textContent = 'Copiada ✓'; });
  } else {
    const lista = (x.top || []).map(([k, n]) => `${esc(k)} (${fmt(n)})`).join('<br>');
    const extra = x.tipo === 'incidente'
      ? `<dt>Último mes</dt><dd>${fmt(x.en_ultimo_mes)} en ${esc(x.ultimo_mes)}</dd><dt>Graves</dt><dd>${fmt(x.graves)} graves o muy graves</dd>
         <dt>Sectores</dt><dd>${(x.sectores || []).map(([k, n]) => `${esc(k)} (${fmt(n)})`).join('<br>')}</dd>` : '';
    $('detalle').innerHTML = `<div class="titulo" style="font-family:inherit">${esc(x.depto)}</div>
      <dl><dt>Fuente</dt><dd>${x.tipo === 'incidente' ? 'ColCERT, gestión de incidentes (agi2-ekag)' : 'Delitos informáticos, Policía (4v6r-wu98)'}</dd>
      <dt>Periodo</dt><dd>${esc(x.periodo)}</dd><dt>Total</dt><dd>${fmt(x.n)}</dd>${extra}
      <dt>${x.tipo === 'incidente' ? 'Taxonomía' : 'Conductas'}</dt><dd>${lista}</dd></dl>
      <div class="aviso">Ubicado en la capital del departamento; los datos no traen dirección exacta.</div>`;
  }
}

// ---------- Controles ----------
$('fPrimicias').onchange = e => { estado.primicias = e.target.checked; pintar(); };
$('fIoc').onchange = e => { estado.ioc = e.target.checked; pintar(); };
$('fColombia').onchange = e => { estado.colombia = e.target.checked; pintar(); };
$('fArcos').onchange = e => { estado.arcos = e.target.checked; pintar(); };
$('fGiro').onchange = e => { if (globo) globo.controls().autoRotate = e.target.checked; };
let espera; $('buscar').oninput = e => { clearTimeout(espera); espera = setTimeout(() => { estado.texto = e.target.value.trim().toLowerCase(); pintar(); }, 200); };

pintar();
</script>
</body>
</html>
"""


# =========================================================================== #
# 7. EL LOTE
# =========================================================================== #


def generar_paginas(estado: dict) -> dict[str, Any]:
    generar_dashboard(estado)
    globo = datos_globo(estado)
    generar_globo(globo)
    return globo


def correr_lote(forzar: bool, con_agente: bool, probar_agente: bool = False) -> int:
    CARPETA.mkdir(parents=True, exist_ok=True)
    estado = json.loads(ARCHIVO_ESTADO.read_text(encoding="utf-8")) if ARCHIVO_ESTADO.exists() else {}
    log("Inicio del lote" + (" (forzado)" if forzar else ""))

    pasos = [
        (DELITOS, lambda c: procesar_mensual(c, estado, DELITOS, ARCHIVO_DELITOS, CAMPOS_DELITOS,
                                             traer_delitos, "casos", "conducta", forzar)),
        (INCIDENTES, lambda c: procesar_mensual(c, estado, INCIDENTES, ARCHIVO_INCIDENTES, CAMPOS_INCIDENTES,
                                                traer_incidentes, "n", "taxonomia", forzar)),
        (IOC, lambda c: procesar_ioc(c, estado, forzar)),
    ]
    secciones, hubo_cambios, errores = [], False, 0
    with cliente() as c:
        for dataset, paso in pasos:
            try:
                resultado = paso(c)
            except Exception as e:  # una fuente caída no detiene las demás
                errores += 1
                resultado = {"cambios": False, "lineas": [f"Error: {e}. Se reintentará en el próximo lote."]}
            hubo_cambios |= resultado["cambios"]
            secciones.append({"id": dataset, "titulo": FUENTES[dataset], "lineas": resultado["lineas"]})
            log(f"{dataset}: " + " | ".join(resultado["lineas"]).replace("**", ""))

    if hubo_cambios:
        ruta = escribir_novedades(secciones)
        estado["ultimo_lote"] = {"fecha": ahora(), "chequeo": ahora(), "secciones": secciones}
        log(f"Novedades en {ruta.relative_to(RAIZ)}")
    else:
        estado.setdefault("ultimo_lote", {})["chequeo"] = ahora()
        log("Sin novedades en ninguna fuente.")

    ARCHIVO_ESTADO.write_text(json.dumps(estado, ensure_ascii=False, indent=1), encoding="utf-8")
    log(geolocalizar_ioc())

    globo = generar_paginas(estado)
    escribir_primicias(globo)
    log(f"Dashboard: {ARCHIVO_DASHBOARD.relative_to(RAIZ)} | Globo: {ARCHIVO_GLOBO.relative_to(RAIZ)} "
        f"({miles(globo['resumen']['ips'])} IP ubicadas, {miles(globo['resumen']['primicias'])} primicias)")

    if probar_agente or (con_agente and hubo_cambios):
        if probar_agente and not hubo_cambios:
            log("Agente: prueba sobre el último lote guardado (novedades_ultimo.md).")
        correr_agente()
        generar_paginas(estado)  # para que el globo muestre la alerta recién escrita
    elif con_agente:
        log("Agente: sin novedades, no se gasta nada.")
    return 1 if errores == len(pasos) else 0


if __name__ == "__main__":
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except (AttributeError, ValueError):
        pass
    if "--reiniciar" in sys.argv and CARPETA.exists():
        for ruta in (ARCHIVO_ESTADO, ARCHIVO_DELITOS, ARCHIVO_INCIDENTES, ARCHIVO_IOC):
            ruta.unlink(missing_ok=True)
        shutil.rmtree(CARPETA_NOVEDADES, ignore_errors=True)
        print("Base local reiniciada: el próximo lote hace la carga inicial.")
    sys.exit(correr_lote(forzar="--forzar" in sys.argv, con_agente="--con-agente" in sys.argv,
                         probar_agente="--probar-agente" in sys.argv))
