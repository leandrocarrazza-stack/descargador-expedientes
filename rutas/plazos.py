# rutas/plazos.py
"""
Contador de plazos judiciales (Poder Judicial de Entre Ríos).

- GET  /plazos/              → pantalla de la calculadora
- POST /plazos/api/calcular  → cálculo (JSON). Se hace en el servidor para
                               que el calendario (feriados, inhábiles, ferias)
                               viva en un solo lugar.

Acceso: público, sin login ni crédito. El contador es el gancho de Foja: la
gente lo usa sin registrarse y, desde ahí, se la invita a crear una cuenta.
"""

import logging
from datetime import date, datetime

from flask import Blueprint, render_template, request, jsonify
from flask_login import current_user

import config
from modulos.auth import ip_cliente
from modulos.extensions import limiter
from modulos.models import registrar_evento
from modulos.plazos.calculo import (calcular, ErrorPlazo, TIPOS_NOTIFICACION, MODOS,
                                    fecha_larga, hoy_argentina)
from modulos.plazos.calendario import cargar_calendario, FUEROS
from modulos.plazos.evento import datos_calendario
from modulos.plazos.localidades import DEPARTAMENTOS, localidad_oficial

logger = logging.getLogger(__name__)

plazos_bp = Blueprint('plazos', __name__, url_prefix='/plazos')


MAX_BODY = 8 * 1024   # la API solo recibe unos pocos campos cortos


def _estado_sincronizacion():
    """(fecha de la última lectura de la página oficial, ¿salió bien?). Si no se pudo leer,
    la persona no debe creer que el calendario está al día."""
    from datetime import timedelta
    from modulos.models import CalendarioSyncLog
    ultima = (CalendarioSyncLog.query.filter_by(fuente='pagina')
              .order_by(CalendarioSyncLog.fecha.desc()).first())
    if not ultima:
        return None, True
    return ultima.fecha - timedelta(hours=3), ultima.resultado in ('ok', 'sin_cambios')   # hora de Argentina


@plazos_bp.route('/', methods=['GET'])
def calculadora():
    """Pantalla de la calculadora (pública)."""
    registrar_evento('visita', 'plazos')   # estadísticas de uso
    sync_fecha, sync_ok = _estado_sincronizacion()
    return render_template(
        'plazos.html',
        url_canonica=f'{config.BASE_URL.rstrip("/")}/plazos/',
        departamentos=DEPARTAMENTOS,
        fueros=FUEROS,
        tipos_notificacion=TIPOS_NOTIFICACION,
        modos=MODOS,
        sync_fecha=sync_fecha,
        sync_ok=sync_ok,
    )


@plazos_bp.route('/feriados/', methods=['GET'])
def feriados():
    """
    Página pública con los feriados, inhábiles y ferias judiciales de Entre Ríos de un año.
    Es la que más búsquedas orgánicas puede traer ("feriados judiciales Entre Ríos 2027") y se
    arma sola con el mismo calendario del contador, así que se mantiene al día sin trabajo extra.
    """
    registrar_evento('visita', 'feriados')   # estadísticas de uso
    hoy = hoy_argentina()
    anio = request.args.get('anio', type=int)
    if anio not in (hoy.year - 1, hoy.year, hoy.year + 1):
        anio = hoy.year
    periodos = []
    for p in cargar_calendario().periodos_provinciales(anio):
        texto = (fecha_larga(p['desde']) if p['desde'] == p['hasta']
                 else f"{fecha_larga(p['desde'])} al {fecha_larga(p['hasta'])}")
        periodos.append({'texto': texto, 'motivo': p['motivo'], 'pasado': p['hasta'] < hoy})
    sync_fecha, sync_ok = _estado_sincronizacion()
    return render_template(
        'plazos_feriados.html',
        anio=anio, anios=(hoy.year - 1, hoy.year, hoy.year + 1), periodos=periodos,
        url_canonica=f'{config.BASE_URL.rstrip("/")}/plazos/feriados/' + ('' if anio == hoy.year else f'?anio={anio}'),
        sync_fecha=sync_fecha, sync_ok=sync_ok,
    )


