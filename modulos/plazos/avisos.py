# modulos/plazos/avisos.py
"""
Avisos por mail de los plazos guardados (versión mínima).

Para cada plazo que una persona guardó desde el contador se mandan, como máximo, dos mails:

  - "vispera": el día hábil anterior al vencimiento ("tu plazo vence el próximo día hábil").
    Se cuenta en días hábiles y no en días corridos: si el plazo vence un lunes, el aviso sale
    el viernes (o el último día hábil antes), no el domingo.
  - "dia": la mañana del vencimiento.

Cada aviso queda marcado en la fila (aviso_vispera / aviso_dia), así un reinicio del servidor
o una corrida repetida nunca manda el mismo mail dos veces. Si el envío falla, no se marca y
se reintenta en la próxima pasada (cada 30 minutos).

No se avisa un plazo que se guardó hoy mismo: la persona acaba de ver el resultado.
Los plazos se borran solos 30 días después de vencer.

El hilo se arranca desde servidor.py (iniciar_avisos_periodicos), igual que la sincronización
del calendario. Render corre un solo worker de gunicorn, así que no se duplica.
"""

import logging
import threading
import time
from datetime import datetime, timedelta
from html import escape

from flask_mail import Message
from sqlalchemy import or_

import config
from modulos.database import db
from modulos.emails import _url_absoluta
from modulos.extensions import mail
from modulos.models import PlazoGuardado, User
from modulos.plazos.calculo import fecha_larga, hoy_argentina
from modulos.plazos.calendario import cargar_calendario

logger = logging.getLogger(__name__)

RETENCION_DIAS = 30   # cuántos días después de vencido se conserva un plazo
VENTANA_DIAS = 21     # el "próximo día hábil" puede estar lejos (feria de julio, Semana Santa)


def _texto_aviso(plazo, cuando):
    """(asunto, titular) según el tipo de aviso."""
    nombre = (plazo.nombre or '').strip()
    if cuando == 'dia':
        titular = 'Hoy vence tu plazo'
        asunto = f'Hoy vence tu plazo: {nombre}' if nombre else 'Hoy vence tu plazo'
    else:
        titular = 'Tu plazo vence el próximo día hábil'
        asunto = f'Mañana vence tu plazo: {nombre}' if nombre else 'Mañana vence tu plazo'
    return f'{asunto} · Foja', titular


def construir_mensaje(user, plazo, cuando):
    """Arma el mail (flask_mail.Message) de un aviso. No lo envía."""
    asunto, titular = _texto_aviso(plazo, cuando)
    nombre = (plazo.nombre or '').strip()
    vence = fecha_larga(plazo.vencimiento)
    mis_plazos = _url_absoluta('plazos.mis_plazos')
    descargar = _url_absoluta('descargas.descargar_expediente_sync')
    gracia = (f'Con la hora de gracia, el escrito puede presentarse hasta las {plazo.gracia_hora} hs '
              f'del día hábil siguiente.' if plazo.gracia_hora else '')
    nombre_html = f'<p style="font-size:16px;margin:0 0 6px 0;"><strong>{escape(nombre)}</strong></p>' if nombre else ''
    gracia_html = f'<p style="color:#555;">{escape(gracia)}</p>' if gracia else ''
    html = f"""
    <p>Hola,</p>
    <p style="font-size:18px;margin:0 0 10px 0;"><strong>{titular}</strong></p>
    {nombre_html}
    <p style="font-size:16px;margin:0 0 6px 0;">Vence el <strong>{escape(vence)}</strong>.</p>
    {gracia_html}
    <p><a href="{mis_plazos}" style="background:#b8860b;color:#fff;padding:10px 20px;border-radius:6px;text-decoration:none;">
       Ver mis plazos
    </a></p>
    <p>¿Necesitás el expediente completo para contestar? <a href="{descargar}" style="color:#b8860b;">Descargalo en un único PDF</a>.</p>
    <p style="color:#777;font-size:12px;">Herramienta orientativa: verificá siempre el vencimiento en el expediente.
       Para dejar de recibir avisos de este plazo, quitalo desde <a href="{mis_plazos}" style="color:#777;">Mis plazos</a>.</p>
    <p>El equipo de Foja</p>
    """
    texto = (f"{titular}\n{nombre + chr(10) if nombre else ''}Vence el {vence}.\n"
             f"{gracia + chr(10) if gracia else ''}\nMis plazos: {mis_plazos}\n"
             f"Descargar el expediente completo: {descargar}\n\n"
             "Herramienta orientativa: verificá siempre el vencimiento en el expediente.\n"
             f"Para dejar de recibir avisos de este plazo, quitalo desde Mis plazos: {mis_plazos}")
    return Message(subject=asunto, recipients=[user.email], html=html, body=texto)


