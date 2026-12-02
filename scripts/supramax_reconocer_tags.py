"""Reconoce los TAG reales de Supramax cruzando por económico, y homologa
`tarjetas.nu_foliotarjeta` cuando difiere de lo que el portal reporta hoy.

POR QUÉ HACE FALTA ESTO

La primera corrida real de `supramax_saldos_rpa.py` (2026-09-16) confirmó que
`tarjetas.nu_foliotarjeta` (para `id_tipotarjeta IN (5, 1)`) no cruza contra
el TAG que el portal reporta hoy para 0 de ~500 vehículos: 19/19 cuentas
loguearon bien, pero el cruce por tag/idv no encontró nada. El tag que
tenemos capturado (de una carga manual, ver `db/datos/007_tarjetas.sql`) está
desactualizado, no el criterio de cruce en sí.

CÓMO SE RECONOCE SIN CONFIAR EN EL TAG

El portal rotula "Placas" a la columna que, mirando los valores reales
(`AU-057`, `CA-044`, `25ENE`...), en realidad trae el ECONÓMICO -- el mismo
formato que `unidades.nu_economico`, no una placa vehicular. Cruzando por ahí
en vez de por tag se puede comparar, unidad por unidad, el tag que Supramax
reporta HOY contra el que tenemos guardado, sin depender de que el tag viejo
siga siendo válido.

REPORTE PRIMERO, ESCRITURA SOLO CON --aplicar

Por default este script NO escribe nada: imprime un reporte de qué unidades
cruzaron limpio, cuáles necesitan que se actualice el tag, cuáles no tienen
ninguna tarjeta Supramax/Petroil Pay asignada todavía, cuáles son ambiguas
(more de una tarjeta candidata) y cuáles trae el portal pero no se reconocen
en nuestra base. Homologar `tarjetas.nu_foliotarjeta` es una escritura sobre
datos de producción compartidos con Ticket Car y el resto del sistema -- se
corre primero en modo lectura, se revisa el reporte a ojo, y solo se aplica
con la bandera explícita.

Reusa el scraping de `supramax_saldos_rpa.py` (`_procesar_cuenta`, el mismo
pool de `shared/pool_navegadores.py`) -- no hay una segunda implementación
del login ni del parseo de la tabla, solo un cruce distinto sobre las mismas
filas.
"""

from __future__ import annotations

import argparse
import json
import os
import sys

from dotenv import load_dotenv

from jobs_programados.supramax_saldos_rpa import (
    TIPOS_TARJETA_SUPRAMAX,
    _asegurar_tarjeta_prestacion,
    _es_prestacion,
    _leer_cuentas,
    _resolver_id_empresa_cuenta,
)
from shared.credenciales import resolver_cuentas
from shared.db import conectar_postgres

load_dotenv()


def _mapa_unidades_por_economico(cursor) -> dict[str, int]:
    cursor.execute("SELECT id_unidad, nu_economico FROM unidades")
    mapa: dict[str, int] = {}
    for id_unidad, economico in cursor.fetchall():
        clave = (economico or "").strip().upper()
        if clave:
            mapa[clave] = id_unidad
    return mapa


def _mapa_tarjetas_por_unidad(cursor) -> dict[int, list[tuple[int, int, str]]]:
    cursor.execute(
        """
        SELECT ut.id_unidad, t.id_empresa, t.id_tarjeta, t.nu_foliotarjeta
          FROM unidades_tarjetas ut
          JOIN tarjetas t ON t.id_empresa = ut.id_empresa AND t.id_tarjeta = ut.id_tarjeta
         WHERE t.id_tipotarjeta = ANY(%s)
        """,
        (list(TIPOS_TARJETA_SUPRAMAX),),
    )
    mapa: dict[int, list[tuple[int, int, str]]] = {}
    for id_unidad, id_empresa, id_tarjeta, folio in cursor.fetchall():
        mapa.setdefault(id_unidad, []).append((id_empresa, id_tarjeta, (folio or "").strip()))
    return mapa


