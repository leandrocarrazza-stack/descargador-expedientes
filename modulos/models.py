"""
Modelos de Base de Datos con SQLAlchemy

Define la estructura de las tablas:
- User: Información de usuarios
- ExpedienteDescargado: Historial de descargas
- Creditos: Sistema de créditos prepagados

Uso:
    from modulos.models import User, ExpedienteDescargado
    from modulos.database import db

    # Crear usuario
    usuario = User(email='test@example.com', nombre='Juan')
    usuario.establecer_password('contraseña123')
    db.session.add(usuario)
    db.session.commit()

    # Consultar
    usuario = User.query.filter_by(email='test@example.com').first()
"""

import os
import json
from datetime import datetime, timedelta
from werkzeug.security import generate_password_hash, check_password_hash
from cryptography.fernet import Fernet, InvalidToken
from flask_login import UserMixin
from modulos.database import db
import config


def _get_fernet():
    """Retorna instancia Fernet si ENCRYPTION_KEY está configurada.

    En producción, ENCRYPTION_KEY es requerida para cifrar sesiones de Mesa Virtual.
    Sin ella, las cookies se guardan en plaintext (riesgo de seguridad).
    """
    key = os.getenv('ENCRYPTION_KEY')
    if not key:
        if config.FLASK_ENV == 'production':
            raise RuntimeError(
                "CRITICAL: ENCRYPTION_KEY env var no configurada en producción. "
                "Las sesiones de Mesa Virtual no pueden ser cifradas. "
                "Configura ENCRYPTION_KEY en Render settings."
            )
        return None
    return Fernet(key.encode('utf-8'))


class User(UserMixin, db.Model):
    """Modelo de usuario de la aplicación."""

    __tablename__ = 'users'

    id = db.Column(db.Integer, primary_key=True)
    email = db.Column(db.String(120), unique=True, nullable=False, index=True)
    password_hash = db.Column(db.String(255), nullable=False)
    nombre = db.Column(db.String(255), nullable=True)

    # Plan: free, pro, premium (ver config.py)
    plan = db.Column(db.String(50), default='free', nullable=False)

    # Admin: puede descargar sin gastar créditos y otorgar créditos a otros
    is_admin = db.Column(db.Boolean, default=False, nullable=False)

    # Créditos disponibles (modelo prepagado)
    creditos_disponibles = db.Column(db.Integer, default=0, nullable=False)

    # Créditos usados este mes
    creditos_usados_mes = db.Column(db.Integer, default=0, nullable=False)

    # Fecha de reset de créditos mensuales
    fecha_reset_creditos = db.Column(db.DateTime, default=datetime.utcnow)

    # Avisar por email cuando termine una descarga en curso (Mi cuenta).
    # NULL en filas viejas = se trata como False (agregada por migración ligera,
    # ver modulos/migraciones.py).
    notificar_email = db.Column(db.Boolean, default=False)

    # Mayor plan comprado alguna vez: individual, estudio, matricula (o NULL si
    # nunca compró). Gatea la actualización incremental (rutas/descargas.py).
    plan_max_comprado = db.Column(db.String(50), nullable=True)

    # Recibir mails promocionales (novedades, ofertas). NULL = recibe: las filas viejas
    # no se tocan; solo se pone False cuando la persona se da de baja
    # (rutas/promos.py). No afecta a los avisos de descarga ni de contraseña.
    recibir_promociones = db.Column(db.Boolean, nullable=True)

    # Constancia de aceptación de Términos y Política de Privacidad. NULL = cuenta
    # anterior a la publicación de los términos (no aceptó una versión concreta).
    terminos_version = db.Column(db.String(20), nullable=True)
    terminos_aceptados_en = db.Column(db.DateTime, nullable=True)
    terminos_aceptados_ip = db.Column(db.String(64), nullable=True)
    # Programa de referidos (modulos/referidos.py): quién lo recomendó (NULL si
    # nadie) y si su primera compra ya le dio el premio al que lo recomendó.
    referido_por_id = db.Column(db.Integer, nullable=True, index=True)
    referido_premiado = db.Column(db.Boolean, nullable=True)

    # Timestamps
    creado_en = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)
    actualizado_en = db.Column(db.DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)

    # Relaciones
    expedientes = db.relationship('ExpedienteDescargado', backref='usuario', lazy=True, cascade='all, delete-orphan')
    compras = db.relationship('CompraCreditos', backref='usuario', lazy=True, cascade='all, delete-orphan')

    def __repr__(self):
        return f'<User {self.email}>'

    def establecer_password(self, password):
        """Hashea y guarda la contraseña."""
        self.password_hash = generate_password_hash(password, method='pbkdf2:sha256')

    def verificar_password(self, password):
        """Verifica que la contraseña sea correcta."""
        return check_password_hash(self.password_hash, password)

    def tiene_creditos(self, cantidad=1):
        """Verifica si el usuario tiene suficientes créditos."""
        return self.creditos_disponibles >= cantidad

    def registrar_uso_credito(self, cantidad=1):
        """
        Descuenta créditos por una descarga (completa o actualización
        incremental) y lleva la cuenta de uso mensual, reseteando
        creditos_usados_mes la primera vez que se usa un crédito en un mes
        distinto al de fecha_reset_creditos.

        Reemplaza el patrón anterior (`creditos_disponibles -= 1` +
        `creditos_usados_mes += 1` sin resetear nunca en rutas/descargas.py),
        que dejaba creditos_usados_mes creciendo indefinidamente en vez de
        reflejar sólo el mes en curso.
        """
        ahora = datetime.utcnow()
        referencia = self.fecha_reset_creditos or self.creado_en or ahora
        if (ahora.year, ahora.month) != (referencia.year, referencia.month):
            self.creditos_usados_mes = 0
            self.fecha_reset_creditos = ahora
        self.creditos_disponibles -= cantidad
        self.creditos_usados_mes += cantidad

    def obtener_info(self):
        """Retorna dict con info del usuario (para JSON)."""
        return {
            'id': self.id,
            'email': self.email,
            'nombre': self.nombre,
            'plan': self.plan,
            'creditos_disponibles': self.creditos_disponibles,
            'creditos_usados_mes': self.creditos_usados_mes,
            'creado_en': self.creado_en.isoformat()
        }


