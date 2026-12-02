#!/usr/bin/env python3
"""
Servidor Flask para Descargador de Expedientes
==============================================

Aplicación principal que:
1. Inicializa Flask y extensiones (SQLAlchemy, Login, CORS)
2. Registra blueprints de rutas
3. Maneja errores y logging
4. Configura seguridad

Uso:
    # Desarrollo local
    python servidor.py

    # Producción
    gunicorn --bind 0.0.0.0:5000 servidor:app
"""

import os
import sys
from pathlib import Path

# Agregar proyecto a sys.path
sys.path.insert(0, str(Path(__file__).parent))

from flask import Flask, Response, render_template, redirect, url_for
from flask_login import LoginManager, UserMixin, current_user
from flask_cors import CORS

import config
from modulos.database import db, migrate
from modulos.models import User
# Celery está deprecated - usamos threading en lugar de Celery para descargas
# from modulos.celery_app import init_celery_with_app
from modulos.extensions import limiter, csrf, mail

# Logger simple sin módulo externo
import logging
logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

# ═══════════════════════════════════════════════════════════════════════════
#  CREAR APLICACIÓN FLASK
# ═══════════════════════════════════════════════════════════════════════════


def crear_app(config_obj=None):
    """
    Factory pattern para crear la aplicación Flask.

    Args:
        config_obj: Objeto de configuración (por defecto: config.py)

    Returns:
        Flask: Aplicación configurada
    """
    app = Flask(__name__)

    # Cargar configuración
    app.config.from_object(config_obj or config)

    # ═════════════════════════════════════════════════════════════════════
    #  INICIALIZAR EXTENSIONES
    # ═════════════════════════════════════════════════════════════════════

    # Base de datos
    db.init_app(app)
    migrate.init_app(app, db)

    # Flask-Login
    login_manager = LoginManager()
    login_manager.init_app(app)
    login_manager.login_view = 'auth.login'  # Redirige a login si no autenticado
    login_manager.login_message = ' Por favor inicia sesión'
    login_manager.login_message_category = 'info'

    @login_manager.user_loader
    def cargar_usuario(user_id):
        """Carga un usuario por ID (necesario para Flask-Login)."""
        return db.session.get(User, int(user_id))

    # CORS - solo orígenes configurados
    allowed_origins_raw = os.getenv('CORS_ALLOWED_ORIGINS', '')
    allowed_origins = [o.strip() for o in allowed_origins_raw.split(',') if o.strip()]
    if not allowed_origins:
        logger.warning("[SECURITY] CORS_ALLOWED_ORIGINS no configurado — bloqueando cross-origin")
    CORS(app, origins=allowed_origins or [], supports_credentials=True)

    # Inicializar rate limiter, CSRF y mail
    limiter.init_app(app)
    csrf.init_app(app)
    mail.init_app(app)

    # ═════════════════════════════════════════════════════════════════════
    #  NOTA: Celery está deprecated
    # ═════════════════════════════════════════════════════════════════════
    # Usamos threading en lugar de Celery para descargas asincrónicas.
    # Los archivos de Celery se mantienen para compatibilidad con código antiguo.
    # init_celery_with_app(app)  ← Comentado - no es necesario
    logger.info("[OK] Tareas asincrónicas via threading (Celery deprecated)")

    # ═════════════════════════════════════════════════════════════════════
    #  CREAR TABLAS Y CONTEXTO DE APLICACIÓN
    # ═════════════════════════════════════════════════════════════════════

    with app.app_context():
        try:
            db.create_all()
            logger.info(f"[OK] Tablas de BD creadas (ambiente: {config.FLASK_ENV})")
        except Exception as e:
            # Con múltiples workers de Gunicorn puede haber condición de carrera
            # al crear tablas simultáneamente. Si ya existen, es seguro continuar.
            error_str = str(e)
            if "already exists" in error_str or "UniqueViolation" in error_str:
                logger.info("[OK] Tablas ya existentes (otro worker las creó primero)")
            else:
                raise

        # db.create_all() no agrega columnas a tablas que ya existen: las
        # columnas nuevas de modulos/models.py necesitan esta migración
        # ligera (ver modulos/migraciones.py). Se deja propagar cualquier
        # error (fail-fast): mejor no arrancar que arrancar con columnas
        # faltantes y reventar en el primer INSERT que las use.
        from modulos.migraciones import aplicar_migraciones_ligeras
        aplicar_migraciones_ligeras(db)

    # ═════════════════════════════════════════════════════════════════════
    #  REGISTRAR BLUEPRINTS
    # ═════════════════════════════════════════════════════════════════════

    from rutas.auth import auth_bp
    from rutas.pagos import pagos_bp
    from rutas.descargas import descargas_bp, limpiar_pdfs_antiguos, iniciar_limpieza_periodica_pdfs
    from rutas.admin import admin_bp
    from rutas.contacto import contacto_bp
    from rutas.cuenta import cuenta_bp
    from rutas.plazos import plazos_bp
    from rutas.promos import promos_bp
    from rutas.legal import legal_bp

    app.register_blueprint(auth_bp)
    app.register_blueprint(pagos_bp)
    app.register_blueprint(descargas_bp)
    app.register_blueprint(admin_bp)
    app.register_blueprint(contacto_bp)
    app.register_blueprint(cuenta_bp)
    app.register_blueprint(plazos_bp)
    app.register_blueprint(promos_bp)
    app.register_blueprint(legal_bp)

    logger.info("[OK] Blueprints registrados (auth, pagos, descargas, admin, contacto, cuenta, plazos)")

    # Calendario del contador de plazos: se mantiene al día solo, leyendo el
    # sitio oficial del STJER cada tanto (ver modulos/plazos/sync_stjer.py).
    # Apagado por defecto fuera de producción (config.PLAZOS_SYNC_AUTO).
    if config.PLAZOS_SYNC_AUTO:
        from modulos.plazos.sync_stjer import iniciar_sincronizacion_periodica
        iniciar_sincronizacion_periodica(app, cada_dias=config.PLAZOS_SYNC_DIAS)
        logger.info("[OK] Sincronización automática del calendario judicial activada")

    # Avisos por mail de los plazos guardados (modulos/plazos/avisos.py). Solo en Render
    # (config.PLAZOS_AVISOS_AUTO): una PC de desarrollo no debe mandar mails de verdad.
    if config.PLAZOS_AVISOS_AUTO:
        from modulos.plazos.avisos import iniciar_avisos_periodicos
        iniciar_avisos_periodicos(app)
        logger.info("[OK] Avisos por mail de plazos guardados activados")

    # Limpiar PDFs antiguos del disco al iniciar la app, y repetirlo cada
    # hora mientras el proceso siga vivo (ver iniciar_limpieza_periodica_pdfs):
    # sin la repetición, un proceso que corre varios días sin reiniciarse
    # deja que el disco se llene de a poco entre deploys.
    limpiar_pdfs_antiguos()
    iniciar_limpieza_periodica_pdfs(app)

    # Matar cualquier soffice.bin residual de un proceso anterior (crash,
    # redeploy a mitad de una conversión). Se hace UNA sola vez acá, al
    # arrancar: con la cola de concurrencia (modulos/concurrencia.py) puede
    # haber más de un pipeline corriendo a la vez, así que llamar a esto
    # dentro de cada descarga mataría la conversión en vuelo de otro job
    # (ver el uso de matar_procesos_soffice() en modulos/pipeline.py, ahora
    # gateado por el permiso exclusivo de conversión).
    from modulos.conversion import matar_procesos_soffice
    matar_procesos_soffice()

    # Mismo criterio para Chrome/chromedriver: si el proceso se reinició sin
    # que un container nuevo reemplace al viejo (ej. un restart del worker
    # de gunicorn), puede haber quedado un chromedriver colgado de una
    # sesión anterior. limpiar_chrome_huerfano() también corre antes de CADA
    # Chrome nuevo (ver _crear_driver_headless en modulos/auth_mv.py); esto
    # es sólo para liberar esa RAM de entrada, sin esperar al próximo login
    # o descarga.
    from modulos.auth_mv import limpiar_chrome_huerfano
    limpiar_chrome_huerfano()

    # ═════════════════════════════════════════════════════════════════════
    #  RUTAS PRINCIPALES
    # ═════════════════════════════════════════════════════════════════════

    @app.route('/')
    def index():
        """Página de inicio: Descargar es la sección principal para un usuario logueado."""
        from flask_login import current_user

        if current_user.is_authenticated:
            return redirect(url_for('descargas.descargar_expediente_sync'))
        else:
            from modulos.models import registrar_evento
            registrar_evento('visita', 'inicio')   # estadísticas de uso
            from modulos.plazos.calculo import TIPOS_NOTIFICACION, MODOS
            return render_template('inicio.html', tipos_notificacion=TIPOS_NOTIFICACION, modos=MODOS,
                                   url_canonica=config.BASE_URL.rstrip('/') + '/')

    # Páginas públicas que Google puede indexar. Todo lo demás (cuenta, descargas,
    # pagos, admin, login) es privado y se excluye en robots.txt.
    PAGINAS_PUBLICAS = ('/', '/plazos/', '/plazos/feriados/', '/contacto/', '/terminos', '/privacidad')

    @app.route('/robots.txt')
    def robots_txt():
        base = config.BASE_URL.rstrip('/')
        lineas = ['User-agent: *', 'Allow: /']
        lineas += [f'Disallow: {p}' for p in ('/admin/', '/auth/', '/cuenta/', '/descargas/', '/pagos/', '/promociones/', '/plazos/mis-plazos', '/plazos/api/')]
        lineas += ['', f'Sitemap: {base}/sitemap.xml', '']
        return Response('\n'.join(lineas), mimetype='text/plain')

    @app.route('/sitemap.xml')
    def sitemap_xml():
        base = config.BASE_URL.rstrip('/')
        urls = ''.join(f'<url><loc>{base}{p}</loc></url>' for p in PAGINAS_PUBLICAS)
        xml = ('<?xml version="1.0" encoding="UTF-8"?>'
               f'<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">{urls}</urlset>')
        return Response(xml, mimetype='application/xml')

    @app.route('/dashboard')
    def dashboard():
        """Alias viejo del panel: redirige permanentemente a Descargar, ahora la página principal."""
        return redirect(url_for('descargas.descargar_expediente_sync'), code=301)

    # ═════════════════════════════════════════════════════════════════════
    #  SECURITY HEADERS
    # ═════════════════════════════════════════════════════════════════════

    @app.after_request
    def add_security_headers(response):
        response.headers['X-Content-Type-Options'] = 'nosniff'
        response.headers['X-Frame-Options'] = 'DENY'
        response.headers['X-XSS-Protection'] = '1; mode=block'
        response.headers['Referrer-Policy'] = 'strict-origin-when-cross-origin'
        response.headers['Content-Security-Policy'] = (
            "default-src 'self'; "
            "script-src 'self' https://cdn.jsdelivr.net 'unsafe-inline'; "
            "style-src 'self' https://cdn.jsdelivr.net https://fonts.googleapis.com 'unsafe-inline'; "
            "font-src 'self' https://fonts.gstatic.com https://cdn.jsdelivr.net; "
            "img-src 'self' data:; "
            "connect-src 'self' https://cdn.jsdelivr.net; "
            "frame-ancestors 'none';"
        )
        return response

    # ═════════════════════════════════════════════════════════════════════
    #  MANEJO DE ERRORES
    # ═════════════════════════════════════════════════════════════════════

    @app.errorhandler(404)
    def pagina_no_encontrada(error):
        """Error 404."""
        return render_template('error.html', error='Página no encontrada'), 404

    @app.errorhandler(500)
    def error_servidor(error):
        """Error 500."""
        logger.error(f"Error 500: {error}", exc_info=True)
        return render_template('error.html', error='Error interno del servidor'), 500

    @app.errorhandler(403)
    def sin_permiso(error):
        """Error 403 (forbidden)."""
        return render_template('error.html', error='No tienes permiso'), 403

    # ═════════════════════════════════════════════════════════════════════
    #  CONTEXT PROCESSORS (variables disponibles en todos los templates)
    # ═════════════════════════════════════════════════════════════════════

    @app.context_processor
    def inyectar_planes():
        """Inyecta planes en todos los templates."""
        return dict(planes=config.planes_vigentes())

    @app.context_processor
    def inyectar_contacto():
        """Inyecta datos de contacto en todos los templates."""
        return dict(
            contact_email=config.CONTACT_EMAIL,
            contact_whatsapp=config.CONTACT_WHATSAPP,
        )

    @app.context_processor
    def inyectar_responsable():
        """Datos de la persona responsable de Foja y estado de los documentos legales.

        responsable es None si falta alguno de los datos obligatorios: así el
        pie de página no muestra un bloque a medias.

        terminos_borrador: el texto solo se publica como definitivo si su flag
        de borrador está apagado Y están cargados todos los datos del
        responsable (incluido el email, que el texto usa para bajas y
        notificaciones). Si no, la página sigue mostrando el cartel
        "En preparación" en vez de un texto con datos faltantes.
        """
        datos = dict(
            nombre=config.RESPONSABLE_NOMBRE,
            cuit=config.RESPONSABLE_CUIT,
            domicilio=config.RESPONSABLE_DOMICILIO,
            email=config.RESPONSABLE_EMAIL,
        )
        completo = all(datos[k] for k in ('nombre', 'cuit', 'domicilio'))
        publicable = completo and bool(datos['email'])
        return dict(
            responsable=datos if completo else None,
            terminos_version=config.TERMINOS_VERSION,
            terminos_fecha=config.TERMINOS_FECHA,
            terminos_borrador=config.TERMINOS_BORRADOR or not publicable,
            retencion_pdf_dias=config.RETENCION_PDF_DIAS,
        )

    @app.context_processor
    def inyectar_popup_terminos():
        """pedir_terminos: si hay que mostrar el popup de aceptación (templates/_popup_terminos.html).

        Se muestra al usuario logueado que no aceptó la versión vigente (nunca aceptó, o cambió
        config.TERMINOS_VERSION), y solo si el texto está publicado (no en borrador).
        """
        # Fuera de un request (emails renderizados desde scripts) current_user no existe
        if not getattr(current_user, 'is_authenticated', False):
            return dict(pedir_terminos=False)
        datos = (config.RESPONSABLE_NOMBRE, config.RESPONSABLE_CUIT,
                 config.RESPONSABLE_DOMICILIO, config.RESPONSABLE_EMAIL)
        publicado = all(datos) and not config.TERMINOS_BORRADOR
        return dict(pedir_terminos=publicado and current_user.terminos_version != config.TERMINOS_VERSION)

    # ═════════════════════════════════════════════════════════════════════
    #  LOGGING
    # ═════════════════════════════════════════════════════════════════════

    logger.info(f"[OK] Aplicación Flask inicializada (ambiente: {config.FLASK_ENV})")

    return app


# ═══════════════════════════════════════════════════════════════════════════
#  CREAR LA APP
# ═══════════════════════════════════════════════════════════════════════════

app = crear_app()

if __name__ == '__main__':
    """Ejecuta el servidor de desarrollo."""
    logger.info(" Iniciando servidor Flask...")

    app.run(
        host='0.0.0.0',
        port=int(os.getenv('PORT', 5000)),
        debug=config.DEBUG,
        use_reloader=config.DEBUG
    )
