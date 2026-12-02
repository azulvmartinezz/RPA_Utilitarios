"""Barrido de tags de Supramax: busca los que están dados de alta en la unidad
equivocada. SOLO LECTURA: no escribe en el portal, ni en la base, ni en
BigQuery. El resultado es un Excel para revisarlo a ojo.

POR QUÉ

El 2026-12-01 se encontró que el TAG dado de alta en Supramax como AU-159
(Petroplazas) es el que trae pegado la CA-143 (Abastecedora): las cargas de la
CA-143 se le cuentan a la AU-159. La conciliación lo delató por rendimiento
(0.38 km/L), pero el portal es la fuente de los tags y `supramax_reconocer_tags`
copia lo que dice, así que en CV el error queda igual.

LAS SEÑALES

1. TAG repetido: el mismo identificador en dos vehículos o dos cuentas.
2. Económico repetido: el mismo económico en dos vehículos del portal.
3. TAG cruzado con CV: el tag que el portal tiene en la unidad X está
   capturado en CV en la tarjeta de otra unidad Y.
4. GPS: dónde estaba la unidad (FleetUp) a la hora de cada carga, contra dónde
   está la estación. La ubicación de la estación no la tenemos: se calcula como
   la mediana de las posiciones de TODAS las cargas hechas ahí, que en su
   mayoría son legítimas. Una unidad que «carga» a decenas de km de la
   estación una y otra vez no es la que cargó.
5. Rendimiento: km del GPS ÷ litros cargados en el periodo.
6. Chofer: el nombre que el portal trae del vehículo contra el asignado en CV.

USO

    .venv/bin/python -m scripts.supramax_barrido_tags --desde 2026-09-01 --hasta 2026-11-30
    # vuelve a analizar sin volver a raspar el portal:
    .venv/bin/python -m scripts.supramax_barrido_tags --cache /ruta/cargas.json
"""

from __future__ import annotations

import argparse
import base64
import datetime as dt
import json
import math
import os
import re
import statistics
import sys
import unicodedata
from collections import defaultdict

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from dotenv import load_dotenv  # noqa: E402

from jobs_programados.supramax_consumos_http import (  # noqa: E402
    UTC_MENOS_7,
    _epoch_mazatlan,
    _tramos,
    deserializar_php,
)
from shared.credenciales import resolver_cuentas  # noqa: E402
from shared.db import conectar_postgres  # noqa: E402
from shared.supramax_http import entrar, nueva_sesion, salir, url_base  # noqa: E402

load_dotenv()

TIPOS_TARJETA_SUPRAMAX = (5, 1)
DATASET = "innovacion-futuro.flota"

# Una carga cuenta para el GPS si la unidad tiene un viaje que termina o
# empieza a menos de esto de la hora de la carga.
MINUTOS_GPS = 45
# Lejos de la estación: más de esto ya no es «la estación de al lado».
KM_LEJOS = 5.0


# --------------------------------------------------------------------------
# 1. Portal
# --------------------------------------------------------------------------


def _texto(valor) -> str:
    return str(valor or "").strip()


