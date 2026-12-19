#!/usr/bin/env python3
"""
Tests de los plazos guardados con aviso por mail (Fase 3 mínima):
  - rutas/plazos.py: guardar, límite de la cuenta gratis, Mis plazos, quitar.
  - modulos/plazos/avisos.py: cuándo se manda cada aviso, que no se repita, mails que fallan.
`python tests/test_plazos_avisos.py` o `pytest tests/test_plazos_avisos.py`.
Los mails no salen de verdad: Flask-Mail en modo testing los guarda en memoria (mail.record_messages()).
"""

import sys
from datetime import date, datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))

import config
config.SQLALCHEMY_DATABASE_URI = 'sqlite:///:memory:'   # antes de importar servidor
config.MAIL_DEFAULT_SENDER = 'avisos@foja.test'          # en Render sale de las variables de entorno

from modulos.database import db
from modulos.extensions import limiter, mail
from modulos.models import EventoUso, PlazoGuardado, User
from servidor import crear_app

_fallos = []


def check(nombre, condicion, detalle=""):
    marca = "  OK  " if condicion else " FALLA"
    print(f"{marca} {nombre}" + (f" -> {detalle}" if detalle else ""))
    if not condicion:
        _fallos.append(nombre)
        if 'pytest' in sys.modules:
            raise AssertionError(nombre)


def _app():
    app = crear_app()
    app.config['TESTING'] = True
    app.config['WTF_CSRF_ENABLED'] = False
    # Flask-Mail decide "no enviar" al arrancar la app (cuando TESTING todavía no estaba activo):
    # se apaga el envío a mano para que ningún test intente conectarse a un servidor SMTP.
    app.extensions['mail'].suppress = True
    limiter.reset()
    return app


def _usuario(app, email, creditos=0, admin=False):
    with app.app_context():
        u = User(email=email, is_admin=admin, creditos_disponibles=creditos)
        u.establecer_password('x')
        db.session.add(u)
        db.session.commit()
        return u.id


def _login(client, user_id):
    with client.session_transaction() as sess:
        sess['_user_id'] = str(user_id)
        sess['_fresh'] = True


def _cuerpo(**cambios):
    """Cédula del lunes 3/3/2031, 5 días hábiles → vence el lunes 10/3/2031. Se usa una fecha lejana en
    el futuro porque el servidor no guarda plazos que ya vencieron."""
    base = {'tipo_notificacion': 'cedula', 'fecha': '2031-03-03', 'dias': 5, 'modo': 'habiles',
            'localidad': '', 'fuero': '', 'nombre': 'Contestación Exp. 14246'}
    base.update(cambios)
    return base


def _plazo(app, user_id, vence, nombre='Plazo de prueba', creado=None, **extra):
    with app.app_context():
        p = PlazoGuardado(user_id=user_id, nombre=nombre, vencimiento=vence,
                          creado_en=creado or datetime(2026, 10, 1, 12, 0), **extra)
        db.session.add(p)
        db.session.commit()
        return p.id


# ─────────────────────────── rutas ───────────────────────────

def test_guardar_requiere_sesion():
    client = _app().test_client()
    r = client.post('/plazos/api/guardar', json=_cuerpo())
    check("guardar sin sesión → redirige al login", r.status_code == 302 and '/auth/login' in r.location, r.status_code)
    r = client.get('/plazos/mis-plazos')
    check("Mis plazos sin sesión → redirige al login", r.status_code == 302 and '/auth/login' in r.location, r.status_code)


def test_calculadora_segun_sesion():
    app = _app()
    anonimo = app.test_client().get('/plazos/').get_data(as_text=True)
    check("sin sesión: invita a crear cuenta para recibir avisos",
          'Creá tu cuenta gratis' in anonimo and 'id="btn-guardar"' not in anonimo and 'desde=plazos_guardar' in anonimo)
    uid = _usuario(app, 'con@foja.com')
    c = app.test_client(); _login(c, uid)
    html = c.get('/plazos/').get_data(as_text=True)
    check("con sesión: botón para guardar y link a Mis plazos",
          'id="btn-guardar"' in html and '/plazos/mis-plazos' in html)