def _scrapear_todas_las_cuentas() -> list[tuple[str, dict]]:
    """El listado de créditos de cada cuenta (económico, tag, idv), por HTTP.

    Es la misma lectura que `supramax_saldos_rpa` desde que dejó Chrome
    (2026-11): antes este script llamaba a la versión con Selenium, cuya firma
    ya no existe, y cada cuenta tronaba con un TypeError que el resumen
    reportaba como «0 en todo».
    """
    cuentas = resolver_cuentas("SUPRAMAX", "SUPRAMAX_CREDENTIALS")
    if not cuentas:
        return []

    print(f"Reconociendo tags de Supramax: {len(cuentas)} cuenta(s), por HTTP.")

    salida = []
    for resultado in _leer_cuentas(cuentas):
        empresa_nombre = resultado.cuenta.get("Empresa", "?")
        if resultado.error:
            ultima = resultado.error.strip().splitlines()[-1]
            print(f"❌ Cuenta {empresa_nombre} falló: {ultima}")
            continue
        datos = resultado.resultado or {}
        if not datos.get("login_ok"):
            print(f"⚠️ Login rechazado para {empresa_nombre}: se omite del reconocimiento.")
            continue
        print(f"   {empresa_nombre}: {len(datos.get('filas', []))} vehículo(s)")
        salida.append((empresa_nombre, datos))

    return salida


def _dueños_de_tag(cursor) -> dict[str, set[str]]:
    """Qué unidad(es) tienen hoy cada tag en CV, para no homologar a ciegas."""
    cursor.execute(
        """
        SELECT upper(trim(t.nu_foliotarjeta)), upper(trim(u.nu_economico))
          FROM unidades_tarjetas ut
          JOIN tarjetas t ON t.id_empresa = ut.id_empresa AND t.id_tarjeta = ut.id_tarjeta
          JOIN unidades u ON u.id_unidad = ut.id_unidad
         WHERE t.id_tipotarjeta = ANY(%s) AND coalesce(trim(t.nu_foliotarjeta), '') <> ''
        """,
        (list(TIPOS_TARJETA_SUPRAMAX),),
    )
    dueños: dict[str, set[str]] = {}
    for tag, economico in cursor.fetchall():
        dueños.setdefault(tag, set()).add(economico)
    return dueños


def _escribir_excel(ruta: str, hojas: dict) -> None:
    from openpyxl import Workbook
    from openpyxl.styles import Font, PatternFill

    libro = Workbook()
    libro.remove(libro.active)
    for nombre, (columnas, filas) in hojas.items():
        hoja = libro.create_sheet(nombre[:31])
        hoja.append(columnas)
        for celda in hoja[1]:
            celda.font = Font(bold=True, color="FFFFFF")
            celda.fill = PatternFill("solid", fgColor="1F3A5F")
        for fila in filas:
            hoja.append(list(fila))
        for i in range(1, len(columnas) + 1):
            hoja.column_dimensions[hoja.cell(1, i).column_letter].width = 22
        hoja.column_dimensions[hoja.cell(1, len(columnas)).column_letter].width = 80
        hoja.freeze_panes = "A2"
    libro.save(ruta)