def raspar_cuenta(cuenta: dict, desde: dt.date, hasta: dt.date) -> list[dict]:
    """Una fila por carga, con los datos del vehículo del portal."""
    nombre = cuenta.get("Empresa", "?")
    sesion = nueva_sesion()
    entrar(sesion, cuenta)
    vistas: dict[str, dict] = {}
    try:
        for inicio, fin in _tramos(desde, hasta):
            respuesta = sesion.get(
                f"{url_base()}intmain.php",
                params={
                    "nd": 2, "re": "ccl", "dvh": 1, "grupo": 0,
                    "dini": _epoch_mazatlan(inicio, False),
                    "dfin": _epoch_mazatlan(fin, True),
                },
                timeout=300,
            )
            html = respuesta.content.decode("latin1")
            if "CONSUMOS DEL PERIODO" not in html and 'name="datos"' not in html:
                raise RuntimeError(f"no devolvió el reporte de {inicio} a {fin}")

            for crudo in re.findall(r'name="datos"\s+value="([^"]+)"', html):
                try:
                    d = deserializar_php(base64.b64decode(crudo).decode("latin1"))
                except Exception:  # noqa: BLE001
                    continue
                for c in ((d or {}).get("consumos") or {}).values():
                    ticket = _texto((c or {}).get("ticket"))
                    estacion = _texto(c.get("estacion"))
                    if not ticket:
                        continue
                    llave = f"{estacion}|{ticket}"
                    if llave in vistas:
                        continue
                    vistas[llave] = {
                        "cuenta": nombre,
                        "razon_social": _texto(d.get("nombre")),
                        "idv": _texto(d.get("idv")),
                        "economico": _texto(d.get("placas")).upper(),
                        "tag": _texto(d.get("identificador")).upper(),
                        "chofer_portal": _texto(d.get("tipo")),
                        "marca": _texto(d.get("marca")),
                        "estacion": estacion,
                        "ticket": ticket,
                        "fh_carga": _texto(c.get("dcfchvta")),
                        "producto": _texto(c.get("producto")).upper(),
                        "litros": float(c.get("cantidad") or 0),
                        "importe": float(c.get("importe") or 0),
                    }
    finally:
        salir(sesion)
    print(f"  {nombre}: {len(vistas)} carga(s)", flush=True)
    return list(vistas.values())


def raspar_todo(desde: dt.date, hasta: dt.date) -> tuple[list[dict], list[str]]:
    cargas, fallidas = [], []
    for cuenta in resolver_cuentas("SUPRAMAX", "SUPRAMAX_CREDENTIALS"):
        try:
            cargas.extend(raspar_cuenta(cuenta, desde, hasta))
        except Exception as error:  # noqa: BLE001
            nombre = cuenta.get("Empresa", "?")
            print(f"  {nombre}: ❌ {error}", flush=True)
            fallidas.append(f"{nombre}: {error}")
    return cargas, fallidas


# --------------------------------------------------------------------------
# 2. Control Vehicular (dev, solo lectura)
# --------------------------------------------------------------------------


def leer_cv() -> tuple[dict[str, dict], dict[str, list[str]]]:
    conexion = conectar_postgres()
    conexion.set_session(readonly=True)
    try:
        cur = conexion.cursor()
        cur.execute(
            """
            SELECT u.id_unidad, upper(trim(u.nu_economico)), e.nb_empresa,
                   us.nb_usuario, u.sn_activo
              FROM unidades u
              LEFT JOIN empresas e ON e.id_empresa = u.id_empresaactual
              LEFT JOIN usuarios us ON us.id_usuario = u.id_usuarioasignado
            """
        )
        unidades = {
            eco: {"id_unidad": i, "empresa_cv": emp or "", "chofer_cv": chofer or "", "activa": act}
            for i, eco, emp, chofer, act in cur.fetchall()
            if eco
        }
        cur.execute(
            """
            SELECT upper(trim(t.nu_foliotarjeta)), upper(trim(u.nu_economico))
              FROM unidades_tarjetas ut
              JOIN tarjetas t ON t.id_empresa = ut.id_empresa AND t.id_tarjeta = ut.id_tarjeta
              JOIN unidades u ON u.id_unidad = ut.id_unidad
             WHERE t.id_tipotarjeta = ANY(%s) AND coalesce(trim(t.nu_foliotarjeta), '') <> ''
            """,
            (list(TIPOS_TARJETA_SUPRAMAX),),
        )
        tags_cv: dict[str, list[str]] = defaultdict(list)
        for tag, eco in cur.fetchall():
            if eco not in tags_cv[tag]:
                tags_cv[tag].append(eco)
        return unidades, tags_cv
    finally:
        conexion.close()


# --------------------------------------------------------------------------
# 3. GPS (BigQuery)
# --------------------------------------------------------------------------