def test_guardar_y_limite_de_la_cuenta_gratis():
    app = _app()
    uid = _usuario(app, 'gratis@foja.com')
    c = app.test_client(); _login(c, uid)
    r = c.post('/plazos/api/guardar', json=_cuerpo())
    d = r.get_json()
    check("guarda un plazo", r.status_code == 200 and d['exito'] and d['activos'] == 1 and d['limite'] == 3 and not d['ya_estaba'], d)
    with app.app_context():
        p = PlazoGuardado.query.one()
        check("queda con el vencimiento calculado por el servidor, el nombre y el usuario",
              p.user_id == uid and p.nombre == 'Contestación Exp. 14246' and p.vencimiento == date(2031, 3, 10)
              and p.gracia_hora == '09:00', (p.vencimiento, p.gracia_hora))
        check("nace sin avisos enviados", not p.aviso_vispera and not p.aviso_dia)
        check("se registra el evento para las estadísticas", EventoUso.query.filter_by(tipo='plazo_guardado').count() == 1)

    r = c.post('/plazos/api/guardar', json=_cuerpo())
    check("el mismo plazo otra vez (doble clic) se reconoce", r.get_json().get('ya_estaba') is True)
    with app.app_context():
        check("sigue habiendo una sola fila", PlazoGuardado.query.count() == 1)

    c.post('/plazos/api/guardar', json=_cuerpo(nombre='Segundo'))
    c.post('/plazos/api/guardar', json=_cuerpo(nombre='Tercero'))
    r = c.post('/plazos/api/guardar', json=_cuerpo(nombre='Cuarto'))
    check("el 4.º plazo de una cuenta sin créditos → 403 con tipo limite_plazos",
          r.status_code == 403 and r.get_json()['tipo_error'] == 'limite_plazos' and r.get_json()['limite'] == 3, r.get_json())
    with app.app_context():
        check("no se guardó el cuarto", PlazoGuardado.query.filter_by(user_id=uid).count() == 3)


def test_cuenta_con_creditos_guarda_sin_limite():
    app = _app()
    uid = _usuario(app, 'paga@foja.com', creditos=1)
    c = app.test_client(); _login(c, uid)
    codigos = [c.post('/plazos/api/guardar', json=_cuerpo(nombre=f'Plazo {i}')).status_code for i in range(6)]
    check("con créditos guarda más de 3", codigos == [200] * 6, codigos)
    r = c.post('/plazos/api/guardar', json=_cuerpo(nombre='Otro'))
    check("y la respuesta no informa límite", r.get_json()['limite'] is None, r.get_json())


def test_guardar_valida():
    app = _app()
    uid = _usuario(app, 'val@foja.com')
    c = app.test_client(); _login(c, uid)
    r = c.post('/plazos/api/guardar', json=_cuerpo(fecha='2020-01-07'))
    check("un plazo que ya venció no se guarda", r.status_code == 400 and 'ya venció' in r.get_json()['mensaje'], r.get_json())
    for cambio in ({'fecha': 'no-es-fecha'}, {'dias': 0}, {'localidad': 'Atlantis'}, {'fuero': 'marciano'}):
        r = c.post('/plazos/api/guardar', json=_cuerpo(**cambio))
        check(f"pedido inválido {cambio} → 400", r.status_code == 400 and not r.get_json()['exito'], r.status_code)
    r = c.post('/plazos/api/guardar', json={**_cuerpo(), 'vencimiento': '2099-01-01'})
    with app.app_context():
        check("una fecha de vencimiento mandada por el navegador se ignora (se recalcula)",
              PlazoGuardado.query.one().vencimiento == date(2031, 3, 10))


def test_mis_plazos_y_quitar():
    app = _app()
    ana, beto = _usuario(app, 'ana@foja.com'), _usuario(app, 'beto@foja.com')
    hoy = (datetime.utcnow() - timedelta(hours=3)).date()
    _plazo(app, ana, hoy + timedelta(days=1), nombre='Mañana vence')
    _plazo(app, ana, hoy + timedelta(days=20), nombre='Más adelante')
    _plazo(app, ana, hoy - timedelta(days=3), nombre='Ya venció')
    id_beto = _plazo(app, beto, hoy + timedelta(days=5), nombre='Plazo de Beto')
    c = app.test_client(); _login(c, ana)
    html = c.get('/plazos/mis-plazos').get_data(as_text=True)
    check("lista los activos, ordenados por urgencia", html.index('Mañana vence') < html.index('Más adelante'))
    check("muestra cuánto falta", 'Vence mañana' in html and 'Vence en 20 días' in html)
    check("muestra los vencidos aparte", 'Vencidos recientemente' in html and 'Ya venció' in html and 'Venció hace 3 días' in html)
    check("no muestra los plazos de otra persona", 'Plazo de Beto' not in html)
    check("informa que 2 de 3 están ocupados", '2 de 3' in html)

    r = c.post(f'/plazos/mis-plazos/{id_beto}/eliminar')
    with app.app_context():
        check("no se puede quitar el plazo de otra persona", PlazoGuardado.query.get(id_beto) is not None and r.status_code == 302)
        mio = PlazoGuardado.query.filter_by(user_id=ana, nombre='Mañana vence').one().id
    r = c.post(f'/plazos/mis-plazos/{mio}/eliminar')
    with app.app_context():
        check("quita un plazo propio", r.status_code == 302 and PlazoGuardado.query.get(mio) is None)