class ExpedienteDescargado(db.Model):
    """Modelo de expediente descargado (historial de usuario)."""

    __tablename__ = 'expedientes_descargados'

    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey('users.id'), nullable=False, index=True)

    # Información del expediente
    numero = db.Column(db.String(50), nullable=False)
    caratula = db.Column(db.String(500), nullable=True)
    tribunal = db.Column(db.String(255), nullable=True)

    # Rutas del archivo (descarga directa al PC, no almacenar en servidor)
    pdf_ruta_temporal = db.Column(db.String(500), nullable=True)  # Solo para tracking

    # Estado de la descarga
    estado = db.Column(db.String(50), default='pending', nullable=False)  # pending, processing, completed, failed
    porcentaje = db.Column(db.Integer, default=0)  # 0-100%

    # Si falló
    error_msg = db.Column(db.Text, nullable=True)

    # Key del PDF en el storage (R2 o local, ver modulos/storage.py). NULL si
    # nunca se subió o si ya se purgó por retención (config.RETENCION_PDF_DIAS).
    storage_key = db.Column(db.String(500), nullable=True)

    # Metadatos para la actualización incremental (lote 5): total de filas de
    # movimientos y de archivos descargados al momento de esta descarga, y
    # huella de las primeras filas (JSON) para detectar si el expediente
    # cambió de forma no incremental antes de la próxima actualización.
    total_filas = db.Column(db.Integer, nullable=True)
    total_archivos = db.Column(db.Integer, nullable=True)
    huellas_json = db.Column(db.Text, nullable=True)

    # href `/expedientes/<id>` de Mesa Virtual, si se pudo capturar: permite
    # reubicar el mismo expediente cuando el número no es único.
    mv_expediente_href = db.Column(db.String(300), nullable=True)

    # True si este registro es el resultado de una actualización incremental
    # (no una descarga completa).
    es_actualizacion = db.Column(db.Boolean, default=False)

    # True si la actualización no pudo incluir todos los movimientos nuevos
    # (se detectaron movimientos intercalados por debajo del ancla de huellas).
    parcial = db.Column(db.Boolean, default=False)

    # Fecha de inicio si es una descarga parcial "desde una fecha"
    # (EstrategiaDesdeFecha); NULL en una descarga completa. Un registro con
    # fecha no sirve de base para actualización incremental ni reemplaza al
    # PDF completo guardado.
    desde_fecha = db.Column(db.Date, nullable=True)

    # id del ExpedienteDescargado completo/actualización anterior desde el que
    # se generó este (para reconstruir la cadena de actualizaciones).
    actualizado_desde_id = db.Column(db.Integer, nullable=True)

    # Último momento en que se sirvió el PDF de este registro (descarga
    # directa o como base de una actualización). Usado para la purga de
    # storage por antigüedad (config.RETENCION_PDF_DIAS).
    ultimo_acceso_en = db.Column(db.DateTime, nullable=True)

    # Timestamps
    creado_en = db.Column(db.DateTime, default=datetime.utcnow, nullable=False, index=True)
    completado_en = db.Column(db.DateTime, nullable=True)

    def __repr__(self):
        return f'<ExpedienteDescargado {self.numero} - {self.estado}>'

    @property
    def pdf_disponible(self):
        """
        True si hay de dónde servir el PDF ahora mismo: en storage
        persistente (R2 o local, sobrevive al TTL de output/) o todavía en
        el caché local. Usado por las plantillas para no ofrecer un botón
        "Descargar PDF" que termine en 404.
        """
        if self.storage_key:
            return True
        return bool(self.pdf_ruta_temporal and os.path.exists(self.pdf_ruta_temporal))

    def obtener_info(self):
        """Retorna dict con info del expediente (para JSON)."""
        return {
            'id': self.id,
            'numero': self.numero,
            'caratula': self.caratula,
            'tribunal': self.tribunal,
            'estado': self.estado,
            'porcentaje': self.porcentaje,
            'error': self.error_msg,
            'creado_en': self.creado_en.isoformat(),
            'completado_en': self.completado_en.isoformat() if self.completado_en else None
        }


