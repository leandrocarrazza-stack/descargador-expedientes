"""
Configuración del Descargador de Expedientes
=============================================

Ambiente: desarrollo, testing, producción
Credenciales: cargadas desde .env (NUNCA hardcodeadas)

IMPORTANTE:
- Variables sensibles en .env: SECRET_KEY, DATABASE_URL, STRIPE_*, ANTHROPIC_API_KEY
- Este archivo NO contiene credenciales
- En producción: todas las variables env deben estar configuradas
"""

import os
import logging
from pathlib import Path
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo
from dotenv import load_dotenv

# Cargar variables de entorno desde .env
load_dotenv()

# ═══════════════════════════════════════════════════════════════════════════
#  CONFIGURACIÓN BASE
# ═══════════════════════════════════════════════════════════════════════════

# Carpeta base del proyecto
PROJECT_DIR = Path(__file__).parent

# Ambiente: development, testing, production
FLASK_ENV = os.getenv('FLASK_ENV', 'development')
DEBUG = FLASK_ENV == 'development'

# ═══════════════════════════════════════════════════════════════════════════
#  CONFIGURACIÓN DE FLASK
# ═══════════════════════════════════════════════════════════════════════════

# Secret key para sesiones y CSRF (CRÍTICO: cambiar en producción)
_DEFAULT_SECRET = 'dev-secret-key-change-in-production'
SECRET_KEY = os.getenv('SECRET_KEY', _DEFAULT_SECRET)
if FLASK_ENV == 'production' and SECRET_KEY == _DEFAULT_SECRET:
    raise RuntimeError("CRITICAL: SECRET_KEY env var no configurada en producción.")

# Configuración de sesión
PERMANENT_SESSION_LIFETIME = timedelta(hours=8)  # Sesión válida por 8 horas
SESSION_COOKIE_SECURE = FLASK_ENV == 'production'  # HTTPS solo en producción
SESSION_COOKIE_HTTPONLY = True  # No accesible desde JavaScript
SESSION_COOKIE_SAMESITE = 'Lax'  # Lax permite csrf_token() en navegación directa
SESSION_REFRESH_EACH_REQUEST = True  # Refrescar expiry en cada request

# ═══════════════════════════════════════════════════════════════════════════
#  CONFIGURACIÓN DE BASE DE DATOS
# ═══════════════════════════════════════════════════════════════════════════

# URL de conexión a BD
# Desarrollo: SQLite (local)
# Producción: PostgreSQL (Render)
if FLASK_ENV == 'testing':
    SQLALCHEMY_DATABASE_URI = 'sqlite:///:memory:'  # BD en memoria para testing
elif FLASK_ENV == 'production':
    DATABASE_URL = os.getenv('DATABASE_URL')
    if not DATABASE_URL:
        raise ValueError("❌ DATABASE_URL env var not set in production")
    # Render usa postgres:// pero SQLAlchemy 1.4+ requiere postgresql://
    SQLALCHEMY_DATABASE_URI = DATABASE_URL.replace('postgres://', 'postgresql://', 1)
else:
    # Desarrollo: SQLite local
    SQLALCHEMY_DATABASE_URI = f'sqlite:///{PROJECT_DIR / "app.db"}'

# Configuración SQLAlchemy
SQLALCHEMY_TRACK_MODIFICATIONS = False
SQLALCHEMY_ECHO = DEBUG  # Log de queries en modo debug

# ═══════════════════════════════════════════════════════════════════════════
#  CONFIGURACIÓN DE DIRECTORIOS
# ═══════════════════════════════════════════════════════════════════════════

# Crear directorios si no existen
for directorio in [PROJECT_DIR / "temp", PROJECT_DIR / "output", PROJECT_DIR / "logs"]:
    directorio.mkdir(exist_ok=True)

# Carpeta de archivos temporales
TEMP_DIR = PROJECT_DIR / "temp"

# Carpeta de PDFs finales
OUTPUT_DIR = PROJECT_DIR / "output"

# Carpeta de logs
LOGS_DIR = PROJECT_DIR / "logs"

# ═══════════════════════════════════════════════════════════════════════════
#  STORAGE DE PDFS (Cloudflare R2 — S3-compatible)
# ═══════════════════════════════════════════════════════════════════════════

# Credenciales R2 (panel de Cloudflare → R2 → Manage API Tokens)
R2_ACCOUNT_ID = os.getenv('R2_ACCOUNT_ID', '')
R2_ACCESS_KEY_ID = os.getenv('R2_ACCESS_KEY_ID', '')
R2_SECRET_ACCESS_KEY = os.getenv('R2_SECRET_ACCESS_KEY', '')
R2_BUCKET = os.getenv('R2_BUCKET', '')