def test_login_vuelve_al_contador_y_no_permite_redirigir_afuera():
    c = _app().test_client()
    def destino(next_):
        limiter.reset()   # el login tiene su propio límite de pedidos por minuto
        html = c.get('/auth/login', query_string={'next': next_} if next_ is not None else None).get_data(as_text=True)
        return html[html.index('window.location.href = ') + len('window.location.href = '):].split(';')[0].strip()
    check("sin next: sigue yendo a Descargar", destino(None) == '"/descargas/expediente"', destino(None))
    check("con next=/plazos/: vuelve al contador", destino('/plazos/') == '"\\/plazos\\/"' or destino('/plazos/') == '"/plazos/"', destino('/plazos/'))
    for malo in ('https://evil.com/x', '//evil.com', '/\\evil.com', 'javascript:alert(1)', '/auth/logout'):
        check(f"next={malo!r} se descarta", 'evil' not in destino(malo) and 'logout' not in destino(malo)
              and 'javascript' not in destino(malo) and 'descargas' in destino(malo), destino(malo))


def test_estadisticas_y_robots():
    app = _app()
    uid = _usuario(app, 'est@foja.com')
    c = app.test_client(); _login(c, uid)
    c.post('/plazos/api/guardar', json=_cuerpo())
    from modulos.estadisticas import calcular_estadisticas
    with app.app_context():
        check("las estadísticas cuentan los plazos guardados", calcular_estadisticas()['totales']['plazos_guardados'] == 1)
    txt = app.test_client().get('/robots.txt').get_data(as_text=True)
    check("robots.txt no deja indexar Mis plazos ni la API", 'Disallow: /plazos/mis-plazos' in txt and 'Disallow: /plazos/api/' in txt, txt)


# ─────────────────────────── avisos ───────────────────────────

def _ahora(dia, hora_ar=7, minuto=30):
    """Un datetime UTC que equivale a esa fecha y hora de Argentina (UTC-3)."""
    return datetime(dia.year, dia.month, dia.day, hora_ar, minuto) + timedelta(hours=3)


VIERNES = date(2026, 10, 30)    # el último día hábil antes del lunes
SABADO = date(2026, 10, 31)
LUNES = date(2026, 11, 2)       # vencimiento


def test_aviso_de_la_vispera_y_del_dia():
    from modulos.plazos.avisos import procesar_avisos
    app = _app()
    uid = _usuario(app, 'abogada@foja.com')
    pid = _plazo(app, uid, LUNES, nombre='Contestación Exp. 14246', gracia_hora='09:00')
    with app.app_context(), mail.record_messages() as caja:
        r = procesar_avisos(_ahora(date(2026, 10, 29)))
        check("jueves: todavía no corresponde ningún aviso", (r['vispera'], r['dia']) == (0, 0) and not caja, r)

        r = procesar_avisos(_ahora(VIERNES, hora_ar=6, minuto=30))
        check("viernes antes de las 7: espera", r['esperando'] and not caja, r)

        r = procesar_avisos(_ahora(VIERNES))
        check("viernes 7:30: sale el aviso de la víspera (el lunes es el próximo día hábil)", r['vispera'] == 1 and len(caja) == 1, r)
        m = caja[0]
        check("va al mail de la persona", m.recipients == ['abogada@foja.com'], m.recipients)
        check("asunto con el nombre del plazo", m.subject == 'Mañana vence tu plazo: Contestación Exp. 14246 · Foja', m.subject)
        check("dice cuándo vence, la hora de gracia y linkea a Mis plazos y a Descargar",
              'Lunes 2 de noviembre de 2026' in m.html and '09:00' in m.html and '/plazos/mis-plazos' in m.html
              and '/descargas/expediente' in m.html and 'orientativa' in m.html)
        check("trae versión de texto plano", 'Lunes 2 de noviembre de 2026' in m.body and '/plazos/mis-plazos' in m.body)

        r = procesar_avisos(_ahora(VIERNES, hora_ar=12))
        check("repetir la pasada el mismo día no manda otro mail", len(caja) == 1 and r['vispera'] == 0, r)
        procesar_avisos(_ahora(SABADO))
        check("el sábado tampoco se repite", len(caja) == 1)

        r = procesar_avisos(_ahora(LUNES))
        check("lunes: sale el aviso del día", r['dia'] == 1 and len(caja) == 2 and caja[1].subject.startswith('Hoy vence tu plazo'), r)
        procesar_avisos(_ahora(LUNES, hora_ar=15))
        check("y no se repite", len(caja) == 2)
        p = db.session.get(PlazoGuardado, pid)
        check("quedan marcados los dos avisos", p.aviso_vispera and p.aviso_dia)


