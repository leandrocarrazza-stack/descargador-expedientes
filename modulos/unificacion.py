"""
MÓDULO 4: Unificación de archivos PDF
======================================

Combina múltiples PDFs descargados en un único archivo ordenado.
Convierte RTF a PDF antes de unificar.

OPTIMIZACIÓN DE MEMORIA:
  Para evitar errores Out-Of-Memory en servidores con RAM limitada,
  los PDFs se unen en lotes (LOTE_UNIFICACION). Ejemplo: si hay 50 PDFs
  y el lote es 10, primero se crean 5 PDFs intermedios (10 c/u)
  y después se unen esos 5 en el PDF final.
"""

from pathlib import Path
from pypdf import PdfWriter, PdfReader
from typing import List, Optional
import os
import shutil
import subprocess
import gc  # Garbage collector para liberar memoria entre lotes
from .conversion import crear_conversor
from .logger import crear_logger
from .excepciones import ErrorUnificacion
from .progreso import PROGRESO_CADA_N_ARCHIVOS

logger = crear_logger(__name__)

# Umbral de tamaño (bytes) para el fallback de anexar_con_qpdf() cuando qpdf
# no está instalado: por encima de esto, PyPDF2 en memoria arriesga demasiada
# RAM en un servidor de ~512 MB (ver anexar_con_qpdf).
_LIMITE_FALLBACK_SIN_QPDF_BYTES = 15 * 1024 * 1024


def anexar_con_qpdf(pdf_base: Path, pdf_delta: Path, salida: Path, timeout: int = 300) -> Path:
    """
    Concatena pdf_base + pdf_delta en `salida`, usando el binario `qpdf` en
    vez de PyPDF2.PdfMerger.

    Por qué no PyPDF2 acá: en la actualización incremental, pdf_base es el
    PDF completo de una descarga anterior (puede pesar 50+ MB) y hay que
    unirlo al delta recién descargado. PdfMerger.append() carga el PDF
    entero en memoria — un solo append de 50 MB puede empujar el proceso a
    150-250 MB en un servidor con ~208 MB libres en reposo (ver
    modulos/concurrencia.py). qpdf trabaja por streaming en un subproceso
    aparte y no tiene ese problema.

    Si `qpdf` no está instalado (típicamente sólo en desarrollo local; el
    Dockerfile de producción lo instala), cae a PyPDF2 SOLO si pdf_base pesa
    menos que _LIMITE_FALLBACK_SIN_QPDF_BYTES; si no, levanta ErrorUnificacion
    con un mensaje claro en vez de arriesgar un OOM silencioso.

    Retorna la ruta de `salida`. Levanta ErrorUnificacion si falla.
    """
    if shutil.which('qpdf'):
        try:
            resultado = subprocess.run(
                ['qpdf', '--empty', '--pages', str(pdf_base), str(pdf_delta), '--', str(salida)],
                capture_output=True, text=True, timeout=timeout,
            )
        except subprocess.TimeoutExpired as e:
            raise ErrorUnificacion(f"qpdf superó el timeout de {timeout}s uniendo {pdf_base.name} + {pdf_delta.name}") from e

        # Código 3 = "terminó con advertencias": qpdf reparó algo del PDF de
        # entrada (típico: un objeto dañado en el PDF previo) y SÍ generó la
        # salida ("output may still be valid"). Sólo 2 es error real.
        if resultado.returncode == 3 and salida.exists():
            logger.warning(f"qpdf terminó con advertencias uniendo {pdf_base.name} + {pdf_delta.name}: {resultado.stderr[:300]}")
        elif resultado.returncode != 0:
            raise ErrorUnificacion(
                f"qpdf falló (código {resultado.returncode}) uniendo {pdf_base.name} + {pdf_delta.name}: "
                f"{resultado.stderr[:300]}"
            )
        if not salida.exists():
            raise ErrorUnificacion(f"qpdf no generó el archivo de salida esperado: {salida}")
        return salida

    tamaño_base = pdf_base.stat().st_size if pdf_base.exists() else 0
    if tamaño_base >= _LIMITE_FALLBACK_SIN_QPDF_BYTES:
        raise ErrorUnificacion(
            f"qpdf no está instalado y el PDF base pesa {tamaño_base / (1024*1024):.1f} MB "
            f"(> {_LIMITE_FALLBACK_SIN_QPDF_BYTES / (1024*1024):.0f} MB): unirlo con PyPDF2 en memoria "
            "arriesga quedarse sin RAM. Instalá qpdf (ver Dockerfile) para actualizar este expediente."
        )

    logger.warning(
        f"qpdf no está instalado; usando PyPDF2 en memoria como fallback "
        f"(PDF base de sólo {tamaño_base / (1024*1024):.1f} MB, dentro del límite seguro)"
    )
    merger = PdfWriter()  # pypdf >= 5 eliminó PdfMerger; PdfWriter.append() lo reemplaza
    try:
        merger.append(str(pdf_base))
        merger.append(str(pdf_delta))
        with open(salida, 'wb') as f:
            merger.write(f)
    except Exception as e:
        raise ErrorUnificacion(f"Fallback sin qpdf falló uniendo {pdf_base.name} + {pdf_delta.name}: {e}") from e
    finally:
        merger.close()

    if not salida.exists():
        raise ErrorUnificacion(f"El fallback sin qpdf no generó el archivo de salida esperado: {salida}")
    return salida