# Storage habilitado solo si están las 4 variables. Si no, StoragePDF cae a
# un backend local en disco (desarrollo, o producción sin R2 configurado).
STORAGE_HABILITADO = all([R2_ACCOUNT_ID, R2_ACCESS_KEY_ID, R2_SECRET_ACCESS_KEY, R2_BUCKET])

# Backend local de storage (fallback cuando STORAGE_HABILITADO es False).
_pdf_store_env = os.getenv('PDF_STORE_DIR')
if _pdf_store_env:
    PDF_STORE_DIR = Path(_pdf_store_env)
elif str(os.getenv('MESA_VIRTUAL_SESSION_PATH', '')).startswith('/data'):
    PDF_STORE_DIR = Path('/data/pdfs')
else:
    PDF_STORE_DIR = PROJECT_DIR / "pdf_store"
PDF_STORE_DIR.mkdir(parents=True, exist_ok=True)

# Días desde el último acceso que se conserva un PDF en el storage antes de
# purgarlo (no aplica al disco local de output/, que usa PDF_TTL_HOURS).
RETENCION_PDF_DIAS = int(os.getenv('RETENCION_PDF_DIAS', '180'))

# URL base pública de la app, para construir links absolutos (ej. en emails)
# desde un thread en background sin request context.
BASE_URL = os.getenv('BASE_URL', 'https://foja.com.ar')

# ═══════════════════════════════════════════════════════════════════════════
#  CONFIGURACIÓN DE MESA VIRTUAL (web scraping)
# ═══════════════════════════════════════════════════════════════════════════

# URL base de la Mesa Virtual
MESA_VIRTUAL_URL = "https://mesavirtual.jusentrerios.gov.ar"

# Endpoint de la API GraphQL
API_GRAPHQL = "https://mesavirtual.jusentrerios.gov.ar/api/graphql"

# Endpoint de descarga de archivos
API_ARCHIVOS = "https://mesavirtual.jusentrerios.gov.ar/api/archivos"

# Timeout para requests HTTP (en segundos)
REQUEST_TIMEOUT = 30

# Reintentos automáticos si falla una descarga
MAX_REINTENTOS = 3

# Limpiar archivos temporales al finalizar
LIMPIAR_TEMP = True

# ═══════════════════════════════════════════════════════════════════════════
#  CONFIGURACIÓN DE LOGGING
# ═══════════════════════════════════════════════════════════════════════════

# Nivel de logging para archivo (DEBUG, INFO, WARNING, ERROR, CRITICAL)
LOG_LEVEL_ARCHIVO = logging.DEBUG

# Nivel de logging para consola (más restrictivo que archivo)
LOG_LEVEL_CONSOLA = logging.INFO

# ═══════════════════════════════════════════════════════════════════════════
#  CONFIGURACIÓN DE LIBREOFFICE (conversión RTF  PDF)
# ═══════════════════════════════════════════════════════════════════════════

# Intentar convertir RTF a PDF (requiere LibreOffice instalado)
CONVERTIR_RTF = True

# Timeout para conversión (en segundos)
CONVERSION_TIMEOUT = 60

# ═══════════════════════════════════════════════════════════════════════════
#  CONFIGURACIÓN DE PLANES Y CRÉDITOS
# ═══════════════════════════════════════════════════════════════════════════

# Fecha desde la cual rigen los precios nuevos (00:00 hora de Argentina).
# Se fija la zona horaria porque Render corre en UTC: sin ella el cambio
# ocurriría a las 21:00 del 30/11.
FECHA_AUMENTO_PRECIOS = datetime(2026, 12, 1, tzinfo=ZoneInfo('America/Argentina/Buenos_Aires'))

# Planes de compra de créditos (cada crédito = 1 descarga) — precios hasta el 30/11/2026
PLANES_ANTERIORES = {
    'individual': {
        'nombre': 'Individual',
        'creditos': 1,
        'precio_ars': 3000,
        'descripcion': '1 descarga · $3.000 c/u'
    },
    'estudio': {
        'nombre': 'Estudio',
        'creditos': 10,
        'precio_ars': 24000,  # $2.400 c/u, ahorra $6.000
        'descripcion': '10 descargas · $2.400 c/u'
    },
    'matricula': {
        'nombre': 'Estudio Plus',  # la clave interna sigue siendo 'matricula'
        'creditos': 30,
        'precio_ars': 63000,  # $2.100 c/u, ahorra $27.000
        'descripcion': '30 descargas · $2.100 c/u'
    }
}