def leer_viajes(desde: dt.date, hasta: dt.date) -> dict[str, list[tuple]]:
    from google.cloud import bigquery

    cliente = bigquery.Client(project="innovacion-futuro")
    consulta = f"""
        SELECT REGEXP_REPLACE(UPPER(TRIM(eco)), r'\\s+', '') AS eco,
               fh_inicio, fh_fin, lat_inicio, lng_inicio, lat_fin, lng_fin, km,
               sn_kmsospechoso
          FROM `{DATASET}.vw_viajes`
         WHERE fecha BETWEEN @desde AND @hasta AND eco IS NOT NULL
    """
    trabajo = cliente.query(
        consulta,
        job_config=bigquery.QueryJobConfig(
            query_parameters=[
                bigquery.ScalarQueryParameter("desde", "DATE", desde - dt.timedelta(days=1)),
                bigquery.ScalarQueryParameter("hasta", "DATE", hasta + dt.timedelta(days=1)),
            ]
        ),
    )
    viajes: dict[str, list[tuple]] = defaultdict(list)
    for f in trabajo.result():
        viajes[f.eco].append(
            (f.fh_inicio, f.fh_fin, f.lat_inicio, f.lng_inicio, f.lat_fin, f.lng_fin,
             float(f.km or 0), bool(f.sn_kmsospechoso))
        )
    for lista in viajes.values():
        lista.sort(key=lambda v: v[0])
    return viajes


def _km(a: tuple[float, float], b: tuple[float, float]) -> float:
    lat1, lng1, lat2, lng2 = map(math.radians, (*a, *b))
    h = (math.sin((lat2 - lat1) / 2) ** 2
         + math.cos(lat1) * math.cos(lat2) * math.sin((lng2 - lng1) / 2) ** 2)
    return 6371 * 2 * math.asin(math.sqrt(h))


def posicion(viajes: list[tuple], instante: dt.datetime):
    """Dónde estaba la unidad: el extremo de viaje más cercano en el tiempo.

    Devuelve (lat, lng, minutos de diferencia, en_movimiento). En movimiento es
    que la carga cae DENTRO de un viaje: el GPS dice que iba manejando.
    """
    mejor = None
    for inicio, fin, la_i, ln_i, la_f, ln_f, *_ in viajes:
        if inicio and fin and inicio < instante < fin and (fin - inicio).total_seconds() > 600:
            # Dentro de un viaje de más de 10 min: interpolar no sirve, se
            # toma el extremo más cercano y se marca.
            cerca_ini = abs((instante - inicio).total_seconds())
            cerca_fin = abs((fin - instante).total_seconds())
            if cerca_ini < cerca_fin and la_i:
                return la_i, ln_i, cerca_ini / 60, True
            if la_f:
                return la_f, ln_f, cerca_fin / 60, True
        for momento, la, ln in ((fin, la_f, ln_f), (inicio, la_i, ln_i)):
            if not momento or la is None or ln is None or (la == 0 and ln == 0):
                continue
            minutos = abs((instante - momento).total_seconds()) / 60
            if mejor is None or minutos < mejor[2]:
                mejor = (la, ln, minutos, False)
    return mejor


# --------------------------------------------------------------------------
# 4. Análisis
# --------------------------------------------------------------------------


def _norm(texto: str) -> set[str]:
    limpio = unicodedata.normalize("NFKD", texto or "").encode("ascii", "ignore").decode().upper()
    return {p for p in re.findall(r"[A-Z]{3,}", limpio)}


def _instante(fh: str) -> dt.datetime | None:
    try:
        return dt.datetime.strptime(fh[:19], "%Y-%m-%d %H:%M:%S").replace(tzinfo=UTC_MENOS_7)
    except ValueError:
        return None