def _entero(valor):
    """Entero estricto: acepta int o texto de dígitos; rechaza bool, float, listas, etc."""
    if isinstance(valor, bool):
        return None
    if isinstance(valor, int):
        return valor
    if isinstance(valor, str) and valor.strip().isdigit() and len(valor.strip()) <= 6:
        return int(valor.strip())
    return None


def _texto(valor, default=''):
    """Texto o `default`; None si el valor no es un string (listas, objetos, números)."""
    if valor is None:
        return default
    return valor if isinstance(valor, str) else None


def _clave_usuario():
    # Con sesión: límite por usuario. Sin sesión: por IP del cliente. Detrás del proxy de Render
    # remote_addr es la del proxy (todos compartirían el límite), así que se lee X-Forwarded-For.
    if current_user.is_authenticated:
        return f'plazos:{current_user.get_id()}'
    return f'plazos-ip:{ip_cliente(request)}'


def _clave_global():
    return 'plazos-anonimos'


@plazos_bp.route('/api/calcular', methods=['POST'])
@limiter.limit("60 per minute", key_func=_clave_usuario)
# Tope para todas las visitas anónimas juntas: si alguien falsea la IP para saltarse el límite
# de arriba, igual no puede saturar el servidor ni quitarle hilos y CPU a las descargas.
# 300 por minuto (5 por segundo) es muchísimo más de lo que usa la gente real.
@limiter.limit("300 per minute", key_func=_clave_global, exempt_when=lambda: current_user.is_authenticated)
def api_calcular():
    """
    Body JSON:
        { "tipo_notificacion": "cedula|sne|sne_urgente", "fecha": "2026-10-05",
          "dias": 10, "modo": "habiles|corridos", "localidad": "Paraná"|"",
          "fuero": "civil|laboral|..."|"", "nombre": "opcional (para el evento de calendario)" }
    """
    request.max_content_length = MAX_BODY   # Werkzeug responde 413 si el cuerpo es más grande
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify({'exito': False, 'mensaje': 'Solicitud inválida'}), 400

    fecha_txt = _texto(data.get('fecha'))
    try:
        fecha = datetime.strptime(fecha_txt or '', '%Y-%m-%d').date()
    except ValueError:
        return jsonify({'exito': False, 'mensaje': 'Fecha inválida'}), 400
    if not (date(2015, 1, 1) <= fecha <= date(2100, 12, 31)):
        return jsonify({'exito': False, 'mensaje': 'La fecha está fuera del rango admitido'}), 400

    dias = _entero(data.get('dias'))
    if dias is None:
        return jsonify({'exito': False, 'mensaje': 'La cantidad de días debe ser un número entero'}), 400

    localidad_txt = _texto(data.get('localidad'))
    fuero = _texto(data.get('fuero')) or None
    tipo = _texto(data.get('tipo_notificacion'), 'cedula')
    modo = _texto(data.get('modo'), 'habiles')
    nombre = _texto(data.get('nombre'))
    if None in (localidad_txt, tipo, modo, nombre) or (fuero is None and data.get('fuero')):
        return jsonify({'exito': False, 'mensaje': 'Solicitud inválida'}), 400

    localidad = None
    if localidad_txt:
        localidad = localidad_oficial(localidad_txt)
        if not localidad:
            return jsonify({'exito': False, 'mensaje': 'Localidad desconocida'}), 400
    if fuero and fuero not in FUEROS:
        return jsonify({'exito': False, 'mensaje': 'Fuero inválido'}), 400

    try:
        resultado = calcular(
            cargar_calendario(),
            tipo_notificacion=tipo, fecha=fecha, dias=dias, modo=modo,
            localidad=localidad, fuero=fuero, hora_apertura=config.PLAZOS_HORA_APERTURA,
        )
    except ErrorPlazo as e:
        return jsonify({'exito': False, 'mensaje': str(e)}), 400

    registrar_evento('plazo_calculado', 'plazos')   # estadísticas de uso

    # Evento para el calendario personal (Google Calendar / archivo .ics)
    datos = datos_calendario(
        resultado, nombre=nombre[:200], localidad=localidad,
        fuero_texto=FUEROS.get(fuero), url_app=f'{config.BASE_URL.rstrip("/")}/plazos/')
    return jsonify({'exito': True, 'resultado': resultado.a_dict(), 'calendario': datos})
