import os
import time
import re
import datetime
import calendar
import json
from dotenv import load_dotenv
from selenium.webdriver.common.by import By
from selenium.webdriver.common.keys import Keys
from selenium.webdriver.support.ui import WebDriverWait
from selenium.webdriver.support import expected_conditions as EC
from selenium.common.exceptions import TimeoutException
from twocaptcha import TwoCaptcha
import undetected_chromedriver as uc

from shared.navegador import (
    argumentos_extra,
    chromedriver_sistema,
    resolver_binario,
    version_mayor,
)

# Cargar variables de entorno
load_dotenv()

PASE_USER = os.getenv('PASE_USER')
PASE_PASSWORD = os.getenv('PASE_PASSWORD')
TWOCAPTCHA_API_KEY = os.getenv('TWOCAPTCHA_API_KEY')

_MESES_ES = {
    'ENERO': 1, 'FEBRERO': 2, 'MARZO': 3, 'ABRIL': 4,
    'MAYO': 5, 'JUNIO': 6, 'JULIO': 7, 'AGOSTO': 8,
    'SEPTIEMBRE': 9, 'OCTUBRE': 10, 'NOVIEMBRE': 11, 'DICIEMBRE': 12
}

_CLIENT_MAP_PATH = os.path.join(os.getcwd(), "descargas_temporales", "pase_client_map.json")
_ESTADO_CORTES_PATH = os.path.join(os.getcwd(), "descargas_temporales", "pase_estado_cortes.json")

# Los cortes POSPAGO cierran el día 11; a partir del 13 se espera uno nuevo.
_DIA_INICIO_CICLO = 13


def _ciclo_actual(hoy=None):
    """Ciclo de facturación vigente: del día 13 de un mes al 12 del siguiente."""
    hoy = hoy or datetime.date.today()
    if hoy.day >= _DIA_INICIO_CICLO:
        return f"{hoy.year:04d}-{hoy.month:02d}"
    anterior = hoy.replace(day=1) - datetime.timedelta(days=1)
    return f"{anterior.year:04d}-{anterior.month:02d}"


def _cargar_estado_cortes():
    if os.path.exists(_ESTADO_CORTES_PATH):
        try:
            with open(_ESTADO_CORTES_PATH, "r", encoding="utf-8") as fh:
                return json.load(fh)
        except Exception:
            pass
    return {}


def _guardar_estado_cortes(estado):
    os.makedirs(os.path.dirname(_ESTADO_CORTES_PATH), exist_ok=True)
    with open(_ESTADO_CORTES_PATH, "w", encoding="utf-8") as fh:
        json.dump(estado, fh, ensure_ascii=False, indent=2)


def _fin_corte_archivo(path_archivo):
    """Fecha fin (ISO) del rango con que se etiquetó el archivo descargado."""
    match = re.search(r'_corte_\d{8}_a_(\d{8})', os.path.basename(str(path_archivo or "")))
    if not match:
        return None
    return datetime.datetime.strptime(match.group(1), "%Y%m%d").date().isoformat()


def _extraer_numero_cliente(texto):
    match = re.search(r'(?:NÚMERO|NUMERO)\s+DE\s+CLIENTE\s*:\s*(\d+)', str(texto or ""), re.IGNORECASE)
    return match.group(1) if match else None


def _extraer_numero_cliente_archivo(path_archivo):
    nombre = os.path.basename(str(path_archivo or ""))
    match = re.match(r'g\d+[A-Z](\d+)\.\d+\.csv$', nombre, re.IGNORECASE)
    return match.group(1) if match else None