def analizar(cargas, unidades, tags_cv, viajes):
    # --- posición de cada carga
    for c in cargas:
        c["eco_norm"] = re.sub(r"\s+", "", c["economico"])
        instante = _instante(c["fh_carga"])
        pos = posicion(viajes.get(c["eco_norm"], []), instante) if instante else None
        if pos and pos[2] <= MINUTOS_GPS:
            c["gps_lat"], c["gps_lng"], c["gps_min"], c["gps_mov"] = pos
        else:
            c["gps_lat"] = c["gps_lng"] = None
            c["gps_min"] = round(pos[2]) if pos else None
            c["gps_mov"] = None

    # --- ubicación de cada estación: mediana de las posiciones de sus cargas
    por_estacion = defaultdict(list)
    for c in cargas:
        if c["gps_lat"] is not None and not c["gps_mov"]:
            por_estacion[c["estacion"]].append((c["gps_lat"], c["gps_lng"]))
    estaciones = {}
    for est, puntos in por_estacion.items():
        if len(puntos) >= 3:
            centro = (statistics.median(p[0] for p in puntos), statistics.median(p[1] for p in puntos))
            cerca = sum(1 for p in puntos if _km(p, centro) <= KM_LEJOS)
            estaciones[est] = {"centro": centro, "n": len(puntos), "consenso": cerca / len(puntos)}

    for c in cargas:
        est = estaciones.get(c["estacion"])
        if c["gps_lat"] is not None and est and est["consenso"] >= 0.5:
            c["km_estacion"] = round(_km((c["gps_lat"], c["gps_lng"]), est["centro"]), 1)
        else:
            c["km_estacion"] = None

    # --- por vehículo del portal (cuenta + idv)
    vehiculos: dict[tuple, dict] = {}
    for c in cargas:
        v = vehiculos.setdefault((c["cuenta"], c["idv"]), {
            "cuenta": c["cuenta"], "idv": c["idv"], "economico": c["economico"],
            "eco_norm": c["eco_norm"], "tag": c["tag"], "chofer_portal": c["chofer_portal"],
            "marca": c["marca"], "cargas": 0, "litros": 0.0, "importe": 0.0,
            "gps_revisadas": 0, "gps_lejos": 0, "lejos_detalle": [],
        })
        v["cargas"] += 1
        v["litros"] += c["litros"]
        v["importe"] += c["importe"]
        if c["km_estacion"] is not None:
            v["gps_revisadas"] += 1
            if c["km_estacion"] > KM_LEJOS:
                v["gps_lejos"] += 1
                v["lejos_detalle"].append(f"{c['fh_carga'][:16]} a {c['km_estacion']} km")

    por_tag = defaultdict(set)
    por_eco = defaultdict(set)
    for v in vehiculos.values():
        if v["tag"]:
            por_tag[v["tag"]].add((v["cuenta"], v["economico"]))
        por_eco[v["eco_norm"]].add((v["cuenta"], v["idv"], v["tag"]))

    km_por_eco = defaultdict(float)
    for eco, lista in viajes.items():
        km_por_eco[eco] = sum(v[6] for v in lista if not v[7])

    litros_por_eco = defaultdict(float)
    for v in vehiculos.values():
        litros_por_eco[v["eco_norm"]] += v["litros"]

    filas = []
    for v in vehiculos.values():
        senales, peso = [], 0
        cv = unidades.get(v["eco_norm"])

        otros = por_tag[v["tag"]] - {(v["cuenta"], v["economico"])} if v["tag"] else set()
        if otros:
            senales.append("TAG repetido en: " + ", ".join(f"{e} ({c})" for c, e in sorted(otros)))
            peso += 5

        if len(por_eco[v["eco_norm"]]) > 1:
            senales.append(f"Económico en {len(por_eco[v['eco_norm']])} vehículos del portal")
            peso += 2

        en_cv = tags_cv.get(v["tag"], [])
        ajenos = [e for e in en_cv if re.sub(r"\s+", "", e) != v["eco_norm"]]
        if ajenos:
            senales.append("En CV este TAG es de: " + ", ".join(ajenos))
            peso += 4

        if v["gps_revisadas"] and v["gps_lejos"] >= 2 and v["gps_lejos"] / v["gps_revisadas"] >= 0.5:
            senales.append(f"GPS lejos de la estación en {v['gps_lejos']}/{v['gps_revisadas']} cargas")
            peso += 4
        elif v["gps_lejos"]:
            senales.append(f"GPS lejos en {v['gps_lejos']}/{v['gps_revisadas']}")
            peso += 1

        km = km_por_eco.get(v["eco_norm"], 0.0)
        litros = litros_por_eco[v["eco_norm"]]
        rend = km / litros if litros else None
        if litros >= 80 and (rend is None or rend < 2.5):
            senales.append(f"Rendimiento {rend:.2f} km/L" if rend else "Carga sin recorrido en GPS")
            peso += 3 if km > 0 else 1

        if cv is None:
            senales.append("Económico no existe en CV")
            peso += 2
        elif v["chofer_portal"] and cv["chofer_cv"]:
            comunes = _norm(v["chofer_portal"]) & _norm(cv["chofer_cv"])
            if not comunes:
                senales.append("Chofer distinto al asignado en CV")
                peso += 1

        filas.append({
            **{k: v[k] for k in ("cuenta", "idv", "economico", "tag", "chofer_portal", "marca", "cargas")},
            "litros": round(v["litros"], 1),
            "importe": round(v["importe"], 2),
            "km_gps": round(km, 1),
            "rendimiento": round(rend, 2) if rend else None,
            "gps_revisadas": v["gps_revisadas"],
            "gps_lejos": v["gps_lejos"],
            "empresa_cv": cv["empresa_cv"] if cv else "",
            "chofer_cv": cv["chofer_cv"] if cv else "",
            "tag_en_cv": ", ".join(en_cv),
            "puntaje": peso,
            "senales": " · ".join(senales),
            "cargas_lejos": "; ".join(v["lejos_detalle"][:8]),
        })

    filas.sort(key=lambda f: (-f["puntaje"], f["cuenta"], f["economico"]))
    return filas, estaciones


