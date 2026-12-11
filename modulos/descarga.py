"""
MÓDULO 3: Detección y descarga de archivos (Web Scraping)
==========================================================

Obtiene la lista de movimientos del expediente extrayendo del HTML.
Descarga archivos navegando a los enlaces en el navegador automatizado.
"""

from bs4 import BeautifulSoup
from selenium.webdriver.common.by import By
from selenium.webdriver.support.ui import WebDriverWait
from selenium.webdriver.support import expected_conditions as EC
from pathlib import Path
import re
import time
from datetime import date, datetime
from urllib.parse import urljoin
from typing import List, Optional

from modulos.logger import crear_logger
from modulos.excepciones import ErrorDescarga
from modulos.modelos import Archivo, Movimiento
from modulos.conversion import memoria_disponible_mb
from modulos.concurrencia import UMBRAL_RAM_NAVEGADOR_MB
from modulos.progreso import PROGRESO_CADA_N_ARCHIVOS
from modulos.url_login import url_es_login

logger = crear_logger(__name__)


def _leer_filas_pagina(driver) -> list:
    """
    Lee, en un solo execute_script (un solo viaje de ida y vuelta a
    Chrome), las filas de la tabla de movimientos de la página actual:
    fecha/tipo/fojas/descripción (celdas 0-3, mismo orden que
    modulos/navegacion.py: Fecha | Tipo | Fojas | Descripción | Opciones)
    y cuántos botones de descarga (data-testid='GetAppIcon') tiene cada
    fila — una fila puede tener más de uno.

    El índice de botón de una fila, dentro de esta página, es la suma
    acumulada de n_botones de las filas anteriores: coincide con el orden
    que usa SELECTOR_BOTON_DESCARGA (busca en todo <table>, no por fila),
    porque los íconos aparecen en el DOM en el mismo orden que sus filas.

    Retorna list[dict] con {fecha, tipo, fojas, descripcion, n_botones},
    o [] si no se pudo leer (nunca None: simplifica a quien llama).
    """
    script = r"""
        var filas = document.querySelectorAll('table tbody tr');
        var resultado = [];
        for (var i = 0; i < filas.length; i++) {
            var fila = filas[i];
            var celdas = fila.querySelectorAll('td');
            var n_botones = fila.querySelectorAll("[data-testid='GetAppIcon']").length;
            if (celdas.length >= 4) {
                // Diseño viejo: una celda por columna.
                resultado.push({
                    fecha: (celdas[0].textContent || '').trim(),
                    tipo: (celdas[1].textContent || '').trim(),
                    fojas: (celdas[2].textContent || '').trim(),
                    descripcion: (celdas[3].textContent || '').trim(),
                    n_botones: n_botones,
                });
            } else if (celdas.length >= 1) {
                // Diseño nuevo: UNA celda por fila con una grilla adentro
                // (fecha con hora | chip de tipo | fojas | descripción + origen | opciones).
                var celda = celdas[0];
                var m = (celda.textContent || '').match(/\d{2}\/\d{2}\/\d{4}(\s+\d{1,2}:\d{2})?/);
                if (!m) { continue; }
                var chip = celda.querySelector('.MuiChip-root');
                var desc = celda.querySelector('.MuiGrid-grid-md-6 span') || celda.querySelector('span:not(.MuiChip-label)');
                resultado.push({
                    fecha: m[0].replace(/\s+/g, ' ').trim(),
                    tipo: chip ? (chip.getAttribute('title') || chip.textContent || '').trim() : '',
                    fojas: '',
                    descripcion: desc ? (desc.textContent || '').trim() : '',
                    n_botones: n_botones,
                });
            }
        }
        return resultado;
    """
    try:
        filas = driver.execute_script(script)
        if not filas:
            # Diagnóstico: si Mesa Virtual cambió la estructura de la tabla,
            # esto muestra qué hay realmente en la página.
            try:
                diag = driver.execute_script("""
                    var tr = document.querySelectorAll('table tbody tr');
                    var tds = [];
                    for (var i = 0; i < Math.min(tr.length, 5); i++) {
                        tds.push(tr[i].querySelectorAll('td').length);
                    }
                    var limpio = function(el) {
                        return el ? el.outerHTML.replace(/ (class|style|tabindex|type)="[^"]*"/g, '') : null;
                    };
                    return {tablas: document.querySelectorAll('table').length, tr: tr.length,
                            tds_primeras_filas: tds,
                            fila1: limpio(tr[0]), fila2: limpio(tr[1])};
                """)
                logger.warning(f"_leer_filas_pagina: 0 filas legibles. Diagnóstico: {diag}")
            except Exception:
                pass
        return filas or []
    except Exception:
        logger.debug("No se pudieron leer las filas de la página actual", exc_info=True)
        return []


def huella_fila(fila: dict) -> str:
    """
    Huella estable de una fila de movimiento, para detectar continuidad
    entre una descarga completa y una actualización incremental posterior.

    Deliberadamente NO incluye la celda de "Opciones" (sus tooltips varían
    entre versiones de Material-UI) ni el conteo de botones (dos filas
    con el mismo contenido pero con un adjunto que se agregó/quitó después
    seguirían siendo "la misma fila" a efectos de anclar la secuencia).
    """
    partes = [fila.get('fecha', ''), fila.get('tipo', ''), fila.get('fojas', ''), fila.get('descripcion', '')]
    texto = '|'.join(re.sub(r'\s+', ' ', (p or '')).strip() for p in partes)
    return texto[:200]


class EstrategiaCompleta:
    """
    Estrategia por defecto de descargar_todo_por_paginas(): baja todos los
    botones de cada página, sin cortar nunca por cuenta propia (sólo
    termina cuando Mesa Virtual no tiene más páginas).

    De paso, en la página 1, guarda las huellas de las primeras filas y el
    total de filas del expediente — la próxima actualización incremental
    (EstrategiaIncremental) los necesita como punto de referencia, así que
    TODA descarga completa deja esos datos disponibles para el futuro.
    """

    def __init__(self):
        self.huellas_iniciales: list = []
        self.total_filas_final = None
        # A diferencia de EstrategiaIncremental, acá no se conoce el total
        # de antemano: se sigue estimando como siempre (_detectar_total_movimientos).
        self.total_esperado = None

    def botones_para_pagina(self, descargador, driver, pagina_actual, cantidad_botones):
        if pagina_actual == 1:
            filas = _leer_filas_pagina(driver)
            self.huellas_iniciales = [huella_fila(f) for f in filas[:5]]
            # total_filas_final sólo se fija si también se pudieron capturar
            # las huellas: guardar un total sin huellas dejaría el registro
            # con total_filas != None pero huellas_json vacío, y la próxima
            # actualización incremental jamás podría anclar (siempre
            # terminaría en ErrorDescarga("NO_SE_PUDO_ALINEAR")) sin que el
            # gate de la ruta (que sólo mira total_filas) lo detecte.
            if self.huellas_iniciales:
                rango = descargador._leer_rango_filas(driver)
                if rango:
                    self.total_filas_final = rango[2]
        return list(range(cantidad_botones)), True


class EstrategiaDesdeFecha:
    """
    Descarga solo los movimientos con fecha >= ``desde`` (descarga parcial).

    Si NINGUNA fila tiene exactamente la fecha elegida, se empieza desde la
    fecha inmediata anterior: se incluyen también todas las filas de la
    fecha más cercana anterior a ``desde`` (el escrito vigente a esa fecha).

    Mesa Virtual lista los movimientos en orden cronológico, del más nuevo
    al más viejo: apenas aparece una fila que queda fuera del rango, se baja
    lo que corresponda de esa página y se corta la paginación (no hace
    falta recorrer las páginas más viejas). Las filas con fecha ilegible
    se incluyen: es preferible que sobre un archivo a que falte.

    No deja huellas ni total de filas (``huellas_iniciales`` vacío,
    ``total_filas_final`` None): un PDF parcial no puede servir de base
    para una actualización incremental.
    """

    def __init__(self, desde: date):
        self.desde = desde
        self.huellas_iniciales: list = []
        self.total_filas_final = None
        # Progreso: el total que se informa al usuario es la cantidad de
        # archivos de la SELECCIÓN (no los del expediente entero, que
        # confundiría). Se conoce de verdad recién al llegar al corte
        # (total_esperado, exacto); antes es lo seleccionado hasta la
        # página actual (total_estimado, provisorio).
        self.total_esperado = None
        self.total_estimado = None
        self._seleccionados = 0
        # Estado entre páginas (las filas de una misma fecha pueden quedar
        # partidas entre dos páginas):
        self._hubo_fecha_exacta = False
        self._fecha_anterior = None  # fecha anterior más cercana a ``desde``

    def _fecha_fila(self, fila):
        """Fecha de la fila como date, o None si no se puede interpretar."""
        try:
            # La fecha puede traer hora ("09/02/2026 11:24"): se usa solo el día.
            m = re.search(r'(\d{2})/(\d{2})/(\d{4})', fila.get('fecha') or '')
            return date(int(m.group(3)), int(m.group(2)), int(m.group(1))) if m else None
        except ValueError:
            return None

    def _incluir(self, fecha) -> bool:
        """¿Se descarga una fila con esta fecha? (None = ilegible = sí)."""
        if fecha is None or fecha >= self.desde:
            if fecha == self.desde:
                self._hubo_fecha_exacta = True
            return True
        # Fila anterior a ``desde``: solo entra si no hubo fecha exacta y es
        # de la fecha anterior más cercana (la primera que aparece).
        if self._hubo_fecha_exacta:
            return False
        if self._fecha_anterior is None:
            self._fecha_anterior = fecha
        return fecha == self._fecha_anterior

    def botones_para_pagina(self, descargador, driver, pagina_actual, cantidad_botones):
        filas = _leer_filas_pagina(driver)
        if not filas:
            raise ErrorDescarga("NO_SE_PUDO_LEER_FILAS")

        indices = []
        indice_boton_actual = 0
        llego_al_limite = False
        for fila in filas:
            n_botones = fila.get('n_botones', 0) or 0
            if self._incluir(self._fecha_fila(fila)):
                indices.extend(range(indice_boton_actual, indice_boton_actual + n_botones))
            else:
                llego_al_limite = True
            indice_boton_actual += n_botones

        self._seleccionados += len(indices)
        if llego_al_limite:
            self.total_esperado = self._seleccionados
        else:
            self.total_estimado = self._seleccionados
        return indices, not llego_al_limite