class SesionUsuarioMV(db.Model):
    """
    Sesión de Mesa Virtual por usuario.

    Cada usuario tiene su propia cuenta de Mesa Virtual.
    Cuando hace login en la app (con su usuario+contraseña+2FA de MV),
    guardamos las cookies aquí para reutilizarlas mientras duren.

    Cuando expiran (horas después), el usuario hace login de nuevo.
    La contraseña NUNCA se guarda — solo las cookies de sesión.
    """

    __tablename__ = 'sesion_usuario_mv'

    id = db.Column(db.Integer, primary_key=True)
    # Relación 1:1 con el usuario de la app
    user_id = db.Column(db.Integer, db.ForeignKey('users.id'), unique=True, nullable=False, index=True)
    # Cookies de sesión de Mesa Virtual + Keycloak (JSON)
    cookies_json = db.Column(db.Text, nullable=False)
    # Cuándo se guardaron (para detectar expiración)
    actualizado_en = db.Column(db.DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)
    # Usuario de Mesa Virtual (para mostrarlo en la UI, no es sensible)
    mv_usuario = db.Column(db.String(255), nullable=True)

    def set_cookies(self, cookies_dict: dict):
        """Serializa y cifra las cookies antes de guardar."""
        plaintext = json.dumps(cookies_dict).encode('utf-8')
        f = _get_fernet()
        if f:
            self.cookies_json = f.encrypt(plaintext).decode('utf-8')
        else:
            self.cookies_json = plaintext.decode('utf-8')

    def get_cookies(self) -> dict:
        """Descifra y deserializa las cookies."""
        f = _get_fernet()
        raw = self.cookies_json.encode('utf-8')
        if f:
            try:
                plaintext = f.decrypt(raw)
            except InvalidToken:
                # Fila vieja guardada en texto plano (antes de activar el cifrado):
                # se acepta para no romper sesiones; se cifra al próximo guardado
                # o con scripts/encrypt_existing_cookies.py
                try:
                    return json.loads(raw)
                except ValueError:
                    raise ValueError("Descifrado de cookies falló — ENCRYPTION_KEY puede haber cambiado")
        else:
            plaintext = raw
        return json.loads(plaintext)

    def __repr__(self):
        return f'<SesionUsuarioMV user_id={self.user_id} actualizado={self.actualizado_en}>'