# --------------------------------------------------------------------------
# 5. Excel
# --------------------------------------------------------------------------


def escribir_excel(ruta, filas, cargas, estaciones, fallidas, desde, hasta):
    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Font, PatternFill

    libro = Workbook()

    def hoja(nombre, columnas, renglones, anchos=None):
        h = libro.create_sheet(nombre)
        h.append([c[1] for c in columnas])
        for celda in h[1]:
            celda.font = Font(bold=True, color="FFFFFF")
            celda.fill = PatternFill("solid", fgColor="1F3A5F")
        for r in renglones:
            h.append([r.get(c[0]) for c in columnas])
        for i, c in enumerate(columnas, start=1):
            h.column_dimensions[h.cell(1, i).column_letter].width = c[2]
        h.freeze_panes = "A2"
        h.auto_filter.ref = h.dimensions
        return h

    portada = libro.active
    portada.title = "Léeme"
    sospechosos = [f for f in filas if f["puntaje"] >= 4]
    for linea in [
        "Barrido de tags de Supramax (solo lectura)",
        f"Periodo: {desde} a {hasta}",
        f"Vehículos del portal con cargas: {len(filas)}",
        f"Sospechosos (puntaje ≥ 4): {len(sospechosos)}",
        f"Cargas revisadas: {len(cargas)}; con GPS a ±{MINUTOS_GPS} min: "
        f"{sum(1 for c in cargas if c.get('km_estacion') is not None)}",
        "",
        "Puntaje: TAG repetido 5 · TAG de otra unidad en CV 4 · GPS lejos (≥2 y ≥50 %) 4 ·",
        "rendimiento < 2.5 km/L 3 · económico repetido 2 · económico no existe en CV 2 · chofer distinto 1.",
        f"«Lejos» = más de {KM_LEJOS:.0f} km de la ubicación de la estación, que se calcula como la",
        "mediana de dónde estaban las unidades al cargar ahí.",
        "Nada se corrigió: es para revisar caso por caso.",
        "",
        "Cuentas que no se pudieron leer:" if fallidas else "Se leyeron todas las cuentas.",
        *fallidas,
    ]:
        portada.append([linea])
    portada.column_dimensions["A"].width = 110
    portada["A1"].font = Font(bold=True, size=14)

    columnas = [
        ("puntaje", "Puntaje", 9), ("cuenta", "Cuenta Supramax", 20), ("economico", "Económico portal", 14),
        ("tag", "TAG", 20), ("senales", "Señales", 70), ("idv", "idv", 9),
        ("chofer_portal", "Chofer portal", 28), ("chofer_cv", "Asignado en CV", 28),
        ("empresa_cv", "Empresa en CV", 18), ("tag_en_cv", "Unidad(es) con ese TAG en CV", 18),
        ("cargas", "Cargas", 8), ("litros", "Litros", 10), ("importe", "Importe", 12),
        ("km_gps", "Km GPS", 10), ("rendimiento", "km/L", 8),
        ("gps_revisadas", "Cargas con GPS", 10), ("gps_lejos", "Lejos", 7),
        ("cargas_lejos", "Cargas lejos (fecha, distancia)", 60), ("marca", "Marca", 14),
    ]
    h = hoja("Sospechosos", columnas, sospechosos)
    for fila in h.iter_rows(min_row=2):
        fila[4].alignment = Alignment(wrap_text=True, vertical="top")
    hoja("Todos los vehículos", columnas, filas)

    hoja("Cargas", [
        ("cuenta", "Cuenta", 18), ("economico", "Económico", 12), ("tag", "TAG", 20),
        ("fh_carga", "Fecha", 18), ("estacion", "Estación", 9), ("ticket", "Ticket", 10),
        ("producto", "Producto", 10), ("litros", "Litros", 9), ("importe", "Importe", 10),
        ("gps_min", "Min. al GPS", 10), ("gps_mov", "Iba manejando", 10),
        ("km_estacion", "Km a la estación", 12), ("gps_lat", "Lat GPS", 11), ("gps_lng", "Lng GPS", 11),
    ], sorted(cargas, key=lambda c: (c["economico"], c["fh_carga"])))

    hoja("Estaciones", [
        ("estacion", "Estación", 10), ("lat", "Lat (calculada)", 14), ("lng", "Lng (calculada)", 14),
        ("n", "Cargas con GPS", 12), ("consenso", f"% a ≤{KM_LEJOS:.0f} km del centro", 18),
    ], [
        {"estacion": e, "lat": round(d["centro"][0], 5), "lng": round(d["centro"][1], 5),
         "n": d["n"], "consenso": round(d["consenso"] * 100)}
        for e, d in sorted(estaciones.items())
    ])
    libro.save(ruta)