class EstrategiaIncremental:
    """
    Descarga solo los movimientos nuevos desde la última descarga
    completa/actualización de este expediente.

    Ancla en FILAS, no en botones: usa el offset absoluto de fila
    ``(pagina_actual - 1) * tam_pagina + i`` (no un contador corrido,
    porque el reciclaje de Chrome puede devolver una página real menor a
    la objetivo — ver _reciclar_navegador_en_pagina) y compara contra
    ``delta`` = total_filas_actual - total_filas_previo.

    Corta cuando:
    - encuentra dónde arranca la secuencia de huellas de la descarga
      anterior (``posicion_ancla``): a partir de ahí, lo que sigue ya se
      descargó antes, más allá de cuánto diga ``delta``; o
    - agotó ``delta`` filas más un margen de páginas de seguridad sin
      encontrar esa secuencia (probablemente el expediente cambió de
      forma no incremental) — en ese caso levanta ``ErrorDescarga``.

    ``posicion_ancla == delta`` es el caso limpio (nada intercalado).
    ``posicion_ancla < delta`` significa que se vieron movimientos por
    debajo del ancla que no estaban antes (fecha de firma anterior a la
    de carga, algo común en este fuero): se entrega igual lo descargado,
    pero quien orquesta (PipelineDescargador.ejecutar) debe marcar el
    resultado como parcial.
    """

    ANCHO_SEGURIDAD_PAGINAS = 2

    def __init__(self, delta: int, huellas_previas: list, tam_pagina: int):
        self.delta = delta
        self.huellas_previas = list(huellas_previas or [])
        self.tam_pagina = max(int(tam_pagina or 1), 1)
        self.posicion_ancla = None
        self.total_esperado = None
        # Huellas de las primeras filas TAL COMO ESTÁN AHORA (no las previas):
        # si esta actualización resulta exitosa, son el punto de referencia
        # para la PRÓXIMA actualización incremental. Mismo nombre de atributo
        # que EstrategiaCompleta para que el caller no tenga que distinguir.
        self.huellas_iniciales: list = []
        self._acumulado = 0
        self._limite_filas = delta + self.tam_pagina * self.ANCHO_SEGURIDAD_PAGINAS

    def _matchea_secuencia(self, filas_pagina, desde_indice) -> bool:
        """
        ¿Lo que sigue desde filas_pagina[desde_indice] coincide con el
        principio de huellas_previas? Si la página se corta antes de que
        alcance para comparar toda la secuencia previa, se compara solo
        con lo que sí hay disponible en esta página (la próxima llamada,
        ya en la siguiente página, seguiría verificando el resto si hiciera
        falta — en la práctica, con ANCHO_SEGURIDAD_PAGINAS de margen, esto
        no suele importar: la huella[0] sola ya es una coincidencia fuerte).
        """
        disponibles = filas_pagina[desde_indice:desde_indice + len(self.huellas_previas)]
        if not disponibles:
            return False
        for fila, esperada in zip(disponibles, self.huellas_previas):
            if huella_fila(fila) != esperada:
                return False
        return True

    def botones_para_pagina(self, descargador, driver, pagina_actual, cantidad_botones):
        filas = _leer_filas_pagina(driver)
        if not filas:
            raise ErrorDescarga("NO_SE_PUDO_LEER_FILAS")

        if pagina_actual == 1:
            self.huellas_iniciales = [huella_fila(f) for f in filas[:5]]

        offset_base = (pagina_actual - 1) * self.tam_pagina
        indices = []
        indice_boton_actual = 0
        filas_procesadas = 0
        ancla_en_esta_pagina = False

        for i, fila in enumerate(filas):
            offset_absoluto = offset_base + i

            if self.posicion_ancla is None and self.huellas_previas and self._matchea_secuencia(filas, i):
                self.posicion_ancla = offset_absoluto
                ancla_en_esta_pagina = True
                break  # lo que sigue desde acá ya se descargó antes

            n_botones = fila.get('n_botones', 0) or 0
            if offset_absoluto < self.delta:
                indices.extend(range(indice_boton_actual, indice_boton_actual + n_botones))
            indice_boton_actual += n_botones
            filas_procesadas += 1

        self._acumulado += len(indices)

        if ancla_en_esta_pagina:
            self.total_esperado = self._acumulado
            return indices, False

        filas_vistas_total = offset_base + filas_procesadas
        if filas_vistas_total >= self.delta:
            # Ya se cubrieron todas las filas "nuevas" (offset < delta): se
            # sigue paginando sin descargar nada más, solo para confirmar el
            # ancla dentro del margen de seguridad.
            if self.total_esperado is None:
                self.total_esperado = self._acumulado
            if filas_vistas_total >= self._limite_filas:
                raise ErrorDescarga("NO_SE_PUDO_ALINEAR")

        return indices, True