class TokenResetPassword(db.Model):
    """Token de un solo uso para recuperar contraseña vía email."""

    __tablename__ = 'tokens_reset_password'

    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey('users.id'), nullable=False, index=True)
    token = db.Column(db.String(100), unique=True, nullable=False, index=True)
    creado_en = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)
    expira_en = db.Column(db.DateTime, nullable=False)
    usado = db.Column(db.Boolean, default=False, nullable=False)

    def es_valido(self):
        return not self.usado and datetime.utcnow() < self.expira_en

    def __repr__(self):
        return f'<TokenResetPassword user_id={self.user_id} usado={self.usado}>'


class MensajeContacto(db.Model):
    """Mensaje de contacto/soporte enviado por un usuario."""

    __tablename__ = 'mensajes_contacto'

    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey('users.id'), nullable=True, index=True)

    nombre = db.Column(db.String(255), nullable=False)
    email = db.Column(db.String(120), nullable=False)
    asunto = db.Column(db.String(100), nullable=False)
    mensaje = db.Column(db.Text, nullable=False)

    leido = db.Column(db.Boolean, default=False, nullable=False)

    creado_en = db.Column(db.DateTime, default=datetime.utcnow, nullable=False, index=True)

    def __repr__(self):
        return f'<MensajeContacto {self.email} - {self.asunto}>'


class CompraCreditos(db.Model):
    """Modelo de compra de créditos (historial de pago con Stripe)."""

    __tablename__ = 'compras_creditos'

    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey('users.id'), nullable=False, index=True)

    # Información de Stripe
    stripe_payment_id = db.Column(db.String(255), unique=True, nullable=False, index=True)
    stripe_session_id = db.Column(db.String(255), unique=True, nullable=True)

    # Detalles de la compra
    creditos_comprados = db.Column(db.Integer, nullable=False)
    monto_pagado = db.Column(db.Float, nullable=False)  # En USD/ARS
    plan = db.Column(db.String(50), nullable=False)  # free, pro, premium

    # Estado
    estado = db.Column(db.String(50), default='pending', nullable=False)  # pending, completed, failed

    # Timestamps
    creado_en = db.Column(db.DateTime, default=datetime.utcnow, nullable=False, index=True)
    completado_en = db.Column(db.DateTime, nullable=True)

    def __repr__(self):
        return f'<CompraCreditos {self.stripe_payment_id} - {self.estado}>'

    def obtener_info(self):
        """Retorna dict con info de la compra (para JSON)."""
        return {
            'id': self.id,
            'creditos_comprados': self.creditos_comprados,
            'monto_pagado': self.monto_pagado,
            'plan': self.plan,
            'estado': self.estado,
            'creado_en': self.creado_en.isoformat(),
            'completado_en': self.completado_en.isoformat() if self.completado_en else None
        }