def procesar_avisos(ahora_utc=None):
    """
    Manda los avisos que corresponden en este momento. Debe llamarse dentro de un app_context.
    Devuelve {'vispera': n, 'dia': n, 'fallidos': n, 'borrados': n, 'esperando': bool}.
    """
    ahora = ahora_utc or datetime.utcnow()
    resumen = {'vispera': 0, 'dia': 0, 'fallidos': 0, 'borrados': 0, 'esperando': False}
    if (ahora - timedelta(hours=3)).hour < config.PLAZOS_AVISOS_HORA:
        resumen['esperando'] = True   # todavía no es la hora de los avisos del día
        return resumen
    hoy = hoy_argentina(ahora)

    resumen['borrados'] = PlazoGuardado.query.filter(
        PlazoGuardado.vencimiento < hoy - timedelta(days=RETENCION_DIAS)).delete(synchronize_session=False)
    db.session.commit()

    candidatos = (PlazoGuardado.query
                  .filter(PlazoGuardado.vencimiento >= hoy, PlazoGuardado.vencimiento <= hoy + timedelta(days=VENTANA_DIAS))
                  .filter(or_(PlazoGuardado.aviso_dia.is_(False), PlazoGuardado.aviso_vispera.is_(False)))
                  .order_by(PlazoGuardado.id).all())
    if not candidatos:
        return resumen
    calendario = cargar_calendario()

    for p in candidatos:
        if (p.creado_en - timedelta(hours=3)).date() == hoy:
            continue   # lo guardó hoy mismo: ya sabe cuándo vence
        if p.vencimiento == hoy:
            cuando = 'dia'
            if p.aviso_dia:
                continue
        elif not p.aviso_vispera and calendario.siguiente_habil(hoy, p.localidad, p.fuero) == p.vencimiento:
            cuando = 'vispera'
        else:
            continue
        user = db.session.get(User, p.user_id)
        if user is None or not user.email:
            db.session.delete(p)   # cuenta que ya no existe
            db.session.commit()
            continue
        try:
            mail.send(construir_mensaje(user, p, cuando))
        except Exception:
            db.session.rollback()
            resumen['fallidos'] += 1
            logger.warning(f'[AVISOS] No se pudo enviar el aviso {cuando} del plazo {p.id}', exc_info=True)
            continue
        if cuando == 'dia':
            p.aviso_dia = p.aviso_vispera = True   # avisado el día: ya no corresponde el de la víspera
        else:
            p.aviso_vispera = True
        db.session.commit()
        resumen[cuando] += 1
        logger.info(f'[AVISOS] Aviso {cuando} enviado (plazo {p.id}, user {p.user_id})')
    return resumen


def iniciar_avisos_periodicos(app, espera_inicial_seg=90, revisar_cada_seg=1800):
    """Hilo daemon que llama a procesar_avisos() cada 30 minutos (mismo patrón que la sincronización del calendario)."""
    def _loop():
        time.sleep(espera_inicial_seg)   # que la app termine de arrancar
        while True:
            try:
                with app.app_context():
                    r = procesar_avisos()
                    if r['vispera'] or r['dia'] or r['fallidos'] or r['borrados']:
                        logger.info(f'[AVISOS] {r}')
            except Exception:
                logger.exception('[AVISOS] Error en el hilo de avisos')
            time.sleep(revisar_cada_seg)

    threading.Thread(target=_loop, daemon=True, name='plazos-avisos').start()