def main() -> int:
    lector = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    lector.add_argument("--desde", default="2026-09-01")
    lector.add_argument("--hasta", default=dt.datetime.now(UTC_MENOS_7).date().isoformat())
    lector.add_argument("--cache", help="JSON de cargas ya raspadas; si no existe, se crea")
    lector.add_argument("--salida", default=os.path.expanduser("~/Downloads/Barrido_tags_Supramax.xlsx"))
    args = lector.parse_args()
    desde, hasta = dt.date.fromisoformat(args.desde), dt.date.fromisoformat(args.hasta)

    if args.cache and os.path.exists(args.cache):
        with open(args.cache, encoding="utf-8") as f:
            guardado = json.load(f)
        cargas, fallidas = guardado["cargas"], guardado["fallidas"]
        print(f"Cargas leídas del cache: {len(cargas)}")
    else:
        print(f"Raspando Supramax de {desde} a {hasta}…", flush=True)
        cargas, fallidas = raspar_todo(desde, hasta)
        if args.cache:
            with open(args.cache, "w", encoding="utf-8") as f:
                json.dump({"cargas": cargas, "fallidas": fallidas}, f, ensure_ascii=False)

    print("Leyendo CV y GPS…", flush=True)
    unidades, tags_cv = leer_cv()
    viajes = leer_viajes(desde, hasta)
    filas, estaciones = analizar(cargas, unidades, tags_cv, viajes)
    escribir_excel(args.salida, filas, cargas, estaciones, fallidas, desde, hasta)

    print(f"\nListo: {args.salida}")
    print(f"Vehículos: {len(filas)} · sospechosos: {sum(1 for f in filas if f['puntaje'] >= 4)}")
    for f in filas[:25]:
        if f["puntaje"] < 4:
            break
        print(f"  [{f['puntaje']}] {f['cuenta']:<20} {f['economico']:<9} {f['tag']:<18} {f['senales']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