class EventoUso(db.Model):
    """
    Evento de uso para las estadísticas del panel admin (/admin/estadisticas).

    Guarda solo lo mínimo: qué pasó ('visita' o 'plazo_calculado'), en qué
    sección, cuándo y, si había sesión, el usuario. No guarda IP ni el
    contenido de lo que el usuario calculó.
    """

    __tablename__ = 'eventos_uso'

    id = db.Column(db.Integer, primary_key=True)
    tipo = db.Column(db.String(30), nullable=False, index=True)
    ruta = db.Column(db.String(60), nullable=True)
    # Sin FK a propósito (como referido_por_id): borrar un usuario no debe fallar por esto
    user_id = db.Column(db.Integer, nullable=True, index=True)
    creado_en = db.Column(db.DateTime, default=datetime.utcnow, nullable=False, index=True)

    def __repr__(self):
        return f'<EventoUso {self.tipo} {self.ruta}>'


def registrar_evento(tipo, ruta=None):
    """
    Anota un evento de uso. Nunca levanta excepciones: si falla el guardado,
    se deja un aviso en el log y la página sigue funcionando normalmente.

    Usa una conexión propia (db.engine), NO db.session: así no hace commit ni
    rollback de la sesión del pedido en curso ni recarga los objetos que la
    vista ya leyó, y no se cruza con las descargas que corren en otros hilos.
    """
    import logging
    try:
        from flask_login import current_user
        user_id = current_user.id if current_user and current_user.is_authenticated else None
        with db.engine.begin() as conn:
            conn.execute(EventoUso.__table__.insert().values(
                tipo=tipo, ruta=ruta, user_id=user_id, creado_en=datetime.utcnow()))
    except Exception as e:
        logging.getLogger(__name__).warning(f"No se pudo registrar el evento {tipo}/{ruta}: {e}")


class PlazoGuardado(db.Model):
    """
    Plazo que una persona guardó desde el contador para que Foja le avise por mail
    (rutas/plazos.py, modulos/plazos/avisos.py).

    Guarda lo mínimo: el nombre que le puso (opcional, puede contener un número de
    expediente), el vencimiento ya calculado y los datos para recalcular el "próximo
    día hábil" (localidad y fuero). Los avisos ya enviados quedan marcados para no repetirlos.
    Se borra solo 30 días después de vencido y al dar de baja la cuenta.
    """

    __tablename__ = 'plazos_guardados'

    id = db.Column(db.Integer, primary_key=True)
    # Sin FK a propósito (como EventoUso): la baja de cuenta los borra explícitamente
    user_id = db.Column(db.Integer, nullable=False, index=True)
    nombre = db.Column(db.String(200), nullable=True)
    vencimiento = db.Column(db.Date, nullable=False, index=True)
    gracia_hora = db.Column(db.String(5), nullable=True)   # '09:00' si hay hora de gracia
    localidad = db.Column(db.String(120), nullable=True)
    fuero = db.Column(db.String(30), nullable=True)
    aviso_vispera = db.Column(db.Boolean, default=False, nullable=False)   # "el próximo día hábil vence"
    aviso_dia = db.Column(db.Boolean, default=False, nullable=False)       # "hoy vence"
    creado_en = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)

    def __repr__(self):
        return f'<PlazoGuardado {self.id} user={self.user_id} vence={self.vencimiento}>'


# ════════════════════════════════════════════════════════════════════════════
#  MODELOS DE JURISPRUDENCIA (STJER)
# ════════════════════════════════════════════════════════════════════════════


class GmailOAuthToken(db.Model):
    """
    Credenciales OAuth2 de Gmail para descarga de adjuntos.
    Token JSON cifrado con Fernet (como en SesionUsuarioMV).
    Solo debe existir UN registro (la cuenta del sistema).
    """
    __tablename__ = 'gmail_oauth_tokens'

    id = db.Column(db.Integer, primary_key=True)
    gmail_account = db.Column(db.String(120), unique=True, nullable=False, index=True)
    token_json = db.Column(db.Text, nullable=False)
    ultima_descarga = db.Column(db.DateTime, nullable=True)
    emails_procesados = db.Column(db.Integer, default=0, nullable=False)
    creado_en = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)
    actualizado_en = db.Column(
        db.DateTime,
        default=datetime.utcnow,
        onupdate=datetime.utcnow
    )

    def set_token(self, token_dict: dict):
        """Cifra y almacena un token dict."""
        plaintext = json.dumps(token_dict).encode('utf-8')
        f = _get_fernet()
        if f:
            self.token_json = f.encrypt(plaintext).decode('utf-8')
        else:
            self.token_json = plaintext.decode('utf-8')

    def get_token(self) -> dict:
        """Descifra y retorna el token como dict."""
        f = _get_fernet()
        raw = self.token_json.encode('utf-8')
        try:
            if f:
                plaintext = f.decrypt(raw)
            else:
                plaintext = raw
            return json.loads(plaintext)
        except (InvalidToken, json.JSONDecodeError):
            return {}