def reconocer(aplicar: bool, excel: str | None = None) -> None:
    por_cuenta = _scrapear_todas_las_cuentas()

    conexion = conectar_postgres()
    try:
        with conexion.cursor() as cursor:
            unidades_por_economico = _mapa_unidades_por_economico(cursor)
            tarjetas_por_unidad = _mapa_tarjetas_por_unidad(cursor)
            dueños_de_tag = _dueños_de_tag(cursor)

        # Un económico en dos vehículos del portal (o en dos cuentas) no dice
        # cuál de los dos tags es el bueno: va a revisión, no se homologa.
        vehiculos_por_economico: dict[str, list[tuple[str, str, str]]] = {}
        for empresa_nombre, datos in por_cuenta:
            for fila in datos.get("filas", []):
                economico = fila["placas"].strip().upper()
                vehiculos_por_economico.setdefault(economico, []).append(
                    (empresa_nombre, fila["idv"], fila["tag"].strip().upper())
                )

        coinciden: list[tuple[str, str]] = []
        para_actualizar: list[tuple[int, int, str, str, str, str]] = []
        sin_tarjeta: list[tuple[str, str, str]] = []
        ambiguas: list[tuple[str, str, list]] = []
        no_reconocidas: list[tuple[str, str]] = []
        # Casos donde homologar movería un tag que CV tiene en OTRA unidad, o
        # el portal repite el económico: se listan y no se escriben.
        conflictos: list[tuple[str, str, str, str, str]] = []
        sin_tag_portal: list[tuple[str, str, str, str]] = []
        # (nombre de cuenta, tag) -- se resuelve el id_empresa y se cataloga
        # solo con --aplicar, ver más abajo.
        prestaciones_detectadas: list[tuple[str, str]] = []

        for empresa_nombre, datos in por_cuenta:
            for fila in datos.get("filas", []):
                economico = fila["placas"].strip().upper()
                tag_portal = fila["tag"].strip().upper()

                id_unidad = unidades_por_economico.get(economico)
                if id_unidad is None:
                    # "PRE-1234": prestación de un colaborador con auto
                    # propio, no un económico ajeno de verdad -- se separa
                    # del balde de "no reconocidas" porque SÍ se entiende
                    # qué es, ver `PrestacionesService` en el backend.
                    # Sin tag no se cataloga: la tarjeta nacería con folio
                    # vacío y desde ahí toda prestación sin tag cruzaría con
                    # ella (pasó el 2026-12-02; el RPA de saldos ya lo evita).
                    if _es_prestacion(economico) and tag_portal:
                        prestaciones_detectadas.append((empresa_nombre, tag_portal))
                    elif _es_prestacion(economico):
                        continue
                    else:
                        no_reconocidas.append((empresa_nombre, economico))
                    continue

                candidatas = tarjetas_por_unidad.get(id_unidad, [])

                repetidos = vehiculos_por_economico.get(economico, [])
                if len(repetidos) > 1:
                    otros = ", ".join(f"{c} idv {i} tag {t}" for c, i, t in repetidos)
                    conflictos.append((empresa_nombre, economico, tag_portal,
                                       ", ".join(f[2] for f in candidatas) or "(sin tarjeta)",
                                       f"económico repetido en el portal: {otros}"))
                    continue

                # Sin tag en el portal no hay con qué homologar: escribirlo
                # dejaría la tarjeta de CV con el folio vacío.
                if not tag_portal:
                    sin_tag_portal.append((empresa_nombre, economico, fila["idv"],
                                           ", ".join(f[2] for f in candidatas) or "(sin tarjeta)"))
                    continue

                ajenos = dueños_de_tag.get(tag_portal, set()) - {economico}
                if tag_portal and ajenos:
                    conflictos.append((empresa_nombre, economico, tag_portal,
                                       ", ".join(f[2] for f in candidatas) or "(sin tarjeta)",
                                       f"en CV ese tag es de {', '.join(sorted(ajenos))}"))
                    continue

                if not candidatas:
                    sin_tarjeta.append((empresa_nombre, economico, fila["idv"]))
                elif len(candidatas) > 1:
                    ambiguas.append((empresa_nombre, economico, candidatas))
                else:
                    id_empresa, id_tarjeta, folio_actual = candidatas[0]
                    if folio_actual.upper() == tag_portal:
                        coinciden.append((empresa_nombre, economico))
                    else:
                        para_actualizar.append(
                            (id_empresa, id_tarjeta, economico, folio_actual, tag_portal, fila["idv"])
                        )

        print("\n=== RECONOCIMIENTO DE TAGS DE SUPRAMAX ===\n")
        print(f"Ya coinciden (sin cambio):        {len(coinciden)}")
        print(f"Para homologar (tag distinto):    {len(para_actualizar)}")
        print(f"Sin tarjeta Supramax asignada:     {len(sin_tarjeta)}")
        print(f"Ambiguas (más de una tarjeta):     {len(ambiguas)}")
        print(f"Prestaciones detectadas (PRE-):    {len(prestaciones_detectadas)}")
        print(f"No reconocidas (económico ajeno):  {len(no_reconocidas)}")
        print(f"Conflictos (no se tocan):          {len(conflictos)}")
        print(f"Sin tag en el portal (no se tocan): {len(sin_tag_portal)}")

        if sin_tag_portal:
            print("\n--- Sin tag en el portal ---")
            for empresa_nombre, economico, idv, tag_cv in sin_tag_portal:
                print(f"{economico:<12} CV {tag_cv:<18} (idv {idv}, cuenta {empresa_nombre})")

        if conflictos:
            print("\n--- Conflictos: revisar a mano, no se homologan ---")
            for empresa_nombre, economico, tag_portal, tag_cv, motivo in conflictos:
                print(f"{economico:<12} portal {tag_portal:<18} CV {tag_cv:<18} ({empresa_nombre}) {motivo}")

        if para_actualizar:
            print("\n--- Para homologar ---")
            print(f"{'Económico':<12} {'Tag en BD':<20} {'Tag en portal':<20} idv")
            for _, _, economico, folio_actual, tag_portal, idv in para_actualizar:
                print(f"{economico:<12} {folio_actual or '(vacío)':<20} {tag_portal:<20} {idv}")

        if sin_tarjeta:
            print("\n--- Sin tarjeta Supramax/Petroil Pay asignada ---")
            for empresa_nombre, economico, idv in sin_tarjeta:
                print(f"{economico:<12} (idv {idv}, cuenta {empresa_nombre})")

        if ambiguas:
            print("\n--- Ambiguas: requieren revisión manual ---")
            for empresa_nombre, economico, candidatas in ambiguas:
                print(f"{economico:<12} candidatas: {candidatas}")

        if prestaciones_detectadas:
            print("\n--- Prestaciones detectadas (se catalogan con --aplicar) ---")
            for empresa_nombre, tag_portal in prestaciones_detectadas[:30]:
                print(f"tag {tag_portal:<20} (cuenta {empresa_nombre})")
            if len(prestaciones_detectadas) > 30:
                print(f"... y {len(prestaciones_detectadas) - 30} más.")

        if no_reconocidas:
            print("\n--- No reconocidas (el económico del portal no existe en CV) ---")
            for empresa_nombre, economico in no_reconocidas:
                print(f"{economico:<12} (cuenta {empresa_nombre})")

        if excel:
            _escribir_excel(excel, {
                "Para homologar": (
                    ["Económico", "Tag en CV", "Tag en portal", "idv"],
                    [(e, f or "", t, i) for _, _, e, f, t, i in para_actualizar],
                ),
                "Conflictos": (
                    ["Cuenta", "Económico", "Tag en portal", "Tag en CV", "Motivo"],
                    conflictos,
                ),
                "Sin tag en portal": (["Cuenta", "Económico", "idv", "Tag en CV"], sin_tag_portal),
                "Sin tarjeta en CV": (["Cuenta", "Económico", "idv"], sin_tarjeta),
                "Ambiguas": (
                    ["Cuenta", "Económico", "Tarjetas en CV"],
                    [(c, e, ", ".join(x[2] for x in cand)) for c, e, cand in ambiguas],
                ),
                "No existen en CV": (["Cuenta", "Económico"], no_reconocidas),
                "Prestaciones": (["Cuenta", "Tag"], prestaciones_detectadas),
                "Ya coinciden": (["Cuenta", "Económico"], coinciden),
            })
            print(f"\nReporte en Excel: {excel}")

        if not aplicar:
            print(
                "\nModo reconocimiento (sin --aplicar): no se escribió nada. "
                "Vuelve a correr con --aplicar para homologar los tags y catalogar las prestaciones listadas arriba."
            )
            return

        if para_actualizar:
            with conexion.cursor() as cursor:
                for id_empresa, id_tarjeta, _, _, tag_portal, _ in para_actualizar:
                    cursor.execute(
                        "UPDATE tarjetas SET nu_foliotarjeta = %s WHERE id_empresa = %s AND id_tarjeta = %s",
                        (tag_portal, id_empresa, id_tarjeta),
                    )
                conexion.commit()

            print(f"\n✅ {len(para_actualizar)} tarjeta(s) homologada(s) con el tag real de Supramax.")
        else:
            print("\nNada que homologar.")

        if prestaciones_detectadas:
            with conexion.cursor() as cursor:
                total_catalogadas = 0
                for empresa_nombre, tag_portal in prestaciones_detectadas:
                    id_empresa = _resolver_id_empresa_cuenta(cursor, empresa_nombre)
                    if id_empresa is None:
                        print(f"⚠️ No se pudo resolver el id_empresa de la cuenta «{empresa_nombre}» -- se omite tag {tag_portal} (revisar a mano).")
                        continue
                    _asegurar_tarjeta_prestacion(cursor, id_empresa, tag_portal)
                    total_catalogadas += 1
                conexion.commit()

            print(f"✅ {total_catalogadas} tarjeta(s) «Prestación» catalogada(s) (sin colaborador asignado todavía).")
    finally:
        conexion.close()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--aplicar",
        action="store_true",
        help="Escribe los tags homologados en tarjetas.nu_foliotarjeta. Sin esta bandera, solo reporta.",
    )
    parser.add_argument("--excel", help="Además del resumen en pantalla, deja el reporte en este .xlsx")
    args = parser.parse_args()

    try:
        reconocer(aplicar=args.aplicar, excel=args.excel)
    except RuntimeError as error:
        print(f"ERROR: {error}")
        return 1

    return 0


if __name__ == "__main__":
    sys.exit(main())