# Cantidad de PDFs a unir por lote. Más bajo = menos memoria, más lento.
# 10 es un buen balance para servidores con 512 MB de RAM.
LOTE_UNIFICACION = int(os.environ.get('LOTE_UNIFICACION', '10'))


class UnificadorPDF:
    """Cliente para unificar múltiples PDFs en uno solo."""

    def __init__(self, carpeta_temp, carpeta_salida=None):
        """
        Inicializa el unificador de PDFs.

        Args:
            carpeta_temp: Path de la carpeta con los archivos descargados
            carpeta_salida: Path de la carpeta donde guardar el PDF unificado
        """
        self.carpeta_temp = Path(carpeta_temp)
        self.carpeta_salida = Path(carpeta_salida) if carpeta_salida else self.carpeta_temp
        self.carpeta_salida.mkdir(parents=True, exist_ok=True)

    def unificar(self, numero_expediente: str, archivos_descargados: List[dict], on_progreso=None,
                 sufijo_salida: str = '') -> Optional[Path]:
        """
        Unifica múltiples PDFs en un solo archivo.

        Args:
            numero_expediente: Número del expediente (para el nombre del archivo)
            archivos_descargados: Lista de dicts con {path, tipo, movimiento}
            on_progreso: callable opcional que recibe dicts con el avance, para
                que el usuario vea "Unificando N de TOTAL" en vez de una barra
                quieta durante la etapa más lenta después de la descarga.
            sufijo_salida: token opcional para que el nombre del PDF final sea
                único por job. Sin esto, dos usuarios descargando el MISMO
                expediente al mismo tiempo generarían el mismo nombre de
                archivo y se pisarían entre sí (incluido el borrado diferido
                del primero que termina).

        Retorna:
            Path: Ruta del archivo PDF unificado, o None si falla

        Raises:
            ErrorUnificacion: Si ocurre un error durante la unificación
        """
        if not archivos_descargados:
            print("[WARN]  No hay archivos para unificar")
            return None

        print(f"\n Unificando {len(archivos_descargados)} archivo(s) en PDF único...\n")

        total_archivos = len(archivos_descargados)

        def emitir(actual):
            """Publica el avance; nunca puede hacer fallar la unificación."""
            if on_progreso is None:
                return
            try:
                on_progreso({
                    'fase': 'unificacion',
                    'actual': min(actual, total_archivos),
                    'total': total_archivos,
                    'total_exacto': True,
                })
            except Exception:
                logger.debug("Callback de progreso falló (ignorado)", exc_info=True)

        try:
            # Ordenar archivos por movimiento (índice) en orden NORMAL (ascendente)
            # Mesa Virtual muestra los movimientos de más reciente a más antiguo (1, 2, 3...)
            # donde 1 es el más reciente y el último es el más antiguo
            # Queremos invertir para mostrar de más antiguo a más reciente
            # Por eso ordenamos en REVERSO (de mayor a menor índice)
            archivos_ordenados = sorted(
                archivos_descargados,
                key=lambda x: x.get("movimiento", 0),
                reverse=True,  # Invertir: último movimiento primero (más antiguo)
            )

            print(f"    Orden de procesamiento (de más antiguo a más reciente):")
            for archivo in archivos_ordenados:
                logger.debug(f"Movimiento {archivo.get('movimiento')}: {archivo['path'].name}")

            # Crear conversor para RTF
            conversor = crear_conversor()

            # Convertir archivos RTF a PDF si es necesario
            print(f"\n    Convirtiendo archivos RTF a PDF...")
            for archivo_info in archivos_ordenados:
                ruta_archivo = archivo_info["path"]

                # Si es RTF, convertir a PDF
                if ruta_archivo.suffix.lower() == ".rtf" or "RTF" in ruta_archivo.name:
                    logger.debug(f"Convirtiendo {ruta_archivo.name}...")
                    ruta_pdf = conversor.convertir_rtf_a_pdf(ruta_archivo)
                    if ruta_pdf:
                        archivo_info['path'] = ruta_pdf
                        print("[OK]")
                    else:
                        print("[NO]")

            # ─── PASO 1: Validar todos los PDFs (sin acumular en memoria) ───
            rutas_validas = []
            for i, archivo_info in enumerate(archivos_ordenados, 1):
                ruta_archivo = archivo_info["path"]
                logger.debug(f"[{i}/{len(archivos_ordenados)}] Validando {ruta_archivo.name}...")

                try:
                    if not ruta_archivo.exists():
                        print("[NO] (no existe)")
                        continue

                    # Validar PDF (abrir, contar páginas, cerrar → libera memoria)
                    num_pages = 0
                    try:
                        reader = PdfReader(str(ruta_archivo))
                        num_pages = len(reader.pages)
                        del reader  # Liberar memoria del reader
                        if num_pages == 0:
                            print("[NO] (PDF vacío)")
                            continue
                    except Exception as e:
                        error_msg = str(e).lower()
                        if "eof" in error_msg or "broken" in error_msg or "damaged" in error_msg:
                            tamaño = ruta_archivo.stat().st_size
                            if tamaño < 100:
                                print(f"[NO] (PDF muy pequeño: {tamaño} bytes)")
                                continue
                            else:
                                print(f"[WARN] (PDF con daño menor, intentando usar...)", end=" ", flush=True)
                                num_pages = "?"
                        else:
                            print(f"[NO] (PDF inválido: {str(e)[:30]})")
                            continue

                    rutas_validas.append(ruta_archivo)
                    print(f"[OK] ({num_pages} páginas)")

                except Exception as e:
                    print(f"[NO] ({str(e)[:30]})")
                    continue

                finally:
                    if i % PROGRESO_CADA_N_ARCHIVOS == 0:
                        emitir(i)

            # Si no hay PDFs válidos, intentar modo alternativo (copiar único archivo)
            if not rutas_validas:
                print("\n[WARN] Modo alternativo: PDFs dañados, copiando como está...")
                if len(archivos_ordenados) == 1:
                    return self._copiar_unico(archivos_ordenados[0]["path"], numero_expediente, sufijo_salida)
                print("   [NO] Múltiples archivos dañados, no se pueden unificar")
                return None

            # ─── PASO 2: Unificar en LOTES para no llenar la memoria ───
            #
            # Si hay 50 PDFs y LOTE_UNIFICACION=10:
            #   Ronda 1: une PDFs 1-10 → _lote_0.pdf
            #   Ronda 2: une PDFs 11-20 → _lote_1.pdf
            #   ...
            #   Ronda final: une _lote_0..4.pdf → PDF final
            #
            # Esto limita la RAM a ~10 PDFs simultáneos en vez de 50.
            numero_sanitizado = (
                str(numero_expediente).replace("/", "_").replace("\\", "_").replace(":", "_")
            )
            sufijo = f"_{sufijo_salida}" if sufijo_salida else ""
            nombre_salida = f"Expediente_{numero_sanitizado}_UNIFICADO{sufijo}.pdf"
            ruta_salida = self.carpeta_salida / nombre_salida

            if len(rutas_validas) <= LOTE_UNIFICACION:
                # Pocos archivos → merge directo (sin intermedios)
                print(f"\n    Unificando {len(rutas_validas)} PDFs directamente...")
                total_incluidos = len(self._merge_lista(rutas_validas, ruta_salida))
            else:
                # Muchos archivos → merge por lotes
                print(f"\n    Unificando {len(rutas_validas)} PDFs en lotes de {LOTE_UNIFICACION}...")
                archivos_lote = []
                total_incluidos = 0
                for idx_lote in range(0, len(rutas_validas), LOTE_UNIFICACION):
                    lote = rutas_validas[idx_lote:idx_lote + LOTE_UNIFICACION]
                    ruta_lote = self.carpeta_temp / f"_lote_{idx_lote // LOTE_UNIFICACION}.pdf"
                    print(f"      Lote {idx_lote // LOTE_UNIFICACION + 1}: {len(lote)} archivos...", end=" ", flush=True)
                    incluidos = self._merge_lista(lote, ruta_lote)
                    total_incluidos += len(incluidos)
                    archivos_lote.append(ruta_lote)
                    if len(incluidos) == len(lote):
                        print("[OK]")
                    else:
                        print(f"[OK] ({len(incluidos)}/{len(lote)}, se omitieron {len(lote) - len(incluidos)})")
                    emitir(idx_lote + len(lote))
                    gc.collect()  # Forzar liberación de memoria entre lotes

                # Merge final de los archivos intermedios: recursivo, en
                # rondas de a lo sumo LOTE_UNIFICACION por vez (ver
                # _reducir_a_uno). Con expedientes grandes, la cantidad de
                # lotes intermedios puede superar LOTE_UNIFICACION (ej. 208
                # archivos / lote 5 = 42 intermedios) — un merge plano de
                # todos juntos acá reproduce el mismo pico de memoria que el
                # loteo de primer nivel existe para evitar, un escalón más
                # arriba. _reducir_a_uno también limpia los intermedios de
                # todos los niveles.
                print(f"      Merge final: {len(archivos_lote)} lote(s)...", end=" ", flush=True)
                self._reducir_a_uno(archivos_lote, ruta_salida)
                print("[OK]")

            # Verificar resultado
            if not ruta_salida.exists():
                print("   [NO] PDF final no fue generado")
                return None

            tamaño = ruta_salida.stat().st_size
            tamaño_mb = tamaño / (1024 * 1024)

            print(f"    PDF unificado creado exitosamente")
            print(f"      Archivos unidos: {total_incluidos}/{len(archivos_descargados)}")
            if total_incluidos < len(rutas_validas):
                print(f"      [WARN] {len(rutas_validas) - total_incluidos} archivo(s) válidos en apariencia "
                      f"pero no se pudieron unir (detalle arriba)")
            print(f"      Tamaño: {tamaño_mb:.2f} MB")
            print(f"      Ubicación: {ruta_salida}\n")

            return ruta_salida

        except ErrorUnificacion:
            raise
        except Exception as e:
            print(f"\n[NO] Error unificando PDFs: {e}")
            return None

    def _reducir_a_uno(self, rutas: List[Path], salida: Path, nivel: int = 0) -> None:
        """
        Reduce una lista de PDFs a uno solo (`salida`), en rondas de a lo
        sumo LOTE_UNIFICACION por vez, en vez de un único merge plano con
        todos juntos — aplicando el mismo loteo de `unificar()` de forma
        recursiva, tantos niveles como haga falta.

        Por qué: el loteo de primer nivel ya reduce N archivos originales a
        N/LOTE_UNIFICACION intermedios, pero si esa cantidad de intermedios
        sigue siendo mayor a LOTE_UNIFICACION, un merge final "plano" de
        todos esos intermedios juntos reproduce el mismo problema de
        memoria que el loteo existe para evitar, un escalón más arriba (en
        producción: 208 archivos / lote 5 = 42 intermedios, merge final
        plano con los 42 a la vez dejó el servidor en 1 MB libre).

        Borra `rutas` al terminar (ya sea el merge directo o, en el caso
        recursivo, tras copiarlas al nivel siguiente): así no se acumulan
        varios niveles de PDFs intermedios en disco a la vez.
        """
        if len(rutas) <= LOTE_UNIFICACION:
            self._merge_lista(rutas, salida)
        else:
            print(f"\n      [MERGE] {len(rutas)} intermedios de más, agrupando de a "
                  f"{LOTE_UNIFICACION} (nivel {nivel + 1})...", end=" ", flush=True)
            siguiente_nivel = []
            for idx in range(0, len(rutas), LOTE_UNIFICACION):
                grupo = rutas[idx:idx + LOTE_UNIFICACION]
                ruta_grupo = self.carpeta_temp / f"_nivel{nivel}_{idx // LOTE_UNIFICACION}.pdf"
                self._merge_lista(grupo, ruta_grupo)
                siguiente_nivel.append(ruta_grupo)
                gc.collect()
            print("[OK]")
            self._reducir_a_uno(siguiente_nivel, salida, nivel=nivel + 1)

        for ruta in rutas:
            try:
                ruta.unlink()
            except Exception:
                pass

    def _merge_lista(self, rutas: List[Path], salida: Path) -> List[Path]:
        """
        Une una lista de PDFs en un solo archivo.
        Método auxiliar usado tanto para lotes como para merge directo.

        Si un PDF individual falla al añadirse, se lo omite y se sigue con
        el resto en vez de perder el lote entero. Por qué: la validación
        previa (PdfReader + contar páginas) es más laxa que lo que hace
        PdfMerger.append() acá — append() copia los objetos completos
        (fuentes, streams) y puede toparse recién ahí con una corrupción
        real que PdfReader no detectó (ya pasó en producción: 200 archivos
        descargados y validados bien, uno solo con "EOF marker not found"
        tiró abajo la unificación completa y se perdió todo el trabajo).

        Args:
            rutas: Lista de Path a PDFs (ya pasaron la validación previa)
            salida: Ruta del archivo de salida

        Retorna:
            List[Path]: subconjunto de `rutas` que efectivamente se unió
        """
        merger = PdfWriter()
        incluidos = []
        try:
            for ruta in rutas:
                try:
                    merger.append(str(ruta))
                    incluidos.append(ruta)
                except Exception as e:
                    print(f"\n      [WARN] {ruta.name} no se pudo unir ({str(e)[:50]}), se omite")
                    logger.warning(f"PDF omitido en unificación: {ruta.name}: {e}")
            with open(salida, "wb") as f:
                merger.write(f)
        finally:
            merger.close()
        return incluidos

    def _copiar_unico(self, ruta_archivo: Path, numero_expediente: str, sufijo_salida: str = '') -> Optional[Path]:
        """
        Copia un solo archivo como PDF final (fallback cuando hay un único archivo).

        Args:
            ruta_archivo: Ruta del archivo a copiar
            numero_expediente: Número de expediente para el nombre
            sufijo_salida: mismo token de `unificar()`, para que el nombre sea único por job

        Returns:
            Path del PDF copiado, o None si falla
        """
        import shutil
        try:
            numero_sanitizado = (
                str(numero_expediente).replace("/", "_").replace("\\", "_").replace(":", "_")
            )
            sufijo = f"_{sufijo_salida}" if sufijo_salida else ""
            nombre_salida = f"Expediente_{numero_sanitizado}_UNIFICADO{sufijo}.pdf"
            ruta_salida = self.carpeta_salida / nombre_salida
            shutil.copy2(str(ruta_archivo), str(ruta_salida))
            tamaño_mb = ruta_salida.stat().st_size / (1024 * 1024)
            print(f"    PDF creado (modo copia): {tamaño_mb:.2f} MB")
            return ruta_salida
        except Exception as e:
            print(f"   [NO] Error copiando: {e}")
            return None

    def limpiar_temporales(self, mantener_originales: bool = False) -> int:
        """
        Limpia los archivos temporales descargados.

        Args:
            mantener_originales: Si True, mantiene los archivos originales

        Retorna:
            int: Cantidad de archivos eliminados

        Raises:
            ErrorUnificacion: Si ocurre un error crítico durante la limpieza
        """
        if mantener_originales:
            logger.debug("Limpieza de temporales deshabilitada (mantener_originales=True)")
            return 0

        print("\n️  Limpiando archivos temporales...\n")

        eliminados = 0
        try:
            # Buscar todos los PDFs en la carpeta temporal
            for archivo in self.carpeta_temp.glob("*.pdf"):
                # No eliminar el archivo unificado
                if "UNIFICADO" not in archivo.name:
                    try:
                        archivo.unlink()
                        eliminados += 1
                        print(f"   [OK] Eliminado: {archivo.name}")
                    except Exception as e:
                        print(f"   [WARN]  Error eliminando {archivo.name}: {e}")

            if eliminados > 0:
                print(f"\n    {eliminados} archivo(s) temporal(es) eliminado(s)")
            else:
                print(f"\n   [INFO]  No hay archivos temporales para eliminar")

        except Exception as e:
            print(f"   [NO] Error limpiando temporales: {e}")

        return eliminados


def crear_unificador(carpeta_temp: Path, carpeta_salida: Optional[Path] = None) -> UnificadorPDF:
    """
    Función auxiliar para crear un unificador preconfigurado.

    Args:
        carpeta_temp: Carpeta con archivos descargados
        carpeta_salida: Carpeta donde guardar el PDF unificado

    Retorna:
        UnificadorPDF: Unificador listo para usar
    """
    logger.debug(
        f"Creando unificador con carpeta_temp={carpeta_temp}, carpeta_salida={carpeta_salida}"
    )
    return UnificadorPDF(carpeta_temp, carpeta_salida)