def test_no_avisa_lo_guardado_hoy_ni_lo_que_no_corresponde():
    from modulos.plazos.avisos import procesar_avisos
    app = _app()
    uid = _usuario(app, 'otra@foja.com')
    _plazo(app, uid, LUNES, nombre='Guardado hoy', creado=_ahora(VIERNES, hora_ar=6, minuto=0))
    _plazo(app, uid, LUNES + timedelta(days=7), nombre='Lejano')
    with app.app_context(), mail.record_messages() as caja:
        procesar_avisos(_ahora(VIERNES))
        check("un plazo guardado hoy mismo, o uno que vence recién la semana siguiente, no se avisa hoy",
              len(caja) == 0, [m.subject for m in caja])


def test_plazo_que_vence_el_dia_siguiente_sale_un_solo_mail_el_dia():
    """Si el aviso del día sale, no corresponde además el de la víspera."""
    from modulos.plazos.avisos import procesar_avisos
    app = _app()
    uid = _usuario(app, 'solo@foja.com')
    martes = date(2026, 11, 3)
    pid = _plazo(app, uid, martes, nombre='Un martes')
    with app.app_context(), mail.record_messages() as caja:
        procesar_avisos(_ahora(martes))   # nunca corrió el del lunes (por ejemplo, el servidor estaba caído)
        check("el día del vencimiento sale solo el aviso del día", len(caja) == 1 and caja[0].subject.startswith('Hoy vence'))
        p = db.session.get(PlazoGuardado, pid)
        check("y se marcan ambos", p.aviso_dia and p.aviso_vispera)


def test_envio_fallido_se_reintenta():
    from modulos.plazos.avisos import procesar_avisos
    app = _app()
    uid = _usuario(app, 'falla@foja.com')
    pid = _plazo(app, uid, LUNES)
    with app.app_context():
        original = mail.send
        def roto(msg): raise RuntimeError('SMTP caído')
        mail.send = roto
        try:
            r = procesar_avisos(_ahora(VIERNES))
        finally:
            mail.send = original
        p = db.session.get(PlazoGuardado, pid)
        check("si el mail falla se cuenta como fallido y no se marca", r['fallidos'] == 1 and not p.aviso_vispera, r)
        with mail.record_messages() as caja:
            r = procesar_avisos(_ahora(VIERNES, hora_ar=8))
            check("en la pasada siguiente se reintenta y sale", r['vispera'] == 1 and len(caja) == 1, r)


def test_limpieza_y_usuarios_inexistentes():
    from modulos.plazos.avisos import procesar_avisos
    app = _app()
    uid = _usuario(app, 'limpia@foja.com')
    hoy = VIERNES
    viejo = _plazo(app, uid, hoy - timedelta(days=31), nombre='Hace 31 días')
    reciente = _plazo(app, uid, hoy - timedelta(days=29), nombre='Hace 29 días')
    huerfano = _plazo(app, 99999, LUNES, nombre='De una cuenta que no existe')
    with app.app_context(), mail.record_messages() as caja:
        r = procesar_avisos(_ahora(hoy))
        check("borra lo vencido hace más de 30 días y conserva lo reciente",
              r['borrados'] == 1 and db.session.get(PlazoGuardado, viejo) is None and db.session.get(PlazoGuardado, reciente) is not None, r)
        check("un plazo de una cuenta inexistente se descarta sin mandar mail",
              db.session.get(PlazoGuardado, huerfano) is None and len(caja) == 0)


def test_el_nombre_se_escapa_en_el_mail():
    from modulos.plazos.avisos import construir_mensaje
    app = _app()
    uid = _usuario(app, 'xss@foja.com')
    pid = _plazo(app, uid, LUNES, nombre='<script>alert(1)</script> & "co"')
    with app.app_context():
        m = construir_mensaje(db.session.get(User, uid), db.session.get(PlazoGuardado, pid), 'vispera')
        check("el HTML del nombre no se interpreta", '<script>' not in m.html and '&lt;script&gt;' in m.html)


def test_los_avisos_no_arrancan_solos_fuera_de_render():
    check("PLAZOS_AVISOS_AUTO está apagado en este entorno (sin la variable RENDER)", config.PLAZOS_AVISOS_AUTO is False)


if __name__ == '__main__':
    print("=" * 70)
    print(" TESTS DE PLAZOS GUARDADOS Y AVISOS")
    print("=" * 70)
    for nombre, f in list(globals().items()):
        if nombre.startswith('test_') and callable(f):
            f()
    print("\n" + "=" * 70)
    if _fallos:
        print(f" {len(_fallos)} FALLA(S): " + ", ".join(_fallos))
        sys.exit(1)
    print(" TODO OK")
    sys.exit(0)