class DescargadorArchivos:
    """Cliente para descargar archivos de un expediente (Web Scraping)."""

    def __init__(self, cliente_selenium, carpeta_temp, timeout=60, tamanio_lote=3, crear_cliente_fn=None,
                 fn_reconectar=None):
        """
        Inicializa el descargador de archivos.

        Args:
            cliente_selenium: Instancia de ClienteSelenium con navegador abierto
            carpeta_temp: Path de la carpeta temporal
            timeout: Timeout para esperados (segundos)
            tamanio_lote: Cantidad de archivos a descargar antes de reciclar navegador
            crear_cliente_fn: Función lambda para recrear cliente (para reciclaje de navegador,
                usado por descargar_archivos()/el reciclaje reactivo ante driver muerto)
            fn_reconectar: Callable sin argumentos que crea un cliente nuevo Y vuelve a
                buscar el expediente (dejando la tabla en página 1), para el reciclaje
                PROACTIVO de descargar_todo_por_paginas() (ver _reciclar_navegador_en_pagina).
                Distinto de crear_cliente_fn porque acá hay que reponer también la búsqueda,
                no solo el navegador.
        """
        self.cliente = cliente_selenium
        self.carpeta_temp = Path(carpeta_temp)
        self.timeout = timeout
        self.tamanio_lote = tamanio_lote  # Descargar N archivos, luego reciclar
        self.crear_cliente_fn = crear_cliente_fn  # Función para reciclar navegador
        self.fn_reconectar = fn_reconectar  # Función para reciclaje proactivo por página
        self.contador_descargas = 0  # Contador de descargas para reciclaje preventivo
        self._ultimo_fallo_fue_auth = False  # True si el último intento falló por sesión expirada
        self.carpeta_temp.mkdir(parents=True, exist_ok=True)

    def obtener_movimientos(self, expediente_id, max_movimientos=30):
        """
        Obtiene movimientos del expediente extrayendo del HTML de TODAS las páginas.

        Implementa paginación automática:
        1. Extrae movimientos de la página actual
        2. Detecta si hay más páginas (botón "Siguiente" o indicador de página)
        3. Navega a la siguiente página y repite
        4. Detiene cuando alcanza max_movimientos (evita memory crash)
        5. Devuelve lista completa de movimientos encontrados

        Args:
            expediente_id: ID del expediente (puede ser el número o ID interno)
            max_movimientos: Máximo de movimientos a obtener (default 30, evita crashes)

        Retorna:
            list: Lista de movimientos con sus archivos adjuntos

        Lanza:
            ErrorDescarga: Si hay error en la navegación
        """
        print("\n[LIST] Obteniendo lista de movimientos (con paginación)...")
        print(f"     [LIMIT] Máximo {max_movimientos} movimientos (previene crashes)")

        try:
            driver = self.cliente.driver
            movimientos = []
            pagina_actual = 1

            while len(movimientos) < max_movimientos:
                print(f"\n    Procesando página {pagina_actual}...")
                time.sleep(1)

                # Extraer HTML de la página
                html = driver.page_source
                soup = BeautifulSoup(html, "html.parser")

                # Buscar la tabla de movimientos
                tablas = soup.find_all("table")
                if not tablas:
                    print("   [WARN]  No se encontró tabla de movimientos")
                    break

                tabla = tablas[0]  # Primera tabla es la de movimientos
                filas = tabla.find_all("tr")

                if not filas:
                    print("   [WARN]  No hay filas en la tabla")
                    break

                print(f"      > Encontradas {len(filas)} filas en esta página")

                # ESTRATEGIA: Solo obtener enlaces de DESCARGA (segundo <a> en cada fila)
                # El primer <a> es preview, el segundo es descarga
                try:
                    # Buscar solo el segundo <a> de cada fila (descarga)
                    enlaces_descarga = driver.find_elements(By.XPATH, "//table//tbody//tr//a[2]")
                    print(f"      > Total enlaces de DESCARGA encontrados: {len(enlaces_descarga)}")
                except:
                    enlaces_descarga = []

                movimientos_pagina = 0

                for fila_idx, fila in enumerate(filas, 1):
                    # Obtener descripción de la fila
                    texto_fila = fila.get_text(strip=True)

                    # Extraer información del movimiento
                    movimiento = {
                        'indice': len(movimientos) + fila_idx,  # Índice global
                        'descripcion': texto_fila[:150],  # Primeros 150 caracteres
                        'enlaces_descarga': [],
                        'pagina': pagina_actual,  # Registrar en qué página estaba
                    }

                    # Obtener el enlace de descarga de esta fila
                    if fila_idx <= len(enlaces_descarga):
                        try:
                            elem = enlaces_descarga[fila_idx - 1]  # Índice 0-based
                            href = elem.get_attribute('href') or ''
                            print(f"         [FILA {fila_idx}] [DESCARGA] {href[:60]}...")

                            # Agregar enlace de descarga
                            if href:
                                movimiento['enlaces_descarga'].append({
                                    'href': href,
                                    'texto': f'descarga_{fila_idx}',
                                    'es_pdf': True,
                                })
                                print(f"                [OK] Agregado para descargar")

                            # Agregar si tiene enlace
                            if movimiento['enlaces_descarga']:
                                movimientos.append(movimiento)
                                movimientos_pagina += 1
                        except Exception as e:
                            print(f"         [ERROR] Error procesando fila {fila_idx}: {str(e)[:50]}")
                    else:
                        print(f"         [SKIP] Fila {fila_idx} sin enlace de descarga disponible")

                print(f"      [OK] {movimientos_pagina} movimiento(s) con archivos en esta página")

                # Verificar si alcanzamos el límite de movimientos
                if len(movimientos) >= max_movimientos:
                    print(f"\n    [LIMIT] Límite de {max_movimientos} movimientos alcanzado")
                    break

                # Detectar si hay siguiente página
                hay_siguiente = self._navegar_siguiente_pagina(driver)

                if not hay_siguiente:
                    print(f"\n    Fin de la paginación")
                    break

                pagina_actual += 1

            print(f"\n    Total movimientos con archivos (todas las páginas): {len(movimientos)}")
            return movimientos

        except ErrorDescarga:
            raise
        except Exception as e:
            logger.error(f"Error obteniendo movimientos: {e}", exc_info=True)
            raise ErrorDescarga(f"Error obteniendo movimientos: {e}") from e

    # Patrones del indicador de paginación. El tercero es deliberadamente
    # genérico y por eso peligroso: también matchea carátulas ("21 de 2024").
    # Se conserva tal cual estaba porque _navegar_siguiente_pagina depende de
    # él para saber cuándo frenar, pero NO se usa solo para estimar totales
    # (ver _leer_rango_filas, que exige la forma de rango con guión).
    _PATRONES_PAGINA = (
        r"[Pp]á?gina\s+(\d+)\s+de\s+(\d+)",  # Página 1 de 14
        r"page\s+(\d+)\s+of\s+(\d+)",        # page 1 of 14
        r"(\d+)\s+de\s+(\d+)",               # 1 de 14 (solo números)
    )

    # Etiqueta de Material-UI TablePagination: "1–10 de 213".
    # El guión puede venir como -, – (en dash) o — (em dash) según la versión.
    _SELECTORES_TOTAL_FILAS = (
        # Paginador propio de Mesa Virtual (visto en vivo, dic-2026):
        # <div class="Pagination-pagination"><span class="Pagination-rowsLabel">1-10 de 81</span>.
        # Sin este selector, la lectura estricta (actualización incremental)
        # no encontraba el total y abortaba con "No pudimos confirmar el estado".
        "span.Pagination-rowsLabel",
        "[class*='Pagination-rowsLabel']",
        "p.MuiTablePagination-displayedRows",
        "p.MuiTablePagination-caption",                  # MUI v4
        "[class*='MuiTablePagination-displayedRows']",
        "[class*='MuiTablePagination-caption']",
        "[class*='TablePagination'] p",
    )
    # Los tres números aceptan separador de miles ("1.001–1.010 de 2.130").
    _RE_RANGO_TOTAL = re.compile(
        r"([\d.,]+)\s*[-–—]\s*([\d.,]+)\s+(?:de|of)\s+(m[áa]s\s+de\s+|more\s+than\s+)?([\d.,]+)",
        re.IGNORECASE,
    )
    # Cota de cordura: un expediente no tiene 2024 páginas de movimientos, pero
    # un año sí parece un total válido si el regex pesca la carátula.
    _MAX_FILAS_RAZONABLE = 20000

    # Sentinel para distinguir "no se pasó paginacion_cacheada" (calcularla)
    # de "se pasó, y es None" (ya se buscó en esta página y no había). Sin
    # esto, _navegar_siguiente_pagina y _detectar_total_movimientos no podrían
    # compartir una sola lectura de driver.page_source por página.
    _SIN_CACHE = object()

    def _detectar_paginacion(self, driver):
        """
        Lee el indicador "Página X de Y" del page_source.

        Retorna:
            (pagina_actual, total_paginas) o None si no se encontró.
        """
        try:
            html = driver.page_source
            for patron in self._PATRONES_PAGINA:
                matches = re.findall(patron, html, re.IGNORECASE)
                if matches:
                    # Último match: el indicador de paginación suele estar al
                    # final del documento, después del contenido de la tabla.
                    return int(matches[-1][0]), int(matches[-1][1])
        except Exception:
            pass
        return None

    def _parsear_rango_total(self, texto):
        """
        Busca el patrón "1–10 de 213" dentro de un texto ya obtenido, sin
        tocar el driver. Separado de _leer_rango_filas para poder cortar la
        búsqueda apenas hay un match, en vez de siempre revisar el resto.

        Retorna:
            (desde, hasta, total_filas) o None si el texto no matchea o el
            match no es un total utilizable.
        """
        match = self._RE_RANGO_TOTAL.search(texto)
        if not match:
            return None

        if match.group(3):
            # "1–10 de más de 10": MUI con count=-1 (total desconocido).
            # Es una cota inferior, no un total: no sirve como denominador.
            return None

        try:
            desde = int(re.sub(r"[.,]", "", match.group(1)))
            hasta = int(re.sub(r"[.,]", "", match.group(2)))
            total = int(re.sub(r"[.,]", "", match.group(4)))
        except ValueError:
            return None

        if 0 < desde <= hasta <= total <= self._MAX_FILAS_RAZONABLE:
            return desde, hasta, total
        return None

    def _leer_rango_filas(self, driver, estricto=False):
        """
        Lee la etiqueta de paginación de Material-UI ("1–10 de 213") para saber
        cuántas FILAS tiene el expediente en total.

        Se busca por selector del DOM y no con un regex sobre todo el HTML: la
        etiqueta tiene una clase propia, y limitar la búsqueda a ese elemento
        evita pescar cualquier "N de M" suelto del contenido (una carátula tipo
        "21 de 2024" daría un total absurdo).

        Corta apenas encuentra un match utilizable: cada selector es un
        round-trip a Chrome, y probarlos todos aunque el primero ya haya
        contestado es puro tiempo tirado — esto corre una vez por página,
        no una vez por archivo, pero en un expediente de varias páginas suma.

        Args:
            estricto: si es True, no cae al regex de respaldo sobre TODO
                driver.page_source (puede matchear un "N de M" suelto dentro
                de una descripción, y en modo incremental un total corrido
                hace que se calcule mal el delta). Usado por la actualización
                incremental (ver leer_total_filas_confiable); el resto de los
                llamadores sigue con el fallback de siempre.

        Retorna:
            (desde, hasta, total_filas) o None si no se pudo leer.
        """
        for selector in self._SELECTORES_TOTAL_FILAS:
            try:
                elementos = driver.find_elements(By.CSS_SELECTOR, selector)
            except Exception:
                continue
            for elemento in elementos:
                if not elemento.text:
                    continue
                resultado = self._parsear_rango_total(elemento.text)
                if resultado:
                    return resultado

        if estricto:
            return None

        # Último recurso: el HTML completo. El regex exige la forma de rango
        # con guión, que es mucho más específica que un "N de M" pelado.
        try:
            return self._parsear_rango_total(driver.page_source)
        except Exception:
            return None

    def leer_total_filas_confiable(self, driver):
        """
        Lee el total de filas dos veces (con ~1s de por medio) y exige que
        ambas coincidan, antes de confiar en el resultado para calcular un
        delta de actualización incremental.

        Por qué: justo después de navegar o de reciclar el navegador, React
        puede mostrar por un instante un estado viejo o vacío ("0–0 de 0")
        antes de terminar de renderizar la tabla real. Una lectura única en
        ese momento fijaría un delta completamente errado (o negativo,
        abortando una actualización legítima). Este método es la única vía
        para obtener el total en modo incremental (usa estricto=True).

        Retorna (desde, hasta, total_filas) o None si no se pudo confirmar.
        """
        self._esperar_tabla_cargada(driver)
        primera = self._leer_rango_filas(driver, estricto=True)
        if not primera:
            return None
        time.sleep(1)
        segunda = self._leer_rango_filas(driver, estricto=True)
        if segunda == primera:
            return primera
        logger.warning(f"Lectura de total de filas inconsistente: {primera} vs {segunda}")
        return None

    def _detectar_total_movimientos(self, driver, botones_pagina, pagina_actual, ya_intentados,
                                     paginacion_cacheada=_SIN_CACHE):
        """
        Estima cuántos ARCHIVOS se van a descargar en total, para poder mostrarle
        al usuario "archivo N de TOTAL" mientras espera.

        Ojo con la diferencia: el total que publica Mesa Virtual es de FILAS, no
        de archivos — una fila sin ícono de descarga no aporta ningún archivo.
        Por eso el total de filas se corrige por la proporción de botones/filas
        realmente observada, y por eso 'exacto' es False salvo cuando el
        expediente entra en una sola página (ahí los botones SON el total).

        Se llama en cada página, no sólo en la primera: así la estimación se
        autocorrige a medida que llegan datos reales.

        Args:
            driver: Selenium WebDriver
            botones_pagina: botones de descarga contados en la página actual
            pagina_actual: número de página que se está por descargar (1-based)
            ya_intentados: archivos ya recorridos en páginas anteriores
            paginacion_cacheada: resultado ya calculado de _detectar_paginacion
                para esta misma página (evita releer driver.page_source si
                quien llama ya lo hizo). Si se omite, se calcula acá.

        Retorna:
            (total, exacto, total_paginas). total puede ser None si no se pudo estimar.
        """
        try:
            total_paginas = None
            paginacion = (
                paginacion_cacheada if paginacion_cacheada is not self._SIN_CACHE
                else self._detectar_paginacion(driver)
            )
            if paginacion:
                total_paginas = paginacion[1]

            vistos = ya_intentados + botones_pagina
            rango = self._leer_rango_filas(driver)

            # CASO A: hay etiqueta de MUI -> tenemos total de filas y tamaño real de página
            if rango:
                desde, hasta, total_filas = rango
                filas_en_pagina = max(hasta - desde + 1, 1)

                if total_filas <= filas_en_pagina:
                    # Todo el expediente entra en esta página: los botones que
                    # contamos SON todos los archivos que hay.
                    return botones_pagina, True, (total_paginas or 1)

                filas_vistas = min(hasta, total_filas)
                ratio = min(vistos / filas_vistas, 1.0) if filas_vistas else 1.0
                estimado = max(int(round(total_filas * ratio)), vistos)
                return estimado, False, total_paginas

            # CASO B: sin etiqueta, pero sí "Página X de Y"
            if total_paginas and total_paginas > 1 and botones_pagina:
                if pagina_actual <= 1:
                    estimado = botones_pagina * total_paginas
                else:
                    promedio_por_pagina = vistos / pagina_actual
                    estimado = max(int(round(promedio_por_pagina * total_paginas)), vistos)

                # El patrón genérico "N de M" que alimenta total_paginas también
                # matchea una carátula ("Expediente 21 de 2024") y devolvería un
                # total delirante. Si el número no tiene sentido, mejor no
                # mostrar denominador que mostrar uno inventado.
                if estimado <= self._MAX_FILAS_RAZONABLE:
                    return estimado, False, total_paginas

            # CASO C: ni etiqueta ni paginación -> asumir página única
            return (vistos or None), False, (total_paginas or 1)

        except Exception:
            # El total es cosmético: si no se puede estimar, el contador muestra
            # sólo el número corrido y la descarga sigue exactamente igual.
            logger.debug("No se pudo estimar el total de movimientos", exc_info=True)
            return None, False, None

    def _seleccionar_filas_por_pagina(self, driver):
        """
        Sube el tamaño de página de la tabla de movimientos al valor más
        grande que ofrezca el selector "Registros por página" (confirmado en
        vivo: opciones 10/20/50, no es el TablePagination estándar de MUI —
        es un componente propio con clases PageSizeSelector-*/Pager-*, aunque
        el popup interno de opciones sí es un <ul role="listbox"> con
        <li role="option" data-value="N"> como cualquier MUI Select).

        Por qué: menos páginas totales = menos clics de "Siguiente", tanto en
        la navegación normal como (sobre todo) en la recuperación tras
        reciclar el navegador (_reciclar_navegador_en_pagina): ese costo
        crece con el CUADRADO de la cantidad de páginas, porque cada
        reciclaje reinicia en página 1 y hay que re-clickear hasta
        pagina_objetivo. Pasar de 10 a 50 filas por página no ahorra 5x,
        ahorra ~25x en ese punto puntual.

        Se toma el valor MÁS GRANDE disponible en vez de un número fijo
        (ej. 100): así no se rompe si el máximo real cambia o difiere entre
        vistas, en vez de asumir una opción que puede no existir.

        Se llama una sola vez por sesión de navegador nueva (al arrancar y de
        nuevo después de cada reciclaje, porque fn_reconectar arranca una
        tabla nueva con el tamaño de página por defecto). Si no encuentra el
        selector o falla el click, NO aborta el job: sigue con lo que ya
        estaba, igual que el resto de las funciones de esta clase ante un
        fallo de interacción con la UI.

        Retorna:
            bool: True si logró cambiar el valor, False si no (se sigue
            paginando con el tamaño que ya estaba activo).
        """
        selectores_combo = [
            ".PageSizeSelector-inputRoot [role='combobox']",  # Confirmado en vivo
            "[class*='PageSizeSelector'] [role='combobox']",  # Por si cambia el sufijo de css-in-js
            "div[aria-haspopup='listbox']",                   # Fallback genérico MUI Select
        ]
        try:
            for selector in selectores_combo:
                try:
                    combo = WebDriverWait(driver, 3).until(
                        EC.element_to_be_clickable((By.CSS_SELECTOR, selector))
                    )
                except Exception:
                    continue
                try:
                    driver.execute_script("arguments[0].scrollIntoView(true);", combo)
                    combo.click()
                    opciones = WebDriverWait(driver, 3).until(
                        EC.presence_of_all_elements_located(
                            (By.CSS_SELECTOR, "ul[role='listbox'] li[role='option']")
                        )
                    )
                    # Elegir la opción con el valor numérico más alto, no un
                    # número fijo: el máximo real (hoy 50) puede cambiar.
                    mejor = max(
                        opciones,
                        key=lambda li: int(li.get_attribute('data-value') or li.text or 0)
                    )
                    valor_elegido = mejor.get_attribute('data-value') or mejor.text
                    mejor.click()
                    time.sleep(1.5)  # Dejar que React re-renderice la tabla completa
                    print(f"      [INFO] Filas por página: {valor_elegido}")
                    return True
                except Exception:
                    # El popup pudo haber quedado abierto sin elegir nada:
                    # cerrarlo para no dejarlo tapando la tabla.
                    try:
                        driver.execute_script("document.activeElement.blur();")
                    except Exception:
                        pass
                    continue

            print(f"      [WARN] No se encontró el selector de filas por página, sigo con el tamaño actual")
            return False
        except Exception as e:
            print(f"      [WARN] Error seleccionando filas por página: {str(e)[:80]}")
            return False

    def _navegar_siguiente_pagina(self, driver, paginacion_cacheada=_SIN_CACHE):
        """
        Intenta navegar a la siguiente página usando diferentes estrategias.

        Estrategias (en orden de preferencia):
        1. Detectar si estamos en la última página por indicador "Página X de Y"
        2. Buscar botón "Siguiente" o "Next" habilitado
        3. Buscar botón deshabilitado (indica última página)

        Args:
            driver: Instancia de Selenium WebDriver
            paginacion_cacheada: resultado ya calculado de _detectar_paginacion
                para esta misma página, para no releer driver.page_source si
                quien llama ya lo hizo (ver descargar_todo_por_paginas). Si se
                omite, se calcula acá.

        Retorna:
            bool: True si se navegó a siguiente página, False si no hay más páginas
        """
        try:
            # Esperar un poco para que se estabilice la página
            time.sleep(1)

            # ESTRATEGIA PRIMARIA: Detectar indicador de página (ej: "Página 1 de 14")
            # Esto es más confiable que buscar botones
            paginacion = (
                paginacion_cacheada if paginacion_cacheada is not self._SIN_CACHE
                else self._detectar_paginacion(driver)
            )
            if paginacion:
                pagina_actual, total_paginas = paginacion
                print(f"      [INFO]  Página {pagina_actual} de {total_paginas}")

                if pagina_actual >= total_paginas:
                    print(f"      [OK] Última página alcanzada (página {pagina_actual}/{total_paginas})")
                    return False
                # Hay más páginas: seguir con la búsqueda del botón "Siguiente"

            # ESTRATEGIA 2: Buscar botón "Siguiente" habilitado
            selectores_siguiente = [
                "//button[contains(@aria-label, 'Siguiente') and not(@disabled)]",
                "//button[contains(@aria-label, 'siguiente') and not(@disabled)]",
                "//button[contains(@aria-label, 'Next') and not(@disabled)]",
                "//button[contains(@aria-label, 'next') and not(@disabled)]",
                "//a[contains(@aria-label, 'Siguiente') and not(@aria-disabled='true')]",
                "//a[contains(@aria-label, 'siguiente') and not(@aria-disabled='true')]",
                "//button[text()[contains(., 'Siguiente')] and not(@disabled)]",
                "//button[text()[contains(., 'siguiente')] and not(@disabled)]",
                # Selectores más genéricos para Material-UI
                "//button[@aria-label='Next page']",
                "//button[@aria-label='next page']",
                "//button[@aria-label='Siguiente página']",
                # Buscar por clase o contenido
                "//button[contains(., '>')]",  # Botón con >
            ]

            for selector in selectores_siguiente:
                try:
                    elemento = WebDriverWait(driver, 2).until(
                        EC.presence_of_element_located((By.XPATH, selector))
                    )
                    # Verificar que esté visible y habilitado
                    if elemento.is_enabled() and elemento.is_displayed():
                        print(f"       Navegando a siguiente página (selector: {selector[:40]}...)")
                        # Hacer scroll hasta el botón para asegurarse de que es clickeable
                        driver.execute_script("arguments[0].scrollIntoView(true);", elemento)
                        time.sleep(0.5)
                        elemento.click()
                        time.sleep(2)  # Esperar a que cargue la nueva página
                        return True
                except Exception as e:
                    continue

            # ESTRATEGIA 3: Usar JavaScript para hacer click en botón siguiente
            # (Más robusto para interfaces React/Material-UI)
            try:
                print(f"       Intentando navegar con JavaScript...")
                resultado = driver.execute_script("""
                    // Buscar botón siguiente en varios lugares
                    let botones = document.querySelectorAll('button');
                    for (let btn of botones) {
                        let texto = btn.textContent.toLowerCase();
                        let aria = (btn.getAttribute('aria-label') || '').toLowerCase();

                        // Buscar palabras clave
                        if (texto.includes('siguiente') || aria.includes('siguiente') ||
                            texto.includes('next') || aria.includes('next') ||
                            texto.includes('>')) {

                            // Verificar que no esté deshabilitado
                            if (!btn.disabled && !btn.getAttribute('aria-disabled')) {
                                btn.click();
                                return true;
                            }
                        }
                    }
                    return false;
                """)

                if resultado:
                    print(f"       Navegado exitosamente con JavaScript")
                    time.sleep(2)
                    return True
            except Exception as e:
                print(f"       Error con JavaScript: {str(e)[:40]}")
                pass

            # ESTRATEGIA 4: Detectar si el botón "Siguiente" está deshabilitado
            selectores_siguiente_deshabilitado = [
                "//button[contains(@aria-label, 'Siguiente') and @disabled]",
                "//button[contains(@aria-label, 'siguiente') and @disabled]",
                "//button[contains(@aria-label, 'Next') and @disabled]",
                "//a[contains(@aria-label, 'Siguiente') and @aria-disabled='true']",
            ]

            for selector in selectores_siguiente_deshabilitado:
                try:
                    WebDriverWait(driver, 1).until(
                        EC.presence_of_element_located((By.XPATH, selector))
                    )
                    # Si encontramos el botón deshabilitado, estamos en la última página
                    print(f"      [OK] Botón siguiente deshabilitado, última página detectada")
                    return False
                except:
                    continue

            # Si no encontró nada, asumir que no hay más páginas
            print(f"      [OK] No se encontró botón siguiente habilitado, asumiendo última página")
            return False

        except Exception as e:
            print(f"      [WARN]  Error navegando: {str(e)[:50]}")
            return False

    def descargar_archivos(self, numero: str, movimientos: List[Movimiento]) -> List[Path]:
        """
        Descarga todos los archivos de los movimientos CON RECICLAJE DE NAVEGADOR.

        Estrategia:
        1. Preferir URLs absolutas con token JWT
        2. Fallback a URLs relativas navegando con Selenium
        3. Usar descarga directa con requests

        RECICLAJE:
        - Cada N descargas, recicla el navegador para evitar memory leaks
        - Si el driver muere, lo detecta y recrea automáticamente

        Args:
            numero: Número del expediente
            movimientos: Lista de movimientos con archivos

        Retorna:
            List[Path]: Lista de rutas de archivos descargados
        """
        if not movimientos:
            print("[WARN]  No hay archivos para descargar.")
            return []

        print(f"\n Descargando archivos de {len(movimientos)} movimiento(s)...")
        print(f"   [INFO] Reciclaje automático cada {self.tamanio_lote} descargas\n")

        archivos_descargados = []

        for mov_idx, movimiento in enumerate(movimientos, 1):
            desc = movimiento["descripcion"][:60]
            logger.debug(f"[{mov_idx}/{len(movimientos)}] {desc}...")

            for enlace_idx, enlace in enumerate(movimiento["enlaces_descarga"], 1):
                href = enlace["href"]
                texto = enlace["texto"]

                if not href:
                    continue

                # Elegir la mejor URL para descargar
                url_descarga = None

                # Si es URL absoluta con token, usarla directamente
                if href.startswith("http"):
                    url_descarga = href
                # Si es URL relativa, navegar con Selenium
                elif href.startswith("/"):
                    # Navegar a la URL relativa (Selenium mantiene sesión autenticada)
                    try:
                        url_descarga = f"https://mesavirtual.jusentrerios.gov.ar{href}"
                    except:
                        continue

                if not url_descarga:
                    continue

                try:
                    # Generar nombre de archivo (extensión .pdf provisional)
                    # Sanitizar: reemplazar caracteres inválidos en Windows
                    texto_sanitizado = texto[:30]
                    for char in '<>:"|?*\\':
                        texto_sanitizado = texto_sanitizado.replace(char, '_')
                    texto_sanitizado = texto_sanitizado.replace('/', '_')

                    nombre_archivo = f"{mov_idx:03d}_{enlace_idx:02d}_{texto_sanitizado}.pdf"
                    ruta_archivo = self.carpeta_temp / nombre_archivo

                    # RECICLAJE PREVENTIVO: Cada N descargas, reciclar navegador
                    self.contador_descargas += 1
                    if self.contador_descargas > 0 and self.contador_descargas % self.tamanio_lote == 0:
                        self._reciclar_navegador()

                    # Descargar usando Selenium (mantiene sesión)
                    if self._descargar_archivo_selenium(url_descarga, ruta_archivo):
                        # Detectar tipo real por magic bytes (no confiar en la extensión)
                        ruta_final = ruta_archivo
                        tipo_detectado = "pdf"
                        try:
                            with open(ruta_archivo, "rb") as f:
                                magic_bytes = f.read(10)
                            if magic_bytes.startswith(b"{\\rtf"):
                                # Es un RTF disfrazado de PDF: renombrar
                                ruta_rtf = ruta_archivo.with_suffix(".rtf")
                                ruta_archivo.rename(ruta_rtf)
                                ruta_final = ruta_rtf
                                tipo_detectado = 'rtf'
                                print(f"      [OK] {nombre_archivo[:40]} > .rtf (contenido RTF detectado)")
                            else:
                                print(f"      [OK] {nombre_archivo[:50]}")
                        except Exception:
                            print(f"      [OK] {nombre_archivo[:50]}")

                        archivos_descargados.append(
                            {
                                "path": ruta_final,
                                "tipo": tipo_detectado,
                                # Usar mov_idx (posición en la lista descargada) como clave de orden.
                                # mov_idx=1 es el más RECIENTE (página 1 de Mesa Virtual),
                                # mov_idx=N es el más ANTIGUO (última página).
                                # Con reverse=True en unificacion.py, se procesa de más antiguo a más reciente.
                                "movimiento": mov_idx,
                                "url": url_descarga,
                            }
                        )
                    else:
                        print(f"      [WARN]  Error descargando {nombre_archivo[:50]}")

                except Exception as e:
                    print(f"      [ERROR] {str(e)[:50]}")

        logger.info(f"Total descargados: {len(archivos_descargados)}/{len(movimientos)}")
        return archivos_descargados

    def _reciclar_navegador(self):
        """
        Recicla el navegador para evitar memory leaks.

        Estrategia:
        1. Cierra el navegador actual (libera memoria)
        2. Crea uno nuevo con la sesión guardada
        3. Actualiza self.cliente para que siguientes descargas usen el nuevo navegador

        Esta función se llama automáticamente cada N descargas.
        """
        print(f"\n      [RECYCLE] Reciclando navegador después de {self.contador_descargas} descargas...")

        try:
            # Cerrar navegador actual
            if self.cliente and self.cliente.driver:
                try:
                    self.cliente.cerrar()
                except Exception as e:
                    print(f"         [WARN] Error cerrando navegador anterior: {str(e)[:50]}")

            # Crear nuevo cliente con sesión guardada (sin necesidad de login manual)
            if self.crear_cliente_fn:
                print("      [NET] Creando nuevo navegador con sesión guardada...")
                nuevo_cliente = self.crear_cliente_fn()
                self.cliente = nuevo_cliente

                # Verificar que el nuevo cliente está funcional
                if self.cliente and self.cliente.driver:
                    print(f"      [OK] Navegador reciclado correctamente")
                else:
                    print(f"      [ERROR] Fallo creando nuevo navegador")
            else:
                print(f"      [WARN] No hay función para crear cliente, continuando sin reciclaje")

        except Exception as e:
            print(f"      [ERROR] Error reciclando navegador: {str(e)[:80]}")

    # El ícono de descarga de Material-UI (data-testid="GetAppIcon") es el
    # botón de descarga real de cada fila. Su <a href="#"> NO es una URL real:
    # la descarga la dispara el JS de la SPA al clickear (fetch + blob), así
    # que no hay ninguna URL a la que navegar o hacerle un requests.get().
    # El OTRO <a> de la fila (la celda "Descripción") sí es un link real, pero
    # lleva a la vista de detalle de la SPA, no a un archivo — de ahí que
    # extraer "el segundo <a> de la fila" por posición (estrategia vieja)
    # terminara agarrando el link equivocado.
    SELECTOR_BOTON_DESCARGA = "//table//*[@data-testid='GetAppIcon']/ancestor::a[1]"

    def _esperar_archivo_nuevo(self, carpeta, archivos_antes, timeout=60):
        """
        Espera a que aparezca un archivo NUEVO (no estaba en `archivos_antes`)
        y completo (no parcial) en `carpeta`.

        Chrome escribe descargas en curso como "*.crdownload" y las renombra
        al nombre final recién cuando terminan. Además, revisa que el tamaño
        se mantenga estable entre dos lecturas para no devolver un archivo
        que todavía se está escribiendo.

        Retorna:
            Path del archivo nuevo, o None si no llegó nada a tiempo.
        """
        limite = time.time() + timeout
        while time.time() < limite:
            try:
                candidatos = [
                    f for f in carpeta.iterdir()
                    if f.is_file()
                    and f.name not in archivos_antes
                    and not f.name.endswith((".crdownload", ".tmp"))
                ]
            except FileNotFoundError:
                candidatos = []

            if candidatos:
                archivo = candidatos[0]
                try:
                    tam1 = archivo.stat().st_size
                    time.sleep(0.5)
                    tam2 = archivo.stat().st_size
                except FileNotFoundError:
                    time.sleep(0.5)
                    continue
                if tam1 == tam2 and tam1 > 0:
                    return archivo

            time.sleep(0.5)

        return None

    def _validar_archivo_descargado(self, ruta_destino):
        """
        Valida que el archivo descargado sea un PDF/RTF utilizable.

        Retorna:
            True si es válido, False si hay que reintentar/abortar.
        """
        tamaño_descargado = ruta_destino.stat().st_size
        if tamaño_descargado < 100:
            return False

        with open(ruta_destino, "rb") as f:
            magic_bytes = f.read(10)

        # Si es RTF, no validar como PDF (la validación falla correctamente)
        if magic_bytes.startswith(b"{\\rtf"):
            return True

        # Verificar que sea un PDF válido (todo se nombra .pdf de entrada,
        # ver descargar_todo_por_paginas)
        if ruta_destino.name.endswith(".pdf"):
            try:
                from pypdf import PdfReader

                reader = PdfReader(str(ruta_destino))
                if len(reader.pages) == 0:
                    return False
            except Exception:
                # PDF con errores menores (EOF) puede ser usable
                # Solo rechazar si es realmente pequeño
                if tamaño_descargado < 200:
                    return False

        return True

    def _contar_botones_descarga(self, driver):
        """Cuenta los botones de descarga (ícono GetAppIcon) en la página actual."""
        try:
            return len(driver.find_elements(By.XPATH, self.SELECTOR_BOTON_DESCARGA))
        except Exception:
            return 0

    def _descargar_archivo_selenium(self, indice_boton, ruta_destino):
        """
        Descarga un archivo haciendo click real en su botón de descarga
        (ícono Material-UI "GetAppIcon"), en la MISMA pestaña donde está la
        tabla de movimientos — no navega a ninguna URL ni abre pestañas.

        Por qué: el botón de descarga no es un link real (ver
        SELECTOR_BOTON_DESCARGA): dispara la descarga por JavaScript. No hay
        ninguna URL que replicar con `requests` ni a la que navegar; hay que
        clickear el elemento de verdad y dejar que el JS de la página maneje
        la descarga, con Browser.setDownloadBehavior configurado de antemano
        para que Chrome la guarde a disco en vez de intentar mostrar un
        diálogo "Guardar como" (imposible en headless).

        El botón se re-localiza por índice en cada intento (no se guarda el
        WebElement de una vez): si React re-renderiza la tabla entre un
        intento y otro, una referencia vieja quedaría "stale".

        Args:
            indice_boton: posición (0-based) del botón de descarga en la página actual
            ruta_destino: Path donde guardar el archivo

        Retorna:
            bool: True si se descargó exitosamente, False si falló
        """
        try:
            # DETECCIÓN REACTIVA: Verificar que el driver está vivo
            try:
                driver = self.cliente.driver
                if not driver:
                    print(f"         [DRIVER-DEAD] Detectado driver muerto, reciclando...")
                    self._reciclar_navegador()
                    driver = self.cliente.driver

                try:
                    _ = driver.current_url
                except:
                    print(f"         [DRIVER-CRASH] Detectado driver no responde, reciclando...")
                    self._reciclar_navegador()
                    driver = self.cliente.driver

            except Exception as e:
                print(f"         [DRIVER-ERROR] Error verificando driver: {str(e)[:50]}")
                self._reciclar_navegador()
                driver = self.cliente.driver

            carpeta_descargas = ruta_destino.parent
            carpeta_descargas.mkdir(parents=True, exist_ok=True)

            try:
                driver.execute_cdp_cmd('Browser.setDownloadBehavior', {
                    'behavior': 'allow',
                    'downloadPath': str(carpeta_descargas),
                })
            except Exception:
                # Fallback para versiones viejas de Chrome sin Browser.*
                driver.execute_cdp_cmd('Page.setDownloadBehavior', {
                    'behavior': 'allow',
                    'downloadPath': str(carpeta_descargas),
                })

            max_intentos = 3
            for intento in range(max_intentos):
                try:
                    archivos_antes = {
                        f.name for f in carpeta_descargas.iterdir() if f.is_file()
                    }

                    botones = driver.find_elements(By.XPATH, self.SELECTOR_BOTON_DESCARGA)
                    if indice_boton >= len(botones):
                        print(f"         [ERROR] Botón #{indice_boton} ya no está en la página (hay {len(botones)})")
                        if intento < max_intentos - 1:
                            time.sleep(2)
                            continue
                        return False

                    boton = botones[indice_boton]
                    driver.execute_script("arguments[0].scrollIntoView({block: 'center'});", boton)
                    driver.execute_script("arguments[0].click();", boton)

                    archivo = self._esperar_archivo_nuevo(carpeta_descargas, archivos_antes, timeout=self.timeout)

                    if not archivo:
                        # No llegó ningún archivo nuevo: puede ser que la sesión
                        # expiró y el click disparó una redirección a login.
                        url_actual = ""
                        try:
                            url_actual = driver.current_url
                        except Exception:
                            pass
                        if url_es_login(url_actual):
                            print(f"         [AUTH] Redirigido a login tras el click (sesión expirada), abortando")
                            self._ultimo_fallo_fue_auth = True
                            return False

                        print(f"         [TIMEOUT] Sin archivo nuevo tras {self.timeout}s (intento {intento + 1}/{max_intentos})")
                        if intento < max_intentos - 1:
                            time.sleep(2)
                            continue
                        return False

                    archivo.replace(ruta_destino)

                    if self._validar_archivo_descargado(ruta_destino):
                        return True

                    if intento < max_intentos - 1:
                        time.sleep(1)
                        continue
                    return False

                except Exception as e:
                    print(f"         [DOWNLOAD-ERROR] Intento {intento + 1}/{max_intentos}: {str(e)[:80]}")
                    if intento < max_intentos - 1:
                        time.sleep(2)
                        continue
                    return False

            return False

        except Exception as e:
            print(f"         [DOWNLOAD-FATAL] Error fatal descargando: {str(e)[:80]}")
            return False

    def _purgar_memoria_chrome(self, driver):
        """
        Le pide a Chrome que libere memoria acumulada, sin cerrar la pestaña
        ni perder sesión/posición en la tabla de movimientos.

        Por qué: en expedientes muy largos (200+ páginas), Chrome va
        acumulando memoria a lo largo de la sesión (cachés, estado de cada
        página de la tabla ya visitada) hasta agotar los 512 MB del servidor
        cerca del final, aun con la sesión y la descarga funcionando bien.
        Esto es más simple y de menor riesgo que reciclar el navegador
        completo (que obligaría a recordar la página exacta donde se estaba
        y volver a navegar hasta ahí): no toca el flujo de navegación en
        absoluto, sólo le pide a Chrome que limpie lo que ya no usa.

        Sólo llama a HeapProfiler.collectGarbage (GC estándar, equivalente a
        lo que hace el botón "Collect garbage" de Chrome DevTools). Se
        probó también Memory.forciblyPurgeJavaScriptMemory, pero esa llamada
        simula una intervención de OOM y en la práctica tiró abajo el
        execution context del frame activo (la SPA quedó rota, con
        "no such execution context" en el siguiente comando de Selenium) —
        demasiado agresiva para una página React en uso.
        """
        antes = memoria_disponible_mb()

        try:
            driver.execute_cdp_cmd('HeapProfiler.enable', {})
            driver.execute_cdp_cmd('HeapProfiler.collectGarbage', {})
        except Exception as e:
            print(f"      [MEMORIA] HeapProfiler.collectGarbage falló: {str(e)[:60]}")

        despues = memoria_disponible_mb()
        if antes is not None and despues is not None:
            print(f"      [MEMORIA] Purgado Chrome: {antes} MB -> {despues} MB disponibles")

    def _reciclar_navegador_en_pagina(self, driver_actual, pagina_objetivo):
        """
        Cierra Chrome y lo abre de nuevo para liberar memoria NATIVA (procesos,
        cachés de imágenes, etc.) que _purgar_memoria_chrome no puede tocar
        porque HeapProfiler.collectGarbage sólo limpia basura del heap de
        JavaScript. En producción esa purga liviana liberaba 0-16 MB con el
        servidor ya en el límite de los 512 MB — no alcanza.

        A diferencia de _reciclar_navegador() (pensado para descargar_archivos(),
        que no tiene noción de "página"), acá hay que reponer también la
        posición en la tabla paginada: fn_reconectar deja la búsqueda en
        página 1, así que se clickea "Siguiente" hasta volver a pagina_objetivo.

        Si algo falla (fn_reconectar no configurado, login caído, no se pudo
        re-navegar), se sigue con el driver anterior: peor con memoria
        ajustada que perder la descarga entera a mitad de camino. En ese caso
        se hace al menos el purgado liviano (_purgar_memoria_chrome) como
        paliativo, para no dejar el checkpoint de memoria sin hacer nada.

        Retorna (driver, pagina_real): el driver a usar de acá en más (el
        nuevo si se pudo reciclar, el mismo de antes si no) y la página en la
        que realmente quedó posicionado — que el caller DEBE usar para
        actualizar su pagina_actual, porque si el reciclaje se recuperó pero
        la re-navegación quedó corta, pagina_real puede ser menor a
        pagina_objetivo.
        """
        if not self.fn_reconectar:
            return driver_actual, pagina_objetivo

        antes = memoria_disponible_mb()
        print(f"\n      [RECYCLE] Reciclando navegador en pagina {pagina_objetivo} (RAM libre: {antes} MB)...")

        # Con margen de sobra, conviene cerrar el viejo recién DESPUÉS de
        # confirmar que el nuevo levantó: si fn_reconectar fallara, seguimos
        # con el viejo en vez de quedarnos sin ninguno. Pero con RAM ya
        # crítica (mismo umbral que gatea un Chrome nuevo al inicio del job,
        # ver UMBRAL_RAM_NAVEGADOR_MB en concurrencia.py) NO HAY margen para
        # tener el viejo Y el nuevo vivos a la vez — un Chrome nuevo solo para
        # arrancar ya pide ~350-400 MB (ver _crear_driver_headless). En
        # producción, el 21/08, esto tiró abajo TODA la instancia de Render
        # con 2 MB libres en este mismo punto. Con RAM crítica cerramos el
        # viejo PRIMERO: más arriesgado si fn_reconectar falla (nos quedamos
        # sin driver y hay que abortar el job), pero un job abortado es
        # infinitamente mejor que un OOM que se lleva puesto el contenedor
        # entero con todos los demás jobs en curso.
        critico = antes is not None and antes < UMBRAL_RAM_NAVEGADOR_MB
        if critico and self.cliente:
            print(f"      [RECYCLE] RAM crítica (<{UMBRAL_RAM_NAVEGADOR_MB} MB): cierro el navegador viejo antes de crear el nuevo")
            try:
                self.cliente.cerrar()
            except Exception as e:
                print(f"      [WARN] Error cerrando navegador anterior: {str(e)[:60]}")
            self.cliente = None

        try:
            nuevo_cliente = self.fn_reconectar()
        except Exception as e:
            if critico:
                raise ErrorDescarga(f"RAM crítica ({antes} MB) y no se pudo reciclar el navegador: {e}") from e
            print(f"      [ERROR] fn_reconectar falló: {str(e)[:80]}")
            self._purgar_memoria_chrome(driver_actual)
            return driver_actual, pagina_objetivo

        if not nuevo_cliente or not getattr(nuevo_cliente, 'driver', None):
            if critico:
                raise ErrorDescarga(f"RAM crítica ({antes} MB) y no se pudo recrear el navegador")
            print(f"      [ERROR] No se pudo recrear el navegador, sigo con el anterior")
            self._purgar_memoria_chrome(driver_actual)
            return driver_actual, pagina_objetivo

        # Si todavía queda el viejo vivo (no era caso crítico), cerrarlo
        # ahora que ya confirmamos que el nuevo funciona.
        if self.cliente:
            try:
                self.cliente.cerrar()
            except Exception as e:
                print(f"      [WARN] Error cerrando navegador anterior: {str(e)[:60]}")

        self.cliente = nuevo_cliente
        nuevo_driver = nuevo_cliente.driver

        # fn_reconectar arranca una tabla nueva con el tamaño de página por
        # defecto: hay que volver a subirlo al máximo ANTES de re-navegar, o
        # pagina_objetivo (contado en páginas del tamaño grande) quedaría
        # desalineado con esta tabla nueva (que volvería a paginar de a poco).
        self._esperar_tabla_cargada(nuevo_driver)
        self._seleccionar_filas_por_pagina(nuevo_driver)

        # fn_reconectar deja la búsqueda en página 1: volver a pagina_objetivo
        pagina_lograda = 1
        for _ in range(pagina_objetivo - 1):
            if not self._navegar_siguiente_pagina(nuevo_driver):
                print(f"      [WARN] No se pudo re-navegar hasta pagina {pagina_objetivo} "
                      f"tras reciclar (quedó en pagina {pagina_lograda})")
                break
            pagina_lograda += 1

        self._esperar_tabla_cargada(nuevo_driver)

        despues = memoria_disponible_mb()
        print(f"      [RECYCLE] OK, en pagina {pagina_lograda}: {antes} MB -> {despues} MB disponibles")
        return nuevo_driver, pagina_lograda

    def descargar_todo_por_paginas(self, numero: str, on_progreso=None, estrategia=None, debe_cancelar=None) -> List[dict]:
        """
        Descarga archivos de TODAS las páginas, procesando cada página antes de navegar.

        CRITICO: los botones de descarga se ubican por índice dentro de la
        tabla React actual (ver SELECTOR_BOTON_DESCARGA). Si primero se
        recolectaran los de TODAS las páginas y se descargara después, los
        WebElements de páginas ya abandonadas quedarían "stale" en cuanto
        React re-renderice la tabla al paginar. Solución: descargar TODOS
        los archivos de la página actual ANTES de navegar a la siguiente.

        Orden cronologico:
        Mesa Virtual muestra mas nuevo primero (pagina 1 = mas reciente).
        Asignamos mov_idx secuencial: 1, 2, 3... donde 1 = mas reciente.
        El unificador usa reverse=True, poniendo el mas antiguo primero en el PDF.

        Sin límite de movimientos: recorre páginas hasta que Mesa Virtual
        no tenga más (o una página no traiga botones), pase lo que pase con
        el tamaño del expediente. El límite de 200 que existía antes cortaba
        expedientes reales a mitad de camino (213 movimientos, sólo bajaba
        200) — la protección contra quedarse sin memoria en expedientes
        gigantes ahora pasa por el purgado periódico y los flags de Chrome,
        no por truncar la descarga.

        Args:
            numero: Numero del expediente (solo para logs)
            on_progreso: callable opcional que recibe un dict con el avance
                (fase, actual, total, ...) para mostrarlo en el frontend.
                Ver el emisor local `emitir()` más abajo.
            estrategia: qué botones descargar de cada página. Por defecto
                EstrategiaCompleta (todos, sin cortar) — pasar una
                EstrategiaIncremental para bajar solo los movimientos
                nuevos desde una descarga anterior (ver ese módulo).
            debe_cancelar: callable opcional, sin argumentos, que devuelve
                True si el usuario pidió cancelar el job (ver
                rutas/descargas.py). Se chequea en los mismos dos puntos
                donde ya se detecta sesión expirada: al tope de cada
                página y antes de cada archivo individual.

        Retorna:
            List[dict]: Lista de {path, tipo, movimiento} de archivos descargados
        """
        print(f"\n[DESCARGA POR PAGINAS] Expediente: {numero}")
        print(f"  [INFO] Estrategia: descargar cada pagina antes de navegar (evita WebElements obsoletos)")

        estrategia = estrategia or EstrategiaCompleta()
        archivos_descargados = []
        pagina_actual = 1
        mov_idx_global = 0
        fallos_auth_consecutivos = 0
        # Si la sesión ya expiró, cada descarga falla con el mismo error de auth.
        # Sin este freno, el pipeline seguiría navegando/intentando cientos de
        # páginas inútilmente (agotando el timeout del worker y la RAM) en vez
        # de abortar apenas detecta que la sesión no sirve.
        MAX_FALLOS_AUTH_CONSECUTIVOS = 3
        fallos_consecutivos_totales = 0
        # Freno adicional para fallos que NO son de sesión expirada (ej: la URL
        # extraída no dispara ninguna descarga real). Sin esto, un expediente de
        # cientos de páginas recorrería TODAS agotando 3 reintentos x 60s en cada
        # una (horas), bloqueando el único slot de descarga del servidor para
        # todos los usuarios, en vez de abortar apenas queda claro que nada baja.
        MAX_FALLOS_CONSECUTIVOS_TOTALES = 5
        # Cada cuántas páginas pedirle a Chrome que libere memoria acumulada
        # (ver _purgar_memoria_chrome). En expedientes de 200+ páginas, Chrome
        # va acumulando memoria a lo largo de la sesión hasta agotar los 512 MB
        # cerca del final, aun con todo funcionando bien.
        PURGAR_MEMORIA_CADA_N_PAGINAS = 5

        # ── Progreso hacia el frontend ────────────────────────────────────
        # Todos los valores son primitivos JSON: este dict termina serializado
        # tal cual por /descargas/progreso (nada de Path ni datetime acá).
        estado_prog = {
            'fase': 'descarga',
            'actual': 0,            # archivo en curso (1-based)
            'total': None,          # None = todavía no se sabe
            'total_exacto': False,  # False = estimación, puede corregirse
            'descargados': 0,
            'fallidos': 0,
            'pagina': 1,
            'total_paginas': None,
        }

        def emitir(**cambios):
            """
            Publica el avance. Se pasa una COPIA: quien lee del otro thread
            nunca ve un dict a medio escribir. Y traga cualquier excepción del
            callback — el progreso es cosmético y jamás debe tumbar una
            descarga que el usuario ya pagó con un crédito.

            El estado se actualiza SIEMPRE, aunque no haya callback: hay
            emisiones que se calculan a partir del valor anterior (fallidos,
            total), y si el dict quedara sin actualizar en el modo sin callback
            esos acumuladores se irían desincronizando.
            """
            estado_prog.update(cambios)
            if on_progreso is None:
                return
            try:
                on_progreso(dict(estado_prog))
            except Exception:
                logger.debug("Callback de progreso falló (ignorado)", exc_info=True)

        try:
            driver = self.cliente.driver

            # Subir a la mayor cantidad de filas por página disponible ANTES
            # de arrancar a paginar: menos páginas totales de entrada, y sobre
            # todo mucho menos costo de recuperación cada vez que se recicle
            # el navegador más abajo (ver _seleccionar_filas_por_pagina).
            self._esperar_tabla_cargada(driver)
            self._seleccionar_filas_por_pagina(driver)

            while True:
                print(f"\n  [PAG {pagina_actual}] Esperando a que cargue la tabla...")

                if debe_cancelar and debe_cancelar():
                    raise ErrorDescarga("CANCELADO_POR_USUARIO")

                # Detectar si la sesión de Keycloak expiró (driver redirigido a
                # login). Igual que en navegacion.py: un segundo vistazo antes
                # de abortar, para no confundir un rebote transitorio del SSO
                # con una sesión realmente vencida.
                url_actual = driver.current_url
                if url_es_login(url_actual):
                    time.sleep(2)
                    url_actual = driver.current_url
                    if url_es_login(url_actual):
                        raise Exception(f"SESION_MV_EXPIRADA: sesión expirada durante descarga (pág {pagina_actual}, URL: {url_actual[:80]})")

                # IMPORTANTE: Esperar a que cargue la tabla completamente
                # Puede haber diferentes estructuras según Material-UI/React rendering
                self._esperar_tabla_cargada(driver)

                # Purgar memoria ACA (tabla ya confirmada, contexto JS estable),
                # no apenas se navega: hacerlo a mitad de la transición de página
                # (React todavía re-renderizando/haciendo fetch de la tabla nueva)
                # rompió el execution context del frame en producción (ver
                # _purgar_memoria_chrome).
                if pagina_actual % PURGAR_MEMORIA_CADA_N_PAGINAS == 0:
                    if self.fn_reconectar:
                        # pagina_actual se actualiza a la página REAL en la que
                        # quedó el driver: si la re-navegación post-reciclaje
                        # quedó corta, hay que seguir desde ahí, no desde donde
                        # creíamos estar (sino se duplican/mal-etiquetan movimientos).
                        driver, pagina_actual = self._reciclar_navegador_en_pagina(driver, pagina_actual)
                    else:
                        self._purgar_memoria_chrome(driver)

                print(f"  [PAG {pagina_actual}] Buscando botones de descarga...")
                time.sleep(1)

                # 1. Contar botones de descarga de la pagina ACTUAL. No se
                # guardan los WebElements: se re-localizan por índice al
                # momento de cada click (ver _descargar_archivo_selenium),
                # porque React puede re-renderizar la tabla entre descargas
                # y una referencia vieja quedaría "stale".
                cantidad_botones = self._contar_botones_descarga(driver)
                print(f"  [PAG {pagina_actual}] {cantidad_botones} boton(es) de descarga encontrado(s)")

                # La estrategia decide CUÁLES de esos botones bajar en esta
                # página (todos, en la estrategia por defecto; solo los
                # anteriores al delta, en una actualización incremental) y si
                # hay que seguir paginando después.
                indices_a_descargar, seguir_paginando = estrategia.botones_para_pagina(
                    self, driver, pagina_actual, cantidad_botones
                )

                if not indices_a_descargar and not seguir_paginando:
                    print(f"  [PAG {pagina_actual}] Nada para descargar en esta estrategia, terminando")
                    break

                # Se lee la paginación UNA sola vez por página (no cambia por
                # descargar archivos, sólo al navegar) y se comparte con
                # _navegar_siguiente_pagina más abajo: cada lectura es un
                # viaje de ida y vuelta a Chrome, y hacerla dos veces por
                # página en expedientes de muchas páginas se nota.
                paginacion_pagina = self._detectar_paginacion(driver)

                # Estimar el total ahora que ya sabemos cuántos botones trae esta
                # página. Se recalcula en cada página para que la estimación se
                # corrija sola a medida que llegan datos reales. Si la estrategia
                # ya conoce el total exacto (actualización incremental que ya
                # cubrió todo el delta), se usa ese en vez de la estimación.
                total_est, exacto, total_pag = self._detectar_total_movimientos(
                    driver, cantidad_botones, pagina_actual, mov_idx_global,
                    paginacion_cacheada=paginacion_pagina,
                )
                if estrategia.total_esperado is not None:
                    total_est, exacto = estrategia.total_esperado, True
                elif getattr(estrategia, 'total_estimado', None) is not None:
                    # Descarga parcial: el total del expediente completo no
                    # aplica; se informa lo seleccionado hasta ahora.
                    total_est, exacto = estrategia.total_estimado, False
                emitir(
                    pagina=pagina_actual,
                    total_paginas=total_pag,
                    total=max(total_est or 0, mov_idx_global) or None,
                    total_exacto=exacto,
                )

                # 2. Descargar los archivos que indique la estrategia, ANTES de navegar
                for indice_boton in indices_a_descargar:
                    if debe_cancelar and debe_cancelar():
                        raise ErrorDescarga("CANCELADO_POR_USUARIO")

                    mov_idx_global += 1

                    nombre_archivo = f"{mov_idx_global:04d}_pag{pagina_actual:02d}.pdf"
                    ruta_archivo = self.carpeta_temp / nombre_archivo

                    print(f"    > [{mov_idx_global}] boton de descarga #{indice_boton}")

                    # Se publica ANTES del intento, no después: un archivo puede
                    # tardar hasta 180s (3 reintentos x 60s de timeout), y así el
                    # usuario ve avanzar el número en vez de quedarse mirando el
                    # anterior congelado justo cuando más lento va todo.
                    if mov_idx_global % PROGRESO_CADA_N_ARCHIVOS == 0:
                        emitir(
                            actual=mov_idx_global,
                            total=max(estado_prog['total'] or 0, mov_idx_global) or None,
                        )

                    self._ultimo_fallo_fue_auth = False
                    if self._descargar_archivo_selenium(indice_boton, ruta_archivo):
                        fallos_auth_consecutivos = 0
                        fallos_consecutivos_totales = 0
                        # Detectar tipo real por magic bytes
                        tipo = "pdf"
                        try:
                            with open(ruta_archivo, "rb") as f:
                                magic = f.read(10)
                            if magic.startswith(b"{\\rtf"):
                                ruta_rtf = ruta_archivo.with_suffix(".rtf")
                                ruta_archivo.rename(ruta_rtf)
                                ruta_archivo = ruta_rtf
                                tipo = "rtf"
                                print(f"      [OK] mov {mov_idx_global} (.rtf detectado)")
                            else:
                                print(f"      [OK] mov {mov_idx_global} (.pdf)")
                        except Exception:
                            print(f"      [OK] mov {mov_idx_global}")

                        archivos_descargados.append({
                            "path": ruta_archivo,
                            "tipo": tipo,
                            "movimiento": mov_idx_global,
                        })
                        if len(archivos_descargados) % PROGRESO_CADA_N_ARCHIVOS == 0:
                            emitir(descargados=len(archivos_descargados))
                    else:
                        print(f"      [WARN] No se pudo descargar mov {mov_idx_global}")
                        fallos_consecutivos_totales += 1
                        emitir(fallidos=estado_prog['fallidos'] + 1)

                        if self._ultimo_fallo_fue_auth:
                            fallos_auth_consecutivos += 1
                            if fallos_auth_consecutivos >= MAX_FALLOS_AUTH_CONSECUTIVOS:
                                raise Exception(
                                    f"SESION_MV_EXPIRADA: {fallos_auth_consecutivos} descargas consecutivas "
                                    f"rechazadas por sesión expirada (mov {mov_idx_global}), abortando"
                                )
                        else:
                            fallos_auth_consecutivos = 0

                        if fallos_consecutivos_totales >= MAX_FALLOS_CONSECUTIVOS_TOTALES:
                            raise Exception(
                                f"DESCARGA_FALLIDA_CONSECUTIVA: {fallos_consecutivos_totales} descargas "
                                f"consecutivas fallidas sin ser por sesión expirada (mov {mov_idx_global}), "
                                f"abortando en vez de recorrer el resto del expediente en vano"
                            )

                # Fin de página: publicar siempre, aunque no se hayan completado
                # los N archivos de la cadencia, para que el contador no quede
                # quieto más de una página entera.
                emitir(
                    actual=mov_idx_global,
                    descargados=len(archivos_descargados),
                    total=max(estado_prog['total'] or 0, mov_idx_global) or None,
                )

                if not seguir_paginando:
                    print(f"\n  [PAG {pagina_actual}] Estrategia indica frenar, terminando")
                    break

                # 3. RECIEN AHORA navegar a la siguiente pagina (tokens ya usados)
                hay_siguiente = self._navegar_siguiente_pagina(
                    driver, paginacion_cacheada=paginacion_pagina
                )
                if not hay_siguiente:
                    print(f"\n  [PAG {pagina_actual}] Ultima pagina, terminando")
                    break
                pagina_actual += 1

        except Exception as e:
            print(f"[ERROR] descargar_todo_por_paginas: {str(e)[:100]}")
            logger.error(f"Error en descargar_todo_por_paginas: {e}", exc_info=True)
            if "CANCELADO_POR_USUARIO" in str(e):
                # Ídem: pipeline.py lo detecta explícitamente para devolver
                # tipo_error='cancelado' en vez de un error genérico.
                raise
            if "SESION_MV_EXPIRADA" in str(e):
                # No tragar este error: pipeline.py lo detecta explícitamente para
                # devolver tipo_error='auth_failed' ("Reconectá tu cuenta") en vez
                # de un genérico "no se pudieron descargar archivos".
                raise
            if "NO_SE_PUDO_ALINEAR" in str(e) or "NO_SE_PUDO_LEER_FILAS" in str(e):
                # Ídem: PipelineDescargador.ejecutar necesita distinguir esto
                # (expediente cambió de forma no incremental) de un fallo de
                # descarga genérico, para no reportarlo como "descarga
                # parcial exitosa" ni cobrar un crédito por ella.
                raise

        # Reconciliación final: ya no hay estimación que valga, sabemos el número
        # exacto. Sin esto el contador podría cerrar en "208 de 213" si la
        # estimación estaba corrida. Corre también cuando el except de arriba
        # tragó el error (descarga parcial), pero no cuando relanza.
        emitir(
            actual=len(archivos_descargados),
            descargados=len(archivos_descargados),
            total=len(archivos_descargados) or None,
            total_exacto=True,
        )

        print(f"\n[OK] Total archivos descargados: {len(archivos_descargados)} ({pagina_actual} pagina(s))")
        return archivos_descargados

    def _esperar_tabla_cargada(self, driver, timeout=15):
        """
        Espera a que la tabla de movimientos esté completamente cargada.

        Estrategias (en orden):
        1. Esperar a que exista <table> tag
        2. Esperar a que exista div[role="table"]
        3. Esperar a que exista algún <a> en la tabla
        4. Esperar a que React termine de renderizar

        Args:
            driver: Selenium driver
            timeout: Máximo tiempo a esperar (segundos)
        """
        estrategias = [
            # Estrategia 1: HTML table
            (By.XPATH, "//table", "tabla HTML"),
            # Estrategia 2: Material-UI table
            (By.XPATH, "//div[contains(@class, 'MuiTableContainer')]", "MuiTableContainer"),
            # Estrategia 3: React div con role
            (By.XPATH, "//div[@role='table']", "div[role=table]"),
            # Estrategia 4: Cualquier tabla
            (By.XPATH, "//table | //div[@role='table']", "tabla genérica"),
            # Estrategia 5: Algún enlace en la página
            (By.XPATH, "//table//a[@href] | //div[@role='table']//a[@href]", "enlaces en tabla"),
        ]

        for by_method, selector, descripcion in estrategias:
            try:
                print(f"    > Esperando {descripcion}...")
                WebDriverWait(driver, 3).until(
                    EC.presence_of_element_located((by_method, selector))
                )
                print(f"    [OK] {descripcion} detectado")
                time.sleep(1)  # Pequeño delay adicional para que termine renderizado
                return True
            except:
                continue

        # Si ninguna estrategia funcionó, esperar a que React cargue
        try:
            print(f"    > Esperando renderizado React...")
            WebDriverWait(driver, 5).until(
                lambda d: d.execute_script("return document.readyState") == "complete"
            )
            time.sleep(2)
            print(f"    [OK] React renderizado")
            return True
        except:
            pass

        print(f"    [WARN] No se detectó tabla, continuando de todas formas...")
        return False

def crear_descargador(
    cliente_selenium, api_graphql_url=None, api_archivos_url=None, carpeta_temp=None
):
    """
    Función auxiliar para crear un descargador preconfigurado.

    Args:
        cliente_selenium: Cliente Selenium autenticado
        api_graphql_url: (no se usa con web scraping)
        api_archivos_url: (no se usa con web scraping)
        carpeta_temp: Ruta de la carpeta temporal

    Retorna:
        DescargadorArchivos: Descargador listo para usar
    """
    if carpeta_temp is None:
        from pathlib import Path

        carpeta_temp = Path.cwd() / "temp"

    return DescargadorArchivos(cliente_selenium, carpeta_temp)