class EmailFallo(db.Model):
    """
    Registro de un email procesado desde Gmail.
    Evita reprocessar el mismo email en ejecuciones futuras.
    """
    __tablename__ = 'emails_fallo'

    id = db.Column(db.Integer, primary_key=True)
    gmail_message_id = db.Column(
        db.String(100),
        unique=True,
        nullable=False,
        index=True
    )
    remitente = db.Column(db.String(120), nullable=False)
    asunto = db.Column(db.String(500), nullable=True)
    fecha_email = db.Column(db.DateTime, nullable=True)
    procesado_en = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)
    adjuntos_count = db.Column(db.Integer, default=0)

    fallos = db.relationship('Fallo', backref='email_origen', lazy=True)


class Fallo(db.Model):
    """
    Representa un fallo/sentencia individual (adjunto PDF de un email).
    """
    __tablename__ = 'fallos'

    id = db.Column(db.Integer, primary_key=True)
    email_id = db.Column(
        db.Integer,
        db.ForeignKey('emails_fallo.id'),
        nullable=True,
        index=True
    )

    nombre_archivo = db.Column(db.String(500), nullable=False)
    ruta_pdf = db.Column(db.String(1000), nullable=True)
    tamano_bytes = db.Column(db.Integer, nullable=True)

    fecha_fallo = db.Column(db.Date, nullable=True)
    tribunal = db.Column(db.String(255), nullable=True)
    materia = db.Column(db.String(255), nullable=True)

    estado_extraccion = db.Column(
        db.String(50),
        default='pendiente',
        nullable=False,
        index=True
    )
    error_extraccion = db.Column(db.Text, nullable=True)

    creado_en = db.Column(db.DateTime, default=datetime.utcnow, nullable=False, index=True)

    texto = db.relationship(
        'FalloTexto',
        backref='fallo',
        uselist=False,
        cascade='all, delete-orphan'
    )

    def obtener_info(self):
        """Retorna dict con info básica del fallo."""
        return {
            'id': self.id,
            'nombre_archivo': self.nombre_archivo,
            'fecha_fallo': self.fecha_fallo.isoformat() if self.fecha_fallo else None,
            'tribunal': self.tribunal,
            'materia': self.materia,
            'estado_extraccion': self.estado_extraccion,
            'tiene_texto': self.texto is not None,
        }


class FalloTexto(db.Model):
    """
    Texto extraído de un Fallo. Separado en tabla propia para:
    - Evitar cargar texto completo en consultas de listado
    - Facilitar adición de índices FTS en PostgreSQL
    """
    __tablename__ = 'fallos_texto'

    id = db.Column(db.Integer, primary_key=True)
    fallo_id = db.Column(
        db.Integer,
        db.ForeignKey('fallos.id'),
        unique=True,
        nullable=False,
        index=True
    )

    contenido_texto = db.Column(db.Text, nullable=True)
    sumarios_json = db.Column(db.Text, nullable=True)
    voces_tesauro_json = db.Column(db.Text, nullable=True)

    longitud_texto = db.Column(db.Integer, default=0)
    cantidad_sumarios = db.Column(db.Integer, default=0)

    actualizado_en = db.Column(
        db.DateTime,
        default=datetime.utcnow,
        onupdate=datetime.utcnow
    )

    def get_sumarios(self) -> list:
        """Retorna lista de sumarios (strings)."""
        if not self.sumarios_json:
            return []
        try:
            return json.loads(self.sumarios_json)
        except json.JSONDecodeError:
            return []

    def set_sumarios(self, sumarios: list):
        """Almacena lista de sumarios como JSON."""
        self.sumarios_json = json.dumps(sumarios, ensure_ascii=False)
        self.cantidad_sumarios = len(sumarios)

    def get_voces_tesauro(self) -> list:
        """Retorna lista de voces del tesauro (strings)."""
        if not self.voces_tesauro_json:
            return []
        try:
            return json.loads(self.voces_tesauro_json)
        except json.JSONDecodeError:
            return []

    def set_voces_tesauro(self, voces: list):
        """Almacena lista de voces como JSON."""
        self.voces_tesauro_json = json.dumps(voces, ensure_ascii=False)