def _cargar_mapa_clientes():
    try:
        with open(_CLIENT_MAP_PATH, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        if isinstance(data, dict) and "by_number" in data:
            by_number = {
                str(k): str(v)
                for k, v in (data.get("by_number") or {}).items()
                if k and v
            }
            by_slot = {
                str(k): str(v)
                for k, v in (data.get("by_slot") or {}).items()
                if k and v
            }
            return {"by_number": by_number, "by_slot": by_slot}

        # Compatibilidad con el formato anterior: {"53089": "PETRO SMART ..."}
        by_number = {str(k): str(v) for k, v in data.items() if k and v}
        return {"by_number": by_number, "by_slot": {}}
    except Exception:
        return {"by_number": {}, "by_slot": {}}


def _guardar_mapa_clientes(mapa):
    try:
        os.makedirs(os.path.dirname(_CLIENT_MAP_PATH), exist_ok=True)
        with open(_CLIENT_MAP_PATH, "w", encoding="utf-8") as fh:
            json.dump(mapa, fh, ensure_ascii=False, indent=2, sort_keys=True)
    except Exception as e:
        print(f"⚠️ No se pudo guardar el mapa local de clientes Pase: {e}")


def _nombre_empresa_pase(texto):
    lineas = [ln.strip() for ln in str(texto or "").splitlines() if ln.strip()]
    if not lineas:
        return "sin_empresa"
    if len(lineas) >= 2 and (
        lineas[0].upper().startswith("NÚMERO DE CLIENTE")
        or lineas[0].upper().startswith("NUMERO DE CLIENTE")
    ):
        return lineas[1]
    return lineas[0]


def _normalizar_mes_token(token):
    return (
        str(token or "")
        .strip()
        .upper()
        .replace("Á", "A")
        .replace("É", "E")
        .replace("Í", "I")
        .replace("Ó", "O")
        .replace("Ú", "U")
    )


def _fechas_corte_pase(texto):
    texto_normalizado = str(texto or "").upper()
    match = re.search(
        r'\bDEL\s+(.+?)\s+AL\s+(\d{1,2})(?:\s+DE)?\s+([A-ZÁÉÍÓÚ]+)\s+DEL\s+(\d{4})\b',
        texto_normalizado,
    )
    if not match:
        return None

    try:
        start_raw, end_day, end_month_raw, end_year = match.groups()
        end_month = _MESES_ES.get(_normalizar_mes_token(end_month_raw))
        if not end_month:
            return None

        start_match = re.fullmatch(r'\s*(\d{1,2})(?:\s+DE)?\s+([A-ZÁÉÍÓÚ]+)\s*', start_raw)
        if start_match:
            start_day, start_month_raw = start_match.groups()
            start_month = _MESES_ES.get(_normalizar_mes_token(start_month_raw))
        else:
            start_day_match = re.fullmatch(r'\s*(\d{1,2})\s*', start_raw)
            if not start_day_match:
                return None
            start_day = start_day_match.group(1)
            start_month = end_month

        if not start_month:
            return None

        end_year = int(end_year)
        start_year = end_year if start_month <= end_month else end_year - 1
        start_dt = datetime.date(int(start_year), int(start_month), int(start_day))
        end_dt = datetime.date(int(end_year), int(end_month), int(end_day))
        return start_dt, end_dt
    except Exception:
        return None


def _fecha_mes_pase(texto):
    texto_normalizado = str(texto or "").upper().strip()
    match = re.search(r'\b([A-ZÁÉÍÓÚ]+)\s+(\d{4})\b', texto_normalizado)
    if not match:
        return None

    month = _MESES_ES.get(_normalizar_mes_token(match.group(1)))
    year = int(match.group(2))
    if not month:
        return None

    last_day = calendar.monthrange(year, month)[1]
    return datetime.date(year, month, 1), datetime.date(year, month, last_day)


def _resolver_fechas_periodo_pase(texto):
    return _fechas_corte_pase(texto) or _fecha_mes_pase(texto)


def _etiqueta_corte_pase(texto):
    fechas = _resolver_fechas_periodo_pase(texto)
    if not fechas:
        return None
    start_dt, end_dt = fechas
    return f"corte_{start_dt.strftime('%Y%m%d')}_a_{end_dt.strftime('%Y%m%d')}"


def _metadata_periodo_pase(texto, meses_objetivo):
    return {
        "bucket": _mes_objetivo_desde_periodo(texto, meses_objetivo or []),
        "label": _etiqueta_corte_pase(texto),
    }


def _bucket_periodo_pase(texto):
    fechas = _resolver_fechas_periodo_pase(texto)
    if not fechas:
        return None
    _, end_dt = fechas
    return end_dt.year, end_dt.month


def _es_mes_calendario_completo(texto):
    fechas = _resolver_fechas_periodo_pase(texto)
    if not fechas:
        return False

    start_dt, end_dt = fechas
    ultimo_dia = calendar.monthrange(end_dt.year, end_dt.month)[1]
    return (
        start_dt.year == end_dt.year
        and start_dt.month == end_dt.month
        and start_dt.day == 1
        and end_dt.day == ultimo_dia
    )


def _wait_for_new_csv(descargas_dir, pre_files, timeout=40):
    deadline = time.time() + timeout
    while time.time() < deadline:
        current_files = set(os.listdir(descargas_dir))
        new_csvs = sorted(
            [f for f in (current_files - pre_files) if f.lower().endswith(".csv")]
        )
        temp_files = [f for f in current_files if f.endswith(".crdownload") or f.endswith(".tmp")]
        if new_csvs and not temp_files:
            newest = max(
                (os.path.join(descargas_dir, f) for f in new_csvs),
                key=os.path.getmtime,
            )
            return newest
        time.sleep(1)
    return None


def _buscar_boton_csv(driver, timeout=20):
    """Localiza el botón CSV tolerando diferencias entre POSPAGO y DECENAL."""
    xpaths = [
        "//h6[contains(., 'DET. CRUCES')]/ancestor::div[3]//a[@title='Descargar archivo separado por comas']",
        "//a[@title='Descargar archivo separado por comas']",
        "//*[self::a or self::button][contains(translate(@title, 'ABCDEFGHIJKLMNOPQRSTUVWXYZ', 'abcdefghijklmnopqrstuvwxyz'), 'csv') or contains(translate(@title, 'ABCDEFGHIJKLMNOPQRSTUVWXYZ', 'abcdefghijklmnopqrstuvwxyz'), 'coma')]",
        "//*[self::a or self::button][contains(translate(normalize-space(.), 'ABCDEFGHIJKLMNOPQRSTUVWXYZ', 'abcdefghijklmnopqrstuvwxyz'), 'csv')]",
    ]
    deadline = time.time() + timeout
    while time.time() < deadline:
        for xpath in xpaths:
            for element in driver.find_elements(By.XPATH, xpath):
                try:
                    if element.is_displayed() and element.is_enabled():
                        driver.execute_script(
                            "arguments[0].scrollIntoView({block: 'center'});",
                            element,
                        )
                        return element
                except Exception:
                    continue
        time.sleep(0.5)
    raise TimeoutException("No se encontró un botón de descarga CSV visible")


def _guardar_diagnostico_pase(driver, descargas_dir, empresa, etapa):
    timestamp = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
    empresa_segura = re.sub(r"[^A-Za-z0-9_-]+", "_", str(empresa or "cliente"))[:40]
    base = os.path.join(descargas_dir, f"pase_{etapa}_{empresa_segura}_{timestamp}")
    try:
        driver.save_screenshot(f"{base}.png")
        with open(f"{base}.html", "w", encoding="utf-8") as fh:
            fh.write(driver.page_source)
        print(f"Diagnóstico guardado: {base}.png / {base}.html")
    except Exception as exc:
        print(f"No se pudo guardar diagnóstico de Pase: {exc}")


def _set_react_input(driver, element, value):
    """Actualiza un input controlado y notifica el cambio al estado de React."""
    driver.execute_script(
        """
        const input = arguments[0];
        const value = arguments[1];
        const setter = Object.getOwnPropertyDescriptor(
            HTMLInputElement.prototype, 'value'
        ).set;
        const previousValue = input.value;
        setter.call(input, value);
        if (input._valueTracker) {
            input._valueTracker.setValue(previousValue);
        }
        input.dispatchEvent(new Event('input', {bubbles: true}));
        input.dispatchEvent(new Event('change', {bubbles: true}));
        input.dispatchEvent(new Event('blur', {bubbles: true}));
        """,
        element,
        value,
    )


def _stamp_download_with_period(downloaded_path, period_metadata):
    if not downloaded_path or not period_metadata:
        return downloaded_path

    label = period_metadata.get("label")
    if not label:
        return downloaded_path

    base_dir = os.path.dirname(downloaded_path)
    original_name = os.path.basename(downloaded_path)
    if label in original_name:
        return downloaded_path

    name, ext = os.path.splitext(original_name)
    stamped_name = f"{name}_{label}{ext}"
    stamped_path = os.path.join(base_dir, stamped_name)

    try:
        if os.path.exists(stamped_path):
            os.remove(stamped_path)
        os.replace(downloaded_path, stamped_path)
        print(f"  🏷️ Archivo etiquetado con rango: {stamped_name}")
        return stamped_path
    except Exception as exc:
        print(f"  ⚠️ No se pudo etiquetar el archivo descargado ({exc})")
        return downloaded_path


def _mes_objetivo_desde_periodo(texto, meses_objetivo):
    """Devuelve el mes lógico del corte si coincide con alguno de los meses objetivo."""
    bucket = _bucket_periodo_pase(texto)
    if not bucket:
        return None
    if not meses_objetivo:
        return bucket
    return bucket if bucket in set(meses_objetivo) else None

def _periodo_en_rango(texto, meses_objetivo):
    """True si el periodo de facturación cubre al menos uno de los meses objetivo."""
    return _mes_objetivo_desde_periodo(texto, meses_objetivo) is not None


def _inventariar_periodos_cliente(driver, wait, numero_cliente, empresa, modalidad):
    """Guarda los periodos visibles para conocer el calendario real de cortes."""
    try:
        dropdown = wait.until(EC.presence_of_element_located((
            By.XPATH,
            "//input[@placeholder='Periodo']/preceding-sibling::div[@role='button']",
        )))
        driver.execute_script("arguments[0].click();", dropdown)
        time.sleep(1.5)
        try:
            opciones = WebDriverWait(driver, 4).until(
                EC.presence_of_all_elements_located((By.XPATH, "//li[@role='option']"))
            )
        except TimeoutException:
            opciones = []

        periodos = []
        for opcion in opciones:
            texto = opcion.text.strip()
            fechas = _resolver_fechas_periodo_pase(texto)
            periodos.append({
                "texto": texto,
                "inicio": fechas[0].isoformat() if fechas else None,
                "fin": fechas[1].isoformat() if fechas else None,
            })

        driver.find_element(By.TAG_NAME, "body").send_keys(Keys.ESCAPE)
        time.sleep(0.5)

        output_path = os.path.join(
            os.getcwd(),
            "descargas_temporales",
            "pase_periodos_detectados.json",
        )
        data = {}
        if os.path.exists(output_path):
            try:
                with open(output_path, "r", encoding="utf-8") as fh:
                    data = json.load(fh)
            except Exception:
                data = {}

        key = str(numero_cliente or empresa or "sin_cliente")
        data[key] = {
            "empresa": empresa,
            "modalidad": modalidad,
            "capturado_en": datetime.datetime.now().isoformat(timespec="seconds"),
            "periodos": periodos,
        }
        with open(output_path, "w", encoding="utf-8") as fh:
            json.dump(data, fh, ensure_ascii=False, indent=2)

        print(f"Periodos detectados para {empresa}: {len(periodos)}")
        if not periodos:
            print(f"Sin cortes disponibles para {empresa}; se omitirá esta cuenta.")
        for periodo in periodos[:6]:
            print(f"  - {periodo['texto']}")
        print(f"Inventario de cortes guardado en: {output_path}")
        return periodos
    except Exception as exc:
        print(f"No se pudo inventariar los periodos de {empresa}: {exc}")
        try:
            driver.find_element(By.TAG_NAME, "body").send_keys(Keys.ESCAPE)
        except Exception:
            pass
        return []


def solve_recaptcha(sitekey, url, intentos=3, espera=15):
    print(f"Resolviendo captcha (sitekey: {sitekey})... esto puede tardar un poco.")
    solver = TwoCaptcha(TWOCAPTCHA_API_KEY)

    # 2Captcha responde de vez en cuando con errores transitorios (p. ej. 521).
    for intento in range(1, intentos + 1):
        try:
            result = solver.recaptcha(
                sitekey=sitekey,
                url=url
            )
            print("Captcha resuelto exitosamente!")
            return result['code']
        except Exception as e:
            print(f"Error resolviendo captcha (intento {intento} de {intentos}): {e}")
            if intento < intentos:
                time.sleep(espera)
    return None

def _descargar_prepago(driver, wait, backfill_mode=False, meses_objetivo=None):
    """Flujo de descarga para cuentas PREPAGO (pestaña CRUCES con filtro por mes)."""
    print("Modalidad PREPAGO: usando flujo de pestaña CRUCES...")
    period_files = {}
    descargas_dir = os.path.join(os.getcwd(), "descargas_temporales")
    os.makedirs(descargas_dir, exist_ok=True)

    # 1. Navegar a CRUCES si hay tab con ese texto (opcional: PREPAGO puede ya estar ahí)
    try:
        # Hacerlo case-insensitive y más tolerante (puede ser 'Cruces' o 'CRUCES')
        cruces_tab = WebDriverWait(driver, 5).until(
            EC.element_to_be_clickable((By.XPATH, "//button[contains(translate(., 'cruces', 'CRUCES'), 'CRUCES')]")))
        driver.execute_script("arguments[0].click();", cruces_tab)
        print("  ✅ Cambiado a pestaña CRUCES exitosamente.")
        time.sleep(2)
    except Exception as e:
        print(f"  ⚠️ No se pudo dar clic explícito en la pestaña CRUCES: {e}")
        pass

    # 2. Limpiar filtros activos (botón "X + embudo")
    try:
        limpiar_btn = wait.until(EC.element_to_be_clickable((By.XPATH,
            "//button["
            ".//*[contains(@d,'M14.76,20.83')]"           # SVG FilterAltOff
            " or @aria-label='limpiar filtros'"
            " or @title='Limpiar filtros'"
            "]")))
        limpiar_btn.click()
        time.sleep(1)
    except Exception:
        pass  # Sin filtros activos, continuar

    # Determinar qué meses descargar
    if backfill_mode and meses_objetivo:
        # Calcular data-values exactos para los meses objetivo
        today = datetime.date.today()
        data_values = []
        for ty, tm in meses_objetivo:
            months_ago = (today.year - ty) * 12 + (today.month - tm)
            if months_ago > 0:
                data_values.append(str(months_ago))
        print(f"Modo backfill filtrado: data-values {data_values}")
    elif backfill_mode:
        # Sin filtro: todos los meses disponibles
        mes_dropdown = wait.until(EC.element_to_be_clickable(
            (By.XPATH, "//div[@role='button'][@aria-haspopup='true']")))
        mes_dropdown.click()
        time.sleep(1)
        opciones = wait.until(EC.presence_of_all_elements_located(
            (By.XPATH, "//li[@role='option'][@data-value]")))
        data_values = [op.get_attribute('data-value')
                       for op in opciones if int(op.get_attribute('data-value')) > 0]
        driver.find_element(By.TAG_NAME, 'body').click()
        time.sleep(1)
    else:
        data_values = ["1"]  # Solo mes anterior

    for dv in data_values:
        period_metadata = None
        # 3. Abrir dropdown de mes y seleccionar
        try:
            # Hacer clic en el body para cerrar cualquier menú previo (ej. exportación)
            driver.find_element(By.TAG_NAME, 'body').click()
            time.sleep(1)
        except:
            pass

        # === LIMPIAR FILTROS DEL CICLO ANTERIOR ===
        try:
            limpiar_btn = driver.find_element(By.XPATH,
                "//button["
                ".//*[contains(@d,'M14.76,20.83')]"
                " or @aria-label='limpiar filtros'"
                " or @title='Limpiar filtros'"
                " or @title='Remover filtro'"
                " or ancestor::span[@title='Remover filtro']"
                "]")
            if limpiar_btn.is_displayed() and limpiar_btn.is_enabled():
                print("  Limpiando filtro anterior...")
                driver.execute_script("arguments[0].click();", limpiar_btn)
                time.sleep(2)
        except:
            pass
        # ==========================================

        # Buscar de forma infalible el dropdown correcto:
        # Hacemos clic en los posibles dropdowns hasta que aparezcan las opciones de mes (li con role=option)
        opciones_encontradas = False
        dropdowns = driver.find_elements(By.XPATH, "//div[@role='button'][@aria-haspopup='listbox' or @aria-haspopup='true']")
        for dd in dropdowns:
            try:
                driver.execute_script("arguments[0].scrollIntoView({block: 'center'});", dd)
                time.sleep(0.5)
                driver.execute_script("arguments[0].click();", dd)
                time.sleep(1.5)
                
                # Verificar si aparecieron las opciones y están VISIBLES
                # (MUI a veces deja menús ocultos en el DOM, ej. el de clientes)
                opciones = driver.find_elements(By.XPATH, "//li[@role='option']")
                opciones_visibles = [op for op in opciones if op.is_displayed()]
                
                if opciones_visibles:
                    # Confirmar que es el menú de meses (las opciones deberían tener años, ej. '2026')
                    texto_opciones = " ".join([op.text for op in opciones_visibles])
                    if "202" in texto_opciones or "Personalizado" in texto_opciones:
                        opciones_encontradas = True
                        break
                
                # Si no aparecieron o no es el menú correcto, cerramos este menú dándole clic al body
                driver.find_element(By.TAG_NAME, 'body').click()
                time.sleep(0.5)
            except:
                pass

        if not opciones_encontradas:
            print(f"❌ No se pudo abrir el menú desplegable para buscar data-value={dv}.")
            raise Exception(f"No dropdown opened for dv={dv}")

        try:
            opcion = wait.until(EC.element_to_be_clickable(
                (By.XPATH, f"//li[@role='option'][@data-value='{dv}']")))
        except Exception as e:
            # Intentar buscar por JavaScript
            opciones = driver.find_elements(By.XPATH, "//li[@role='option']")
            opcion = None
            for op in opciones:
                if op.get_attribute('data-value') == str(dv):
                    print("Se encontró por JS, forzando click...")
                    driver.execute_script("arguments[0].click();", op)
                    opcion = op
                    break
            if not opcion:
                print(f"⚠️ El periodo (data-value={dv}) NO ESTÁ DISPONIBLE en la plataforma. Saltando...")
                # Cerrar el menú antes de continuar
                try:
                    driver.find_element(By.TAG_NAME, 'body').click()
                    time.sleep(1)
                except: pass
                continue

        print(f"  Seleccionando periodo: {opcion.text if opcion else 'N/A'}")
        period_metadata = _metadata_periodo_pase(opcion.text if opcion else "", meses_objetivo)
        try:
            opcion.click()
        except:
            if opcion: driver.execute_script("arguments[0].click();", opcion)
        time.sleep(2)

        # 4. Aplicar filtro (botón "embudo")
        aplicar_btn = wait.until(EC.element_to_be_clickable((By.XPATH,
            "//button["
            ".//*[contains(@d,'M14,12V19.88')]"           # SVG FilterAlt
            " or @aria-label='aplicar filtros'"
            " or @title='Aplicar filtros'"
            "]")))
        aplicar_btn.click()
        
        # Esperar a que la tabla termine de cargar los datos desde el servidor (puede ser lento)
        time.sleep(8)

        # Verificar si hay registros antes de exportar
        try:
            # Buscar el texto EXACTO "sin registros" para no confundirlo con "Sin registros seleccionados" del footer
            sin_registros = driver.find_elements(By.XPATH, "//*[normalize-space(translate(text(), 'ABCDEFGHIJKLMNOPQRSTUVWXYZ', 'abcdefghijklmnopqrstuvwxyz')) = 'sin registros' or normalize-space(translate(text(), 'ABCDEFGHIJKLMNOPQRSTUVWXYZ', 'abcdefghijklmnopqrstuvwxyz')) = 'no rows']")
            if any(el.is_displayed() for el in sin_registros):
                print(f"  ⚠️ No hay registros para este mes (aparece 'Sin registros'). Saltando descarga...")
                continue
        except:
            pass

        # 5. Expandir "Más opciones de filtros" SOLO si el botón de exportar está oculto
        try:
            exportar_btns = driver.find_elements(By.XPATH, "//button[contains(translate(@aria-label, 'ABCDEFGHIJKLMNOPQRSTUVWXYZ', 'abcdefghijklmnopqrstuvwxyz'), 'export') or contains(translate(@title, 'ABCDEFGHIJKLMNOPQRSTUVWXYZ', 'abcdefghijklmnopqrstuvwxyz'), 'export') or contains(translate(@title, 'ABCDEFGHIJKLMNOPQRSTUVWXYZ', 'abcdefghijklmnopqrstuvwxyz'), 'descargar')]")
            if not any(b.is_displayed() for b in exportar_btns):
                mas_opciones_btn = driver.find_element(By.XPATH, "//button[@title='Más opciones de filtros' or @aria-label='Más opciones de filtros']")
                mas_opciones_btn.click()
                time.sleep(1)
        except: pass

        # 6. Exportar CSV: abrir menú → seleccionar CSV
        try:
            # Esperamos hasta 20 segundos para que la API responda y la tabla renderice el botón de exportar
            wait_largo = WebDriverWait(driver, 20)
            pre_files = set(os.listdir(descargas_dir))
            def get_export_btn(d):
                btns = d.find_elements(By.XPATH, "//button[contains(translate(@aria-label, 'ABCDEFGHIJKLMNOPQRSTUVWXYZ', 'abcdefghijklmnopqrstuvwxyz'), 'export') or contains(translate(@title, 'ABCDEFGHIJKLMNOPQRSTUVWXYZ', 'abcdefghijklmnopqrstuvwxyz'), 'export') or contains(translate(@title, 'ABCDEFGHIJKLMNOPQRSTUVWXYZ', 'abcdefghijklmnopqrstuvwxyz'), 'descargar')]")
                visibles = [b for b in btns if b.is_displayed()]
                return visibles[-1] if visibles else False
                
            exportar_btn = wait_largo.until(get_export_btn)
            driver.execute_script("arguments[0].click();", exportar_btn)
        except:
            print(f"  ⚠️ El botón de exportar no apareció tras 20s (quizá la tabla sigue vacía). Saltando descarga...")
            continue

        # Esperar a que el menú sea visible (buscar por el div role="presentation")
        wait.until(EC.presence_of_element_located(
            (By.XPATH, "//div[@role='presentation']")))
        time.sleep(1)

        # Buscar y hacer clic en CSV
        try:
            # Buscar opción de CSV ya sea por el atributo title, o por el texto que contenga 'coma' o 'csv'
            xpath_csv = "//li[@role='menuitem'][contains(translate(., 'ABCDEFGHIJKLMNOPQRSTUVWXYZ', 'abcdefghijklmnopqrstuvwxyz'), 'coma') or contains(translate(., 'ABCDEFGHIJKLMNOPQRSTUVWXYZ', 'abcdefghijklmnopqrstuvwxyz'), 'csv') or contains(translate(@title, 'ABCDEFGHIJKLMNOPQRSTUVWXYZ', 'abcdefghijklmnopqrstuvwxyz'), 'coma') or contains(translate(@title, 'ABCDEFGHIJKLMNOPQRSTUVWXYZ', 'abcdefghijklmnopqrstuvwxyz'), 'csv')]"
            csv_option = wait.until(EC.element_to_be_clickable((By.XPATH, xpath_csv)))
            driver.execute_script("arguments[0].click();", csv_option)
            print(f"  ✅ Exportación CSV iniciada para periodo data-value={dv}")
            time.sleep(8)
            downloaded_path = _wait_for_new_csv(descargas_dir, pre_files)
            stamped_path = _stamp_download_with_period(downloaded_path, period_metadata)
            if stamped_path:
                period_files[os.path.basename(stamped_path)] = period_metadata
        except Exception as e:
            print("❌ No se encontró la opción CSV. Imprimiendo opciones de menú disponibles:")
            try:
                opciones = driver.find_elements(By.XPATH, "//li[@role='menuitem']")
                for idx, op in enumerate(opciones):
                    print(f"Opción {idx}: text='{op.text}', title='{op.get_attribute('title')}', innerHTML='{op.get_attribute('innerHTML')}'")
            except Exception as e2:
                print(f"Tampoco se pudieron extraer las opciones: {e2}")
            raise e

    return period_files


def _scrape_tags(driver, wait):
    """Navega a la pestaña de Tags y descarga el archivo CSV directamente usando el botón de exportar."""
    print("Navegando a la pestaña de Tags...")
    try:
        tags_tab = wait.until(EC.element_to_be_clickable((By.XPATH, "//button[@role='tab'][contains(translate(., 'tags', 'TAGS'), 'TAGS')]")))
        driver.execute_script("arguments[0].click();", tags_tab)
        print("  ✅ Cambiado a pestaña Tags exitosamente.")
        time.sleep(8)
        
        # Registrar archivos pre-existentes para ubicar el nuevo archivo descargado
        descargas_dir = os.path.join(os.getcwd(), "descargas_temporales")
        pre_files = set(os.listdir(descargas_dir))

        # Expandir "Más opciones de filtros" si el botón de exportar está oculto
        export_btn_xpath = "//button[@aria-label='file export' or .//*[local-name()='svg' and @title='Exportar a...'] or contains(., 'Exportar')]"
        try:
            export_btns = driver.find_elements(By.XPATH, export_btn_xpath)
            if not any(b.is_displayed() for b in export_btns):
                print("  El botón de exportar está oculto. Expandiendo 'Más opciones de filtros'...")
                mas_opciones_btn = wait.until(EC.element_to_be_clickable(
                    (By.XPATH, "//button[@title='Más opciones de filtros' or @aria-label='Más opciones de filtros']")
                ))
                driver.execute_script("arguments[0].click();", mas_opciones_btn)
                time.sleep(2)
        except Exception as e:
            print(f"  ⚠️ No se pudo expandir 'Más opciones de filtros': {e}")

        # Clic en el botón "file export"
        export_btn = wait.until(EC.element_to_be_clickable((By.XPATH, export_btn_xpath)))
        driver.execute_script("arguments[0].click();", export_btn)
        print("  ✅ Clic en botón Exportar exitosamente.")
        time.sleep(2)
        
        # Esperar a que el menú de exportación sea visible y dar clic en la opción CSV
        xpath_csv = "//li[@role='menuitem'][contains(translate(., 'ABCDEFGHIJKLMNOPQRSTUVWXYZ', 'abcdefghijklmnopqrstuvwxyz'), 'coma') or contains(translate(., 'ABCDEFGHIJKLMNOPQRSTUVWXYZ', 'abcdefghijklmnopqrstuvwxyz'), 'csv')]"
        csv_option = wait.until(EC.element_to_be_clickable((By.XPATH, xpath_csv)))
        driver.execute_script("arguments[0].click();", csv_option)
        print("  ✅ Clic en la opción CSV.")
        
        # Esperar a que el archivo se descargue
        time.sleep(12)

        # Identificar el archivo descargado
        post_files = set(os.listdir(descargas_dir))
        new_files = post_files - pre_files
        csv_downloaded = [f for f in new_files if f.endswith('.csv')]
        
        if not csv_downloaded:
            print("  ❌ No se encontró ningún archivo CSV nuevo descargado.")
            return {}
            
        downloaded_file = os.path.join(descargas_dir, csv_downloaded[0])
        print(f"  ✅ Archivo de tags descargado: {downloaded_file}")

        # Leer el CSV y extraer los tags
        tags_map = {}
        import pandas as pd
        df = pd.read_csv(downloaded_file, encoding="utf-8", on_bad_lines="skip")
        
        tag_col = next((c for c in df.columns if 'tag' in str(c).strip().lower() or 'tarjeta' in str(c).strip().lower()), None)
        eco_col = next((c for c in df.columns if 'eco' in str(c).strip().lower() or 'vehiculo' in str(c).strip().lower() or 'vehículo' in str(c).strip().lower()), None)
        
        if tag_col and eco_col:
            for _, row in df.iterrows():
                tag_val = str(row[tag_col]).strip().replace(" ", "").rstrip(".")
                eco_val = str(row[eco_col]).strip().upper()
                
                # Normalizar ECO
                m = re.search(r"^(AU|CA)-\d{3}", eco_val)
                if m and tag_val and tag_val != "NAN" and tag_val != "":
                    tag_clean = tag_val
                    if tag_clean.isdigit() and len(tag_clean) == 8:
                        tag_clean = "IMDM" + tag_clean
                    tags_map[m.group(0)] = tag_clean
            print(f"  ✅ Se extrajeron {len(tags_map)} tags válidos desde el CSV.")
        else:
            print(f"  ❌ No se encontraron las columnas de 'Tag' y 'Eco' en el CSV. Columnas detectadas: {list(df.columns)}")
            
        try:
            os.remove(downloaded_file)
        except:
            pass

        return tags_map

    except Exception as e:
        print(f"  ❌ Error al intentar exportar los tags como CSV: {e}")
        return {}
    finally:
        # Volver a la primera pestaña (Cierres o Cruces) para dejar el panel en su estado original
        try:
            first_tab = driver.find_element(By.XPATH, "//button[@role='tab'][1]")
            driver.execute_script("arguments[0].click();", first_tab)
            time.sleep(2)
        except:
            pass


def main(backfill_mode=False, meses_objetivo=None, start_from=0, only_tags=False,
         with_tags=False, headless=False, clientes=None, posiciones=None,
         hasta_nuevo_corte=False):
    """Devuelve 0 si terminó bien; 2 si con --hasta-nuevo-corte quedan clientes sin corte nuevo."""
    print("Iniciando RPA para Pase...")
    ciclo = _ciclo_actual()
    estado_cortes = _cargar_estado_cortes()
    completados = {
        numero for numero, info in estado_cortes.items()
        if info.get("ciclo") == ciclo
    } if hasta_nuevo_corte else set()
    numeros_solicitados = {str(c).strip() for c in (clientes or []) if str(c).strip().isdigit()}
    fines_ingestados = {}

    if hasta_nuevo_corte:
        print(f"Ciclo de cortes vigente: {ciclo}")
        if numeros_solicitados and numeros_solicitados <= completados:
            print("✅ Todos los clientes solicitados ya tienen el corte de este ciclo. Nada que hacer.")
            return 0
        clientes = [c for c in (clientes or []) if str(c).strip() not in completados]

    mapa_clientes = _cargar_mapa_clientes()
    all_scraped_tags = {}
    clientes_objetivo = {
        str(cliente).strip().upper()
        for cliente in (clientes or [])
        if str(cliente).strip()
    }
    # El selector actualmente puede mostrar sólo la razón social. Incorporar
    # los alias conocidos permite seguir aceptando números de cliente en CLI.
    clientes_objetivo.update(
        str(mapa_clientes.get("by_number", {}).get(cliente, "")).strip().upper()
        for cliente in list(clientes_objetivo)
        if mapa_clientes.get("by_number", {}).get(cliente)
    )
    posiciones_objetivo = {
        int(posicion) - 1
        for posicion in (posiciones or [])
        if str(posicion).strip().isdigit() and int(posicion) > 0
    }
    
    if not TWOCAPTCHA_API_KEY:
        print("ERROR: Por favor agrega tu TWOCAPTCHA_API_KEY al archivo .env")
        return
        
    if not PASE_USER or not PASE_PASSWORD:
        print("ERROR: Faltan credenciales PASE_USER o PASE_PASSWORD en el archivo .env")
        print("Asegúrate de tener PASE_USER=... y PASE_PASSWORD=... configurados.")
        return

    # Configuración Anti-Detección usando undetected_chromedriver
    chrome_options = uc.ChromeOptions()
    if headless:
        chrome_options.add_argument("--headless=new")
        chrome_options.add_argument("--window-size=1920,1080")
    
    # Forzar descargas a una carpeta controlada para poder leer los archivos
    descargas_dir = os.path.join(os.getcwd(), "descargas_temporales")
    if not os.path.exists(descargas_dir):
        os.makedirs(descargas_dir)
        
    prefs = {
        "download.default_directory": descargas_dir,
        "download.prompt_for_download": False,
        "download.directory_upgrade": True,
        "safebrowsing.enabled": True
    }
    chrome_options.add_experimental_option("prefs", prefs)
    
    # Crear una carpeta local para guardar las cookies y el historial (Perfil Persistente)
    profile_path = os.path.join(os.getcwd(), "chrome_profile")
    
    # Ejecutando con undetected-chromedriver para saltar Radware WAF.
    #
    # La versión ya no se fija en el código: estaba clavada en 149 y cualquier
    # actualización de Chrome rompía el scraper. Se consulta al binario. El
    # binario también se resuelve, porque undetected_chromedriver no trae el
    # descubrimiento de Selenium Manager y en una máquina sin Chrome instalado
    # falla con «Binary Location Must be a String».
    for argumento in argumentos_extra():
        chrome_options.add_argument(argumento)

    binario = resolver_binario()
    if binario:
        chrome_options.binary_location = binario
        print(f"Usando binario de Chrome: {binario}")

    driver = uc.Chrome(
        options=chrome_options,
        user_data_dir=profile_path,
        browser_executable_path=binario,
        driver_executable_path=chromedriver_sistema(),
        version_main=version_mayor(binario),
    )
    
    wait = WebDriverWait(driver, 30)
    
    url = os.getenv('PASE_URL')
    
    try:
        indice_actual = start_from
        num_clientes = start_from + 1  # Se actualizará en la primera pasada
        indices_clientes_objetivo = None
        intentos_login = 0
        max_intentos_login = 3

        while indice_actual < num_clientes:
            print(f"\n{'='*50}")
            print(f"🔄 PROCESANDO CLIENTE {indice_actual + 1} DE {num_clientes if num_clientes > 1 else '?'}")
            print(f"{'='*50}")
            
            print(f"Navegando a: {url}")
            driver.get(url)
            time.sleep(8)
            
            # --- Lógica Anti-WAF (Radware) ---
            if "validate.perfdrive.com" in driver.current_url:
                print("\n" + "="*50)
                print("🚨 WAF de Radware detectado (hCaptcha).")
                print("⚠️ 2Captcha actualmente no soporta hCaptcha.")
                print("👉 POR FAVOR, RESUELVE EL CAPTCHA MANUALMENTE EN LA VENTANA DE CHROME.")
                print("El bot te esperará hasta 90 segundos...")
                print("="*50 + "\n")
                
                try:
                    # Esperar hasta que la URL cambie de validate.perfdrive.com a apps.pase.com.mx
                    wait_waf = WebDriverWait(driver, 90)
                    wait_waf.until(EC.url_contains("apps.pase.com.mx"))
                    print("✅ hCaptcha resuelto manualmente. Continuando con el proceso automático...")
                    time.sleep(3)
                except:
                    print("❌ Se agotó el tiempo esperando a que resolvieras el captcha.")
                    return
            # --- Fin Lógica Anti-WAF ---
            
            # 1. Llenar usuario y contraseña
            print("Esperando los campos de usuario y contraseña...")
            time.sleep(3) # Pausa extra para que termine de cargar el framework (React/Vue)
            user_input = wait.until(EC.presence_of_element_located((By.ID, "username")))
            pwd_input = wait.until(EC.presence_of_element_located((By.ID, "password")))
            
            print("Ingresando credenciales...")
            # Se escriben después del callback del captcha. La aplicación React
            # vuelve a renderizar aquí y borraría valores introducidos antes.
            
            # 2. ReCaptcha
            print("Buscando widget de ReCaptcha para obtener el sitekey...")
            try:
                recaptcha_div = driver.find_element(By.CLASS_NAME, "g-recaptcha")
                sitekey = recaptcha_div.get_attribute("data-sitekey")
                
                if sitekey:
                    print(f"Sitekey encontrado: {sitekey}")
                    
                    # Resolver captcha
                    token = solve_recaptcha(sitekey, driver.current_url)
                    
                    if token:
                        print("Inyectando token en la página...")
                        # Esperar e inyectar de forma robusta por ID o por Name, reintentando si no aparece de inmediato
                        token_inyectado = False
                        for _ in range(10):
                            el_exists = driver.execute_script(
                                """
                                var el = document.getElementById('g-recaptcha-response');
                                if (!el) {
                                    var els = document.getElementsByName('g-recaptcha-response');
                                    if (els && els.length > 0) el = els[0];
                                }
                                if (el) {
                                    el.innerHTML = arguments[0];
                                    el.value = arguments[0];
                                    return true;
                                }
                                return false;
                                """,
                                token,
                            )
                            if el_exists:
                                token_inyectado = True
                                break
                            time.sleep(1)
                        
                        if not token_inyectado:
                            print("⚠️ Advertencia: No se encontró el campo g-recaptcha-response para inyectar el token.")
                        time.sleep(1)
                        
                        # Dato vital: Pase requiere que ejecutemos el callback del captcha
                        print("Ejecutando el callback onRecaptchaValid...")
                        driver.execute_script(
                            "if(typeof onRecaptchaValid !== 'undefined') { onRecaptchaValid(arguments[0]); }",
                            token,
                        )
                        time.sleep(2)
                else:
                    print("No se encontró el data-sitekey en el widget.")
            except Exception as e:
                print(f"Ocurrió un error con ReCaptcha: {e}")
                
            # 3. Clic en Entrar
            print("Haciendo clic en Entrar...")
            # El callback de reCAPTCHA provoca un re-render de React que puede
            # restaurar el estado anterior y vaciar ambos campos.
            user_input = driver.find_element(By.ID, "username")
            pwd_input = driver.find_element(By.ID, "password")
            print("Escribiendo credenciales después de validar el captcha...")
            _set_react_input(driver, user_input, PASE_USER)
            _set_react_input(driver, pwd_input, PASE_PASSWORD)
            time.sleep(1)
            # Algunos despliegues envían el formulario desde el callback del captcha.
            # Si ya aparece el selector de cliente, no debemos seguir esperando un
            # botón de login que dejó de existir.
            client_selector_xpath = (
                "//input[@name='cliente']/preceding-sibling::*[@role='button'][1]"
                " | //input[@name='cliente']/preceding-sibling::div[1]"
                "//*[@role='button']"
            )
            if driver.find_elements(By.XPATH, client_selector_xpath):
                print("El formulario se envió automáticamente después del captcha.")
            else:
                login_xpaths = [
                    "//button[.//span[normalize-space()='Entrar']]",
                    "//button[contains(normalize-space(.), 'Entrar')]",
                    "//button[@type='submit']",
                    "//input[@type='submit']",
                ]
                continue_btn = None
                for login_xpath in login_xpaths:
                    try:
                        continue_btn = WebDriverWait(driver, 5).until(
                            EC.presence_of_element_located((By.XPATH, login_xpath))
                        )
                        break
                    except TimeoutException:
                        continue
                if continue_btn is None:
                    _guardar_diagnostico_pase(driver, descargas_dir, "login", "sin_boton_entrar")
                    raise TimeoutException("No se encontró el botón de acceso ni el selector de cliente")
                driver.execute_script("arguments[0].click();", continue_btn)
            
            # Esperar a que cargue la pantalla de selección de cliente
            print("\nEsperando la pantalla de selección de cliente...")
            
            # El desplegable es un div personalizado de Material-UI. Lo buscamos a través de su input oculto.
            try:
                dropdown_btn = wait.until(
                    EC.presence_of_element_located((By.XPATH, client_selector_xpath))
                )
            except TimeoutException:
                _guardar_diagnostico_pase(
                    driver,
                    descargas_dir,
                    "login",
                    "sin_selector_cliente",
                )
                # Reintentar con credenciales rechazadas puede bloquear la cuenta.
                if "contraseña incorrectos" in driver.page_source:
                    raise RuntimeError(
                        "Pase rechazó las credenciales (Usuario y/o contraseña incorrectos). "
                        "Revisa PASE_USER / PASE_PASSWORD en el .env."
                    )
                intentos_login += 1
                if intentos_login >= max_intentos_login:
                    raise
                print(f"⚠️ No apareció el selector de cliente. Reintentando inicio de sesión "
                      f"({intentos_login + 1} de {max_intentos_login})...")
                continue
            intentos_login = 0
            print("Abriendo el menú desplegable...")
            driver.execute_script("arguments[0].click();", dropdown_btn)
            
            # Esperar a que se despliegue la lista flotante
            time.sleep(1.5)
            
            # Localizar todas las opciones (li con role='option')
            opciones = wait.until(EC.presence_of_all_elements_located((By.XPATH, "//li[@role='option']")))
            num_clientes = len(opciones)

            if clientes_objetivo or posiciones_objetivo:
                indices_objetivo = []
                for opcion_idx, opcion in enumerate(opciones):
                    texto_opcion = opcion.text.strip()
                    numero_opcion = _extraer_numero_cliente(texto_opcion)
                    texto_normalizado = texto_opcion.upper()
                    coincide_cliente = any(
                        objetivo == str(numero_opcion or "").upper()
                        or objetivo in texto_normalizado
                        for objetivo in clientes_objetivo
                    )
                    if numero_opcion and numero_opcion in completados:
                        continue
                    if coincide_cliente or opcion_idx in posiciones_objetivo:
                        indices_objetivo.append(opcion_idx)

                indices_clientes_objetivo = indices_objetivo

                siguiente = next(
                    (idx for idx in indices_objetivo if idx >= indice_actual),
                    None,
                )
                if siguiente is None:
                    print("✅ Ya se procesaron todos los clientes solicitados.")
                    break
                indice_actual = siguiente
            
            if num_clientes > 0 and indice_actual < num_clientes:
                print(f"Seleccionando cliente {indice_actual + 1} de {num_clientes}...")
                empresa_actual = opciones[indice_actual].text.strip()
                numero_cliente_actual = _extraer_numero_cliente(empresa_actual)
                empresa_limpia = _nombre_empresa_pase(empresa_actual)
                if numero_cliente_actual and empresa_limpia != "sin_empresa":
                    mapa_clientes["by_number"][numero_cliente_actual] = empresa_limpia
                    mapa_clientes["by_slot"][str(indice_actual + 1)] = empresa_limpia
                    _guardar_mapa_clientes(mapa_clientes)
                elif empresa_limpia == "sin_empresa":
                    empresa_limpia = mapa_clientes["by_slot"].get(str(indice_actual + 1), "sin_empresa")
                    if empresa_limpia != "sin_empresa":
                        print(
                            f"🔁 Empresa inferida desde posición local del selector "
                            f"({indice_actual + 1}): {empresa_limpia}"
                        )
                print(f"Cliente seleccionado: {empresa_actual}")
                print(f"Empresa usada para respaldo local: {empresa_limpia}")
                driver.execute_script("arguments[0].click();", opciones[indice_actual])
                time.sleep(1)

                print("Haciendo clic en 'Continuar'...")
                btn_continuar = driver.find_element(By.XPATH, "//button[span[contains(text(), 'Continuar')]]")
                driver.execute_script("arguments[0].click();", btn_continuar)
                WebDriverWait(driver, 30).until(
                    EC.invisibility_of_element_located((By.XPATH, client_selector_xpath))
                )

                print(f"\nPanel principal cargado.")

                # --- 5. Descarga de Reportes ---
                print("\nIniciando descarga de reportes de consumo...")

                def modalidad_cargada(driver):
                    try:
                        # Intentar XPath original (cliente 1-4)
                        elem = driver.find_element(By.XPATH, "//span[normalize-space(text())='Modalidad']/following-sibling::h6")
                        text = (elem.get_attribute("textContent") or "").strip()
                        if text:
                            return elem
                    except:
                        pass

                    try:
                        # Fallback: buscar h6 que contiene PREPAGO/POSPAGO/DECENAL directamente
                        elem = driver.find_element(By.XPATH, "//h6[contains(., 'PREPAGO') or contains(., 'POSPAGO') or contains(., 'DECENAL')]")
                        text = (elem.get_attribute("textContent") or "").strip()
                        if text:
                            return elem
                    except:
                        pass

                    return False

                wait_largo = WebDriverWait(driver, 15)
                try:
                    modalidad_elem = wait_largo.until(modalidad_cargada)
                except TimeoutException:
                    _guardar_diagnostico_pase(
                        driver,
                        descargas_dir,
                        empresa_limpia,
                        "sin_modalidad",
                    )
                    raise
                modalidad = (modalidad_elem.get_attribute("textContent") or "").strip().upper()
                print(f"Modalidad detectada: {modalidad}")

                if backfill_mode:
                    periodos_disponibles = _inventariar_periodos_cliente(
                        driver,
                        wait,
                        numero_cliente_actual,
                        empresa_limpia,
                        modalidad,
                    )
                else:
                    # La corrida mensual trabaja sobre el periodo ya visible.
                    # Abrir el inventario altera el estado del Select de MUI.
                    periodos_disponibles = [{"texto": "periodo actual"}]

                try:
                    periodo_por_archivo = {}

                    if not only_tags:
                        if modalidad == "PREPAGO":
                            periodo_por_archivo.update(
                                _descargar_prepago(driver, wait, backfill_mode, meses_objetivo)
                            )
                        elif modalidad not in ("POSPAGO", "DECENAL"):
                            print(f"⚠️ Modalidad '{modalidad}' no soportada, omitiendo descargas.")
                        elif not periodos_disponibles:
                            print(f"Sin periodos descargables para {empresa_limpia}. Continuando con el siguiente cliente.")
                        else:
                            if modalidad == "DECENAL":
                                print("Modalidad DECENAL: usando flujo equivalente a POSPAGO.")
                                periodo_dropdown = wait.until(EC.presence_of_element_located((
                                    By.XPATH,
                                    "//input[@placeholder='Periodo']/preceding-sibling::div[@role='button']",
                                )))
                                driver.execute_script("arguments[0].click();", periodo_dropdown)
                                opciones_decenal = wait.until(
                                    EC.presence_of_all_elements_located((By.XPATH, "//li[@role='option']"))
                                )
                                if not opciones_decenal:
                                    raise TimeoutException("No hay periodos DECENAL disponibles")
                                driver.execute_script("arguments[0].click();", opciones_decenal[0])
                                time.sleep(5)
                            if backfill_mode:
                                periodo_dropdown = wait.until(EC.element_to_be_clickable((By.XPATH, "//input[@placeholder='Periodo']/preceding-sibling::div[@role='button']")))
                                periodo_dropdown.click()
                                time.sleep(1.5)
                                opciones_all = wait.until(EC.presence_of_all_elements_located((By.XPATH, "//li[@role='option']")))
                                n_periodos = len(opciones_all)
                                buckets_pendientes = set(meses_objetivo or [])
                                if buckets_pendientes:
                                    print(f"Modo backfill: {n_periodos} periodos encontrados. Buscando {sorted(buckets_pendientes)}...")
                                else:
                                    print(f"Modo backfill: {n_periodos} periodos encontrados. Descargando todos...")
                                driver.find_element(By.TAG_NAME, 'body').click()
                                time.sleep(1)

                                for i in range(n_periodos):
                                    periodo_dropdown = wait.until(EC.element_to_be_clickable((By.XPATH, "//input[@placeholder='Periodo']/preceding-sibling::div[@role='button']")))
                                    periodo_dropdown.click()
                                    time.sleep(1.5)
                                    opciones_iter = wait.until(EC.presence_of_all_elements_located((By.XPATH, "//li[@role='option']")))
                                    if i >= len(opciones_iter):
                                        break
                                    texto = opciones_iter[i].text
                                    if meses_objetivo and not _periodo_en_rango(texto, meses_objetivo):
                                        print(f"  Saltando periodo fuera del rango: {texto[:50]}...")
                                        driver.find_element(By.TAG_NAME, 'body').click()
                                        time.sleep(0.5)
                                        continue
                                    print(f"  Periodo {i+1}/{n_periodos}: {texto}")
                                    codigo_match = re.match(r"\s*(\d+)-", texto)
                                    metadata = _metadata_periodo_pase(texto, meses_objetivo)
                                    if codigo_match:
                                        periodo_por_archivo[codigo_match.group(1)] = metadata
                                    opciones_iter[i].click()
                                    time.sleep(6)
                                    pre_files = set(os.listdir(descargas_dir))
                                    btn_csv_i = _buscar_boton_csv(driver)
                                    btn_csv_i.click()
                                    time.sleep(10)
                                    downloaded_path = _wait_for_new_csv(descargas_dir, pre_files)
                                    stamped_path = _stamp_download_with_period(downloaded_path, metadata)
                                    if stamped_path:
                                        periodo_por_archivo[os.path.basename(stamped_path)] = metadata
                                    bucket = metadata.get("bucket") if metadata else None
                                    if bucket in buckets_pendientes:
                                        buckets_pendientes.discard(bucket)
                                        if not buckets_pendientes:
                                            print("  ✅ Ya se cubrieron todos los meses objetivo para este cliente.")
                                            break

                                print("✅ Descarga de periodos completada.")
                            else:
                                pre_files = set(os.listdir(descargas_dir))
                                btn_csv_actual = _buscar_boton_csv(driver)
                                print("Descargando archivo CSV del corte actual...")
                                btn_csv_actual.click()
                                time.sleep(5)

                                periodo_dropdown = wait.until(EC.element_to_be_clickable((By.XPATH, "//input[@placeholder='Periodo']/preceding-sibling::div[@role='button']")))
                                texto_periodo = periodo_dropdown.text
                                print(f"Periodo detectado: {texto_periodo}")
                                codigo_match = re.match(r"\s*(\d+)-", texto_periodo)
                                metadata_actual = _metadata_periodo_pase(texto_periodo, meses_objetivo)
                                if codigo_match:
                                    periodo_por_archivo[codigo_match.group(1)] = metadata_actual
                                downloaded_actual = _wait_for_new_csv(descargas_dir, pre_files)
                                stamped_actual = _stamp_download_with_period(downloaded_actual, metadata_actual)
                                if stamped_actual:
                                    periodo_por_archivo[os.path.basename(stamped_actual)] = metadata_actual

                                if _es_mes_calendario_completo(texto_periodo):
                                    print("✅ Es un mes calendario completo. No se necesita descargar el corte anterior.")
                                    time.sleep(5)
                                else:
                                    print("\nCiclo desfasado detectado. Abriendo el menú desplegable para el corte anterior...")
                                    periodo_dropdown.click()
                                    time.sleep(1.5)
                                    opciones_periodo = wait.until(EC.presence_of_all_elements_located((By.XPATH, "//li[@role='option']")))
                                    if len(opciones_periodo) >= 2:
                                        texto_periodo_anterior = opciones_periodo[1].text
                                        codigo_anterior = re.match(r"\s*(\d+)-", texto_periodo_anterior)
                                        if codigo_anterior:
                                            metadata_anterior = _metadata_periodo_pase(
                                                texto_periodo_anterior,
                                                meses_objetivo,
                                            )
                                            periodo_por_archivo[codigo_anterior.group(1)] = metadata_anterior
                                        else:
                                            metadata_anterior = _metadata_periodo_pase(
                                                texto_periodo_anterior,
                                                meses_objetivo,
                                            )
                                        print("Seleccionando el corte del mes anterior cerrado...")
                                        opciones_periodo[1].click()
                                        time.sleep(6)
                                        pre_files = set(os.listdir(descargas_dir))
                                        btn_csv_anterior = _buscar_boton_csv(driver)
                                        print("Descargando archivo CSV del corte anterior...")
                                        btn_csv_anterior.click()
                                        print("\nEsperando 15 segundos para asegurar que ambos archivos se terminen de descargar...")
                                        time.sleep(15)
                                        downloaded_prev = _wait_for_new_csv(descargas_dir, pre_files)
                                        stamped_prev = _stamp_download_with_period(downloaded_prev, metadata_anterior)
                                        if stamped_prev:
                                            periodo_por_archivo[os.path.basename(stamped_prev)] = metadata_anterior
                                    else:
                                        print("No hay suficientes periodos en el historial para descargar uno anterior.")

                                print("✅ Descargas completadas para esta empresa.")

                    if only_tags or with_tags:
                        scraped = _scrape_tags(driver, wait)
                        all_scraped_tags.update(scraped)

                    if not only_tags:
                        # === INGESTA A BIGQUERY ===
                        from bigquery import bq_ingestion
                        time.sleep(3)
                        archivos = os.listdir(descargas_dir)
                        archivos_csv = [os.path.join(descargas_dir, f) for f in archivos if f.endswith('.csv')]

                        if archivos_csv:
                            print(f"🚀 Se encontraron {len(archivos_csv)} archivo(s) CSV. Procesando datos descargados...")
                            for archivo in archivos_csv:
                                empresa_archivo = empresa_limpia
                                numero_cliente_archivo = _extraer_numero_cliente_archivo(archivo)
                                if empresa_archivo == "sin_empresa" and numero_cliente_archivo:
                                    empresa_archivo = mapa_clientes["by_number"].get(numero_cliente_archivo, "sin_empresa")
                                    if empresa_archivo != "sin_empresa":
                                        print(
                                            f"🔁 Empresa inferida desde mapa local para cliente "
                                            f"{numero_cliente_archivo}: {empresa_archivo}"
                                        )
                                try:
                                    df_limpio = bq_ingestion.procesar_pase(archivo, empresa=empresa_archivo)
                                    if df_limpio is not None:
                                        bq_ingestion.ingest_to_bigquery(df_limpio)
                                    fin_corte = _fin_corte_archivo(archivo)
                                    if numero_cliente_actual and fin_corte:
                                        fines_ingestados[numero_cliente_actual] = max(
                                            fin_corte, fines_ingestados.get(numero_cliente_actual, "")
                                        )
                                except Exception as e:
                                    print(f"❌ Error al procesar datos descargados de {archivo}: {e}")
                                finally:
                                    respaldo_dir = os.path.join(os.getcwd(), "respaldo_descargas")
                                    import sys
                                    raiz_proyecto = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
                                    if raiz_proyecto not in sys.path:
                                        sys.path.append(raiz_proyecto)
                                    import gcs_uploader
                                    year_override = None
                                    month_override = None
                                    name_tag = None
                                    archivo_base = os.path.basename(archivo)
                                    metadata = periodo_por_archivo.get(archivo_base)
                                    codigo_archivo = re.search(r"\.(\d+)\.csv$", archivo_base, re.IGNORECASE)
                                    selected_bucket = meses_objetivo[0] if meses_objetivo and len(set(meses_objetivo)) == 1 else None
                                    if metadata:
                                        bucket = metadata.get("bucket")
                                        if bucket:
                                            year_override, month_override = bucket
                                        name_tag = metadata.get("label")
                                    elif codigo_archivo and codigo_archivo.group(1) in periodo_por_archivo:
                                        metadata = periodo_por_archivo[codigo_archivo.group(1)]
                                        bucket = metadata.get("bucket")
                                        if bucket:
                                            year_override, month_override = bucket
                                        name_tag = metadata.get("label")
                                    if not (year_override and month_override) and selected_bucket:
                                        year_override, month_override = selected_bucket
                                    elif backfill_mode and meses_objetivo and len(set(meses_objetivo)) == 1:
                                        year_override, month_override = meses_objetivo[0]

                                    gcs_uploader.subir_y_borrar_local(
                                        archivo,
                                        'Pase',
                                        empresa=empresa_archivo,
                                        year=year_override,
                                        month=month_override,
                                        name_tag=name_tag,
                                    )
                        else:
                            print("⚠️ No se encontraron archivos CSV en la carpeta temporal.")

                except Exception as e:
                    import traceback
                    print(f"⚠️ Error en descargas/ingesta: {e}")
                    traceback.print_exc()
                    _guardar_diagnostico_pase(
                        driver,
                        descargas_dir,
                        empresa_limpia,
                        "descarga",
                    )
                
                if hasta_nuevo_corte and numero_cliente_actual:
                    fin_nuevo = fines_ingestados.get(numero_cliente_actual)
                    previo = estado_cortes.get(numero_cliente_actual, {})
                    if fin_nuevo and fin_nuevo > previo.get("ultimo_fin", ""):
                        estado_cortes[numero_cliente_actual] = {
                            "empresa": empresa_limpia,
                            "ciclo": ciclo,
                            "ultimo_fin": fin_nuevo,
                            "actualizado": datetime.datetime.now().isoformat(timespec="seconds"),
                        }
                        _guardar_estado_cortes(estado_cortes)
                        completados.add(numero_cliente_actual)
                        print(f"✅ Corte nuevo para {empresa_limpia}: hasta {fin_nuevo}. Ciclo {ciclo} completado.")
                    else:
                        print(
                            f"⏳ Sin corte nuevo para {empresa_limpia} (último registrado: "
                            f"{previo.get('ultimo_fin') or 'ninguno'}). Se reintentará en la próxima corrida."
                        )

                # --- 6. Cerrar Sesión ---
                print("\nCerrando sesión para continuar con la siguiente empresa...")
                time.sleep(1.5)  # Esperar que desaparezcan overlays/backdrops de MUI
                menu_btn = wait.until(EC.element_to_be_clickable((By.XPATH, "//button[@aria-label='More']")))
                driver.execute_script("arguments[0].click();", menu_btn)
                time.sleep(1)
                
                # Clic en Cerrar Sesión
                logout_btn = wait.until(EC.element_to_be_clickable((By.XPATH, "//a[contains(text(), 'Cerrar Sesión')]")))
                logout_btn.click()
                time.sleep(1)
                
                print("Confirmando el cierre de sesión en la ventana emergente...")
                confirmar_logout_btn = wait.until(EC.element_to_be_clickable((By.XPATH, "//button[span[translate(text(), 'ACEPTAR', 'aceptar')='aceptar']]")))
                confirmar_logout_btn.click()
                
                print("Esperando volver a la pantalla de inicio de sesión...")
                wait.until(EC.url_contains("apps.pase.com.mx/uc"))
                time.sleep(3)
                
            else:
                print("No se encontraron clientes o se alcanzó el límite.")
            
            indice_actual += 1
            if (
                (clientes_objetivo or posiciones_objetivo)
                and indices_clientes_objetivo is not None
                and not any(idx >= indice_actual for idx in indices_clientes_objetivo)
            ):
                print("✅ Todos los clientes solicitados fueron procesados.")
                break

        if (only_tags or with_tags) and all_scraped_tags:
            json_path = os.path.join("HTML_PASE", "tags_mapeados.json")
            os.makedirs(os.path.dirname(json_path), exist_ok=True)
            existing_tags = {}
            if os.path.exists(json_path):
                try:
                    with open(json_path, "r", encoding="utf-8") as fh:
                        existing_tags = json.load(fh)
                except Exception:
                    pass
            existing_tags.update(all_scraped_tags)
            with open(json_path, "w", encoding="utf-8") as fh:
                json.dump(existing_tags, fh, ensure_ascii=False, indent=2)
            print(f"✅ Se guardaron {len(all_scraped_tags)} tags (Total consolidado: {len(existing_tags)}) en {json_path}")

        if hasta_nuevo_corte:
            pendientes = sorted(numeros_solicitados - completados)
            if pendientes:
                print(f"⏳ Clientes sin corte nuevo en el ciclo {ciclo}: {', '.join(pendientes)}")
                return 2
        return 0

    except Exception as e:
        print(f"Ocurrió un error en el flujo: {type(e).__name__} - {e}")
        raise
    finally:
        print("Cerrando el navegador...")
        driver.quit()

if __name__ == "__main__":
    import argparse
    parser = argparse.ArgumentParser(description="PASE RPA Scraper")
    parser.add_argument("--backfill", action="store_true", help="Ejecutar en modo backfill")
    parser.add_argument("--only-tags", action="store_true", help="Solo descargar mapeo de Tags")
    parser.add_argument("--with-tags", action="store_true", help="Descargar consumos y mapeo de Tags")
    parser.add_argument("--clientes", help="Números o nombres de clientes separados por coma")
    parser.add_argument("--posiciones", help="Posiciones de clientes separadas por coma (por ejemplo: 3)")
    parser.add_argument(
        "--hasta-nuevo-corte",
        action="store_true",
        help="Omitir clientes que ya tienen el corte del ciclo vigente y salir con código 2 si alguno sigue pendiente",
    )
    args = parser.parse_args()
    clientes = [item.strip() for item in (args.clientes or "").split(",") if item.strip()]
    posiciones = [item.strip() for item in (args.posiciones or "").split(",") if item.strip()]
    codigo = main(
        backfill_mode=args.backfill,
        only_tags=args.only_tags,
        with_tags=args.with_tags,
        clientes=clientes,
        posiciones=posiciones,
        hasta_nuevo_corte=args.hasta_nuevo_corte,
    )
    # main() devuelve None en las salidas tempranas por error (credenciales, WAF).
    raise SystemExit(1 if codigo is None else codigo)