# Planes desde el 1/12/2026
PLANES_NUEVOS = {
    'individual': {
        'nombre': 'Individual',
        'creditos': 1,
        'precio_ars': 5000,
        'descripcion': '1 descarga · $5.000 c/u'
    },
    'estudio': {
        'nombre': 'Estudio',
        'creditos': 10,
        'precio_ars': 40000,  # $4.000 c/u, ahorra $10.000
        'descripcion': '10 descargas · $4.000 c/u'
    },
    'matricula': {
        'nombre': 'Estudio Plus',  # la clave interna sigue siendo 'matricula'
        'creditos': 30,
        'precio_ars': 90000,  # $3.000 c/u, ahorra $60.000
        'descripcion': '30 descargas · $3.000 c/u'
    }
}


def planes_vigentes(ahora=None):
    """Devuelve los planes que rigen en este momento (se evalúa en cada request)."""
    ahora = ahora or datetime.now(ZoneInfo('America/Argentina/Buenos_Aires'))
    return PLANES_NUEVOS if ahora >= FECHA_AUMENTO_PRECIOS else PLANES_ANTERIORES


# ═══════════════════════════════════════════════════════════════════════════
#  CONFIGURACIÓN DE STRIPE (pagos)
# ═══════════════════════════════════════════════════════════════════════════

STRIPE_PUBLIC_KEY = os.getenv('STRIPE_PUBLIC_KEY', '')
STRIPE_SECRET_KEY = os.getenv('STRIPE_SECRET_KEY', '')
STRIPE_WEBHOOK_SECRET = os.getenv('STRIPE_WEBHOOK_SECRET', '')

# ═══════════════════════════════════════════════════════════════════════════
#  CONTACTO Y SOPORTE
# ═══════════════════════════════════════════════════════════════════════════

CONTACT_EMAIL = os.getenv('CONTACT_EMAIL', '')
CONTACT_WHATSAPP = os.getenv('CONTACT_WHATSAPP', '')

# ═══════════════════════════════════════════════════════════════════════════
#  RESPONSABLE DEL SITIO Y TÉRMINOS (templates/legal_*.html, pie de página)
# ═══════════════════════════════════════════════════════════════════════════

# Datos de la persona responsable de Foja. Se cargan por variable de entorno
# (no van en el repo). Si falta alguno, el pie de página no muestra el bloque.
RESPONSABLE_NOMBRE = os.getenv('RESPONSABLE_NOMBRE', '').strip()
RESPONSABLE_CUIT = os.getenv('RESPONSABLE_CUIT', '').strip()
RESPONSABLE_DOMICILIO = os.getenv('RESPONSABLE_DOMICILIO', '').strip()
RESPONSABLE_EMAIL = os.getenv('RESPONSABLE_EMAIL', '').strip() or CONTACT_EMAIL

# Versión de los Términos y Política de Privacidad vigentes. Se guarda en cada
# usuario al registrarse (User.terminos_version); al cambiarla, se puede pedir
# nueva aceptación. TERMINOS_BORRADOR=1 muestra el cartel "En preparación" hasta
# que se publique el texto definitivo (la política de privacidad es el art. 25).
TERMINOS_VERSION = os.getenv('TERMINOS_VERSION', '2026-10').strip()
TERMINOS_FECHA = os.getenv('TERMINOS_FECHA', '27 de octubre de 2026').strip()
TERMINOS_BORRADOR = os.getenv('TERMINOS_BORRADOR', '1').strip() == '1'

# ═══════════════════════════════════════════════════════════════════════════
#  CONTADOR DE PLAZOS (modulos/plazos)
# ═══════════════════════════════════════════════════════════════════════════

# Hora en que abren los tribunales (el sitio del STJER informa "horario de 7 a 13").
# Sirve para mostrar hasta qué hora rige la gracia de 2 horas del art. 124 CPCCN.
PLAZOS_HORA_APERTURA = os.getenv('PLAZOS_HORA_APERTURA', '07:00').strip()
if not __import__('re').fullmatch(r'([01]?\d|2[0-2]):[0-5]\d', PLAZOS_HORA_APERTURA):
    PLAZOS_HORA_APERTURA = '07:00'   # valor mal escrito en el entorno: se vuelve al horario habitual