# ═══════════════════════════════════════════════════════════════════════════
#  CALENDARIO JUDICIAL (contador de plazos)
# ═══════════════════════════════════════════════════════════════════════════

class DiaInhabil(db.Model):
    """
    Un día (o rango) que afecta el cómputo de plazos y no se puede calcular
    por regla: puentes ("día no laborable"), feria de julio, inhábiles
    declarados por acuerdo, santos patronos de cada localidad, etc.
    Los feriados "de regla" (Pascua, fijos, rotación) viven en
    modulos/plazos/reglas.py y no se guardan acá.

    fuente: 'scraper' (lo cargó solo el sincronizador desde jusentrerios.gov.ar),
            'manual' (lo cargó/corrigió el admin; el sincronizador no lo pisa).
    descuenta=False: solo se muestra como aviso (inhábil de un organismo puntual).
    """

    __tablename__ = 'dias_inhabiles'

    id = db.Column(db.Integer, primary_key=True)
    fecha_desde = db.Column(db.Date, nullable=False, index=True)
    fecha_hasta = db.Column(db.Date, nullable=False)
    tipo = db.Column(db.String(30), nullable=False)
    motivo = db.Column(db.String(500), nullable=False)
    alcance = db.Column(db.String(20), nullable=False, default='provincia')
    departamento = db.Column(db.String(60), nullable=True)
    localidad = db.Column(db.String(80), nullable=True)
    fuero = db.Column(db.String(20), nullable=True)
    descuenta = db.Column(db.Boolean, nullable=False, default=True)
    fuente = db.Column(db.String(20), nullable=False, default='scraper')
    # Identifica de dónde salió (ej. 'pagina:2026', 'rss:<url>'): permite que
    # el sincronizador reemplace lo suyo sin tocar lo manual.
    origen = db.Column(db.String(300), nullable=True, index=True)
    fuente_url = db.Column(db.String(500), nullable=True)
    activo = db.Column(db.Boolean, nullable=False, default=True)
    creado_en = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)

    def a_entrada(self):
        from modulos.plazos.reglas import Entrada
        return Entrada(
            desde=self.fecha_desde, hasta=self.fecha_hasta, tipo=self.tipo,
            motivo=self.motivo, alcance=self.alcance or 'provincia',
            departamento=self.departamento, localidad=self.localidad,
            fuero=self.fuero, descuenta=bool(self.descuenta),
            fuente=self.fuente, fuente_url=self.fuente_url,
        )


class CalendarioSyncLog(db.Model):
    """Registro de cada sincronización con el sitio del STJER (visible para el admin)."""

    __tablename__ = 'calendario_sync_log'

    id = db.Column(db.Integer, primary_key=True)
    fecha = db.Column(db.DateTime, default=datetime.utcnow, nullable=False, index=True)
    fuente = db.Column(db.String(20), nullable=False)       # 'pagina' | 'rss'
    resultado = db.Column(db.String(20), nullable=False)    # 'ok' | 'sin_cambios' | 'error' | 'rechazado'
    filas = db.Column(db.Integer, default=0)
    agregados = db.Column(db.Integer, default=0)
    quitados = db.Column(db.Integer, default=0)
    detalle = db.Column(db.Text, nullable=True)