# Sincronización automática del calendario con jusentrerios.gov.ar (hilo de fondo).
# Por defecto solo en producción: en desarrollo y tests no sale a internet solo.
PLAZOS_SYNC_AUTO = os.getenv('PLAZOS_SYNC_AUTO', 'true' if FLASK_ENV == 'production' else 'false').lower() == 'true'
# Cada cuántos días corre. Alcanza con 15: la página de feriados casi no cambia y
# el admin puede forzarla con "Sincronizar ahora" en /admin/calendario.
PLAZOS_SYNC_DIAS = float(os.getenv('PLAZOS_SYNC_DIAS', '15'))

# Avisos por mail de los plazos guardados (modulos/plazos/avisos.py). Solo se activan solos en
# Render (que define la variable RENDER), así una PC de desarrollo nunca manda mails de verdad.
# PLAZOS_AVISOS_AUTO=true/false lo fuerza en cualquier entorno.
PLAZOS_AVISOS_AUTO = os.getenv('PLAZOS_AVISOS_AUTO', 'true' if os.getenv('RENDER') else 'false').lower() == 'true'
# Hora (de Argentina) desde la que se mandan los avisos de cada día
PLAZOS_AVISOS_HORA = int(os.getenv('PLAZOS_AVISOS_HORA', '7'))
# Cuántos plazos activos puede guardar una cuenta sin créditos (con créditos o admin: sin límite práctico)
PLAZOS_LIMITE_GRATIS = int(os.getenv('PLAZOS_LIMITE_GRATIS', '3'))

# ═══════════════════════════════════════════════════════════════════════════
#  EMAIL (Flask-Mail / SMTP)
# ═══════════════════════════════════════════════════════════════════════════

MAIL_SERVER = os.getenv('MAIL_SERVER', 'smtp.gmail.com')
MAIL_PORT = int(os.getenv('MAIL_PORT', 587))
MAIL_USE_TLS = os.getenv('MAIL_USE_TLS', 'true').lower() == 'true'
# Puerto 465 de Gmail usa SSL directo (no STARTTLS): MAIL_USE_SSL=true y MAIL_USE_TLS=false
MAIL_USE_SSL = os.getenv('MAIL_USE_SSL', 'false').lower() == 'true'
# Segundos máximos de espera al servidor SMTP (evita que un envío cuelgue el request)
MAIL_TIMEOUT = int(os.getenv('MAIL_TIMEOUT', 20))
MAIL_USERNAME = os.getenv('MAIL_USERNAME', '')
MAIL_PASSWORD = os.getenv('MAIL_PASSWORD', '')
MAIL_DEFAULT_SENDER = os.getenv('MAIL_DEFAULT_SENDER', MAIL_USERNAME)

# ═══════════════════════════════════════════════════════════════════════════
#  CONFIGURACIÓN DE CELERY (tareas asincrónicas)
# ═══════════════════════════════════════════════════════════════════════════

# Redis URL para Celery broker
CELERY_BROKER_URL = os.getenv('REDIS_URL', 'redis://localhost:6379/0')
CELERY_RESULT_BACKEND = os.getenv('REDIS_URL', 'redis://localhost:6379/0')

# Configuración de Celery
CELERY_POOL = 'threads'  # 'threads', 'solo', o 'processes'
CELERY_CONFIG = {
    'broker_url': CELERY_BROKER_URL,
    'result_backend': CELERY_RESULT_BACKEND,
    'task_serializer': 'json',
    'accept_content': ['json'],
    'result_serializer': 'json',
    'timezone': 'America/Argentina/Buenos_Aires',
    'enable_utc': True,
    'task_track_started': True,
    'task_time_limit': 30 * 60,  # 30 minutos
}


# ═══════════════════════════════════════════════════════════════════════════
#  VALIDACIÓN AUTOMÁTICA
# ═══════════════════════════════════════════════════════════════════════════


def validar_config():
    """Valida que la configuración básica sea correcta."""
    # Verificar que las URLs estén configuradas
    if not MESA_VIRTUAL_URL or not API_GRAPHQL or not API_ARCHIVOS:
        print("\n" + "═" * 70)
        print("  ❌ ERROR: URLs NO CONFIGURADAS")
        print("═" * 70 + "\n")
        print("Edita config.py y asegúrate de que las URLs estén presentes.")
        print("\n" + "═" * 70 + "\n")
        return False

    return True


if __name__ == "__main__":
    print("Validando configuración...")
    if validar_config():
        print("✅ Configuración válida")
    else:
        print("❌ Configuración incompleta")
