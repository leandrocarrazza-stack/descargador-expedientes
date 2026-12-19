#!/usr/bin/env python3
"""
Tests de las rutas del contador de plazos (rutas/plazos.py) y del calendario
del panel admin (rutas/admin.py). Misma técnica que tests/test_rutas_admin.py:
app real en modo testing (SQLite en memoria) y login escribiendo `_user_id`.
`python tests/test_rutas_plazos.py`
"""

import sys
from datetime import date
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))

import config
config.SQLALCHEMY_DATABASE_URI = 'sqlite:///:memory:'   # antes de importar servidor

from modulos.database import db
from modulos.models import User, DiaInhabil
from servidor import crear_app

_fallos = []


def check(nombre, condicion, detalle=""):
    marca = "  OK  " if condicion else " FALLA"
    print(f"{marca} {nombre}" + (f" -> {detalle}" if detalle else ""))
    if not condicion:
        _fallos.append(nombre)
        if 'pytest' in sys.modules:   # bajo pytest una falla tiene que hacer fallar el test
            raise AssertionError(nombre)


def _app():
    app = crear_app()
    app.config['TESTING'] = True
    app.config['WTF_CSRF_ENABLED'] = False
    return app


def _login(client, user_id):
    with client.session_transaction() as sess:
        sess['_user_id'] = str(user_id)
        sess['_fresh'] = True


def _usuario(app, email, plan_max=None, admin=False, creditos=0):
    with app.app_context():
        u = User(email=email, is_admin=admin, plan_max_comprado=plan_max, creditos_disponibles=creditos)
        u.establecer_password('x')
        db.session.add(u)
        db.session.commit()
        return u.id


BODY = {'tipo_notificacion': 'cedula', 'fecha': '2026-10-05', 'dias': 5, 'modo': 'habiles',
        'localidad': '', 'fuero': ''}


def test_publico_sin_login():
    """El contador es el gancho de Foja: cualquiera lo usa, sin cuenta ni crédito."""
    client = _app().test_client()
    r = client.get('/plazos/')
    html = r.get_data(as_text=True)
    check("GET /plazos/ sin login → 200 con el formulario", r.status_code == 200 and 'id="form-plazo"' in html, r.status_code)
    check("invita a crear cuenta (con el origen para medir)", '/auth/signup?desde=plazos' in html)
    check("título y descripción propios para Google", 'Contador de plazos judiciales Entre Ríos' in html
          and 'name="description" content="Calculá el vencimiento' in html)
    check("link canónico y vista previa (og)", 'rel="canonical" href="https://foja.com.ar/plazos/"' in html
          and 'property="og:title"' in html)
    r = client.post('/plazos/api/calcular', json=BODY)
    check("POST calcular sin login → 200 y calcula", r.status_code == 200 and r.get_json()['exito']
          and r.get_json()['resultado']['vencimiento'] == '2026-10-13', r.status_code)


def test_sin_credito_tambien_usa():
    app = _app()
    uid = _usuario(app, 'sinplan@foja.com', plan_max='estudio')   # compró antes, pero sin crédito
    client = app.test_client()
    _login(client, uid)
    r = client.get('/plazos/')
    html = r.get_data(as_text=True)
    check("sin crédito: ve el formulario y el botón para descargar", r.status_code == 200
          and 'id="form-plazo"' in html and 'Descargar un expediente' in html, r.status_code)
    r = client.post('/plazos/api/calcular', json=BODY)
    check("sin crédito: la API calcula", r.status_code == 200 and r.get_json()['exito'], r.status_code)


def test_limite_por_ip_sin_login():
    """Sin sesión el límite es por IP (X-Forwarded-For): una persona abusando no bloquea a las demás."""
    from modulos.extensions import limiter
    client = _app().test_client()
    limiter.reset()
    ip_a = {'X-Forwarded-For': '203.0.113.10, 10.0.0.1'}
    ip_b = {'X-Forwarded-For': '203.0.113.20, 10.0.0.1'}
    codigos = [client.post('/plazos/api/calcular', json=BODY, headers=ip_a).status_code for _ in range(61)]
    check("la IP A recibe 429 al pasar de 60 por minuto", codigos[:60] == [200] * 60 and codigos[60] == 429, codigos[-3:])
    r = client.post('/plazos/api/calcular', json=BODY, headers=ip_b)
    check("la IP B sigue pudiendo calcular", r.status_code == 200, r.status_code)
    limiter.reset()


def test_tope_global_anonimos():
    """Todos los anónimos juntos: 300 por minuto, aunque cada uno venga de una IP distinta."""
    from modulos.extensions import limiter
    app = _app()
    anonimo = app.test_client()
    limiter.reset()
    codigos = [anonimo.post('/plazos/api/calcular', json=BODY,
                            headers={'X-Forwarded-For': f'198.51.100.{i % 250}, 10.0.0.1'}).status_code
               for i in range(301)]
    check("300 cálculos anónimos pasan y el 301 recibe 429", codigos[:300] == [200] * 300 and codigos[300] == 429, codigos[-2:])
    uid = _usuario(app, 'logueado@foja.com', creditos=1)
    logueado = app.test_client()
    _login(logueado, uid)
    check("quien tiene sesión no se ve afectado por el tope de anónimos",
          logueado.post('/plazos/api/calcular', json=BODY).status_code == 200)
    limiter.reset()


def test_calendario_en_memoria():
    """El calendario se reusa unos minutos, pero se renueva al vencer, al invalidarlo y en otra app."""
    from modulos.plazos import calendario as cal_mod
    app = _app()
    with app.app_context():
        a = cal_mod.cargar_calendario()
        check("segundo pedido reusa el mismo calendario (no relee la base)", cal_mod.cargar_calendario() is a)
        db.session.add(DiaInhabil(fecha_desde=date(2026, 10, 8), fecha_hasta=date(2026, 10, 8), tipo='inhabil_judicial',
                                  motivo='Prueba caché', alcance='provincia', descuenta=True, fuente='manual'))
        db.session.commit()
        check("un cambio hecho sin avisar no se ve todavía (sigue el calendario en memoria)",
              cal_mod.cargar_calendario() is a and a.es_habil(date(2026, 10, 8)))
        cal_mod.invalidar_calendario()
        b = cal_mod.cargar_calendario()
        check("invalidar_calendario() hace que se relea y aparezca el día nuevo",
              b is not a and not b.es_habil(date(2026, 10, 8)))
        cal_mod._cache['vence'] = 0.0
        check("al vencer el tiempo se renueva solo", cal_mod.cargar_calendario() is not b)
    otra = _app()
    with otra.app_context():
        check("otra aplicación (otra base) no reusa el calendario de la anterior",
              cal_mod.cargar_calendario().es_habil(date(2026, 10, 8)))


def test_feriados_y_seo():
    app = _app()
    client = app.test_client()
    r = client.get('/plazos/feriados/')
    html = r.get_data(as_text=True)
    check("página pública de feriados (200, sin login)", r.status_code == 200 and 'Feriados e inhábiles judiciales' in html, r.status_code)
    r = client.get('/plazos/feriados/?anio=2026')
    html = r.get_data(as_text=True)
    check("lista el 1 de enero y el 25 de diciembre de 2026", 'Jueves 1 de enero de 2026' in html
          and 'Viernes 25 de diciembre de 2026' in html, html[html.find('<tbody>'):][:300])
    check("cada feriado va en su fila (Año Nuevo separado de la feria de enero)",
          '<td>Año Nuevo</td>' in html and '<td>Feria judicial de enero</td>' in html
          and 'Año Nuevo +' not in html and html.count('Feria judicial de enero</td>') == 1)
    r = client.get('/plazos/feriados/?anio=1999')
    check("un año fuera de rango no rompe (cae al año actual)", r.status_code == 200, r.status_code)

    r = client.get('/robots.txt')
    txt = r.get_data(as_text=True)
    check("robots.txt: permite lo público, bloquea lo privado y apunta al sitemap",
          r.status_code == 200 and 'Disallow: /admin/' in txt and 'Disallow: /descargas/' in txt
          and 'Sitemap: https://foja.com.ar/sitemap.xml' in txt, txt)
    r = client.get('/sitemap.xml')
    xml = r.get_data(as_text=True)
    check("sitemap.xml lista inicio, contador y feriados", r.status_code == 200 and r.mimetype == 'application/xml'
          and '<loc>https://foja.com.ar/plazos/</loc>' in xml and '<loc>https://foja.com.ar/plazos/feriados/</loc>' in xml
          and '<loc>https://foja.com.ar/</loc>' in xml, xml)


def test_portada_promociona_el_contador():
    client = _app().test_client()
    html = client.get('/').get_data(as_text=True)
    check("la portada tiene la sección y el mini-formulario del contador",
          'id="contador"' in html and 'action="/plazos/"' in html and 'name="fecha"' in html and 'name="dias"' in html)
    check("el menú de visitantes tiene Contador de plazos", 'Contador de plazos</a>' in html)
    check("el hero lo menciona", 'Contador de plazos gratis' in html)


def test_medicion_desde_el_contador():
    """Los clics al registro desde el contador y las visitas anónimas quedan en las estadísticas."""
    app = _app()
    from modulos.models import EventoUso
    client = app.test_client()
    client.get('/plazos/')
    client.post('/plazos/api/calcular', json=BODY)
    client.get('/auth/signup?desde=plazos')
    with app.app_context():
        ev = [(e.tipo, e.ruta, e.user_id) for e in EventoUso.query.all()]
    check("visita anónima a plazos", ('visita', 'plazos', None) in ev, ev)
    check("cálculo anónimo", ('plazo_calculado', 'plazos', None) in ev, ev)
    check("clic al registro desde el contador", ('visita', 'signup_plazos', None) in ev, ev)


def test_con_plan():
    app = _app()
    uid = _usuario(app, 'conplan@foja.com', plan_max='individual', creditos=2)
    client = app.test_client()
    _login(client, uid)
    r = client.get('/plazos/')
    html = r.get_data(as_text=True)
    check("con plan: se ve el formulario con localidades y fueros",
          r.status_code == 200 and 'id="form-plazo"' in html and 'Gualeguaychú' in html and 'Laboral' in html, r.status_code)
    check("el menú tiene el link a Plazos", 'href="/plazos/"' in html)

    # lunes 5/10/2026, 5 hábiles; el lunes 12/10 es feriado → vence martes 13/10
    r = client.post('/plazos/api/calcular', json=BODY)
    data = r.get_json()
    check("cálculo: 5 hábiles desde 5/10/2026 → 13/10/2026",
          r.status_code == 200 and data['exito'] and data['resultado']['vencimiento'] == '2026-10-13', data)
    check("la respuesta trae detalle y la hora de gracia",
          len(data['resultado']['detalle']) == 8 and data['resultado']['gracia']['hora'] == '09:00', data['resultado']['gracia'])

    r = client.post('/plazos/api/calcular', json={**BODY, 'nombre': 'Contestación Exp. 12345', 'localidad': 'Paraná'})
    cal = r.get_json()['calendario']
    check("la respuesta trae el evento de calendario (Google + .ics)",
          cal['google_url'].startswith('https://calendar.google.com/calendar/render?')
          and 'dates=20261013%2F20261014' in cal['google_url'].replace('/', '%2F')
          and cal['ics'].startswith('BEGIN:VCALENDAR') and 'Contestación Exp. 12345' in cal['titulo'], cal['titulo'])

    r = client.post('/plazos/api/calcular', json={**BODY, 'tipo_notificacion': 'sne', 'fecha': '2026-10-07'})
    check("SNE: miércoles 7/10 → perfecciona viernes 9/10",
          r.get_json()['resultado']['fecha_perfeccion'] == '2026-10-09', r.get_json())

    r = client.post('/plazos/api/calcular', json={**BODY, 'modo': 'corridos', 'dias': 10, 'fecha': '2026-10-01'})
    check("corridos: 10 días desde 1/10 → prórroga al martes 13/10",
          r.get_json()['resultado']['vencimiento'] == '2026-10-13', r.get_json())

    r = client.post('/plazos/api/calcular', json={**BODY, 'localidad': 'Paraná'})
    check("con localidad válida → 200", r.status_code == 200)

    malos = [({'fecha': 'no-es-fecha'}, 'fecha inválida'), ({'dias': 0}, '0 días'), ({'dias': 'abc'}, 'días no numéricos'),
             ({'dias': 100000}, 'demasiados días'), ({'localidad': 'Atlantis'}, 'localidad desconocida'),
             ({'fuero': 'marciano'}, 'fuero inválido'), ({'modo': 'raro'}, 'modo inválido'),
             ({'tipo_notificacion': 'raro'}, 'tipo inválido'), ({'fecha': '1900-01-01'}, 'fecha fuera de rango')]
    for cambio, nombre in malos:
        r = client.post('/plazos/api/calcular', json={**BODY, **cambio})
        check(f"entrada inválida ({nombre}) → 400", r.status_code == 400 and not r.get_json()['exito'], r.status_code)
    r = client.post('/plazos/api/calcular', data='esto no es json', content_type='text/plain')
    check("cuerpo que no es JSON → 400", r.status_code == 400, r.status_code)
    for nombre, cuerpo in (('lista', [1, 2]), ('texto', 'hola'), ('número', 5), ('null', None)):
        r = client.post('/plazos/api/calcular', json=cuerpo)
        check(f"JSON que no es un objeto ({nombre}) → 400, no 500", r.status_code == 400, r.status_code)
    raros = [({'fuero': ['civil']}, 'fuero como lista'), ({'modo': {'a': 1}}, 'modo como objeto'),
             ({'tipo_notificacion': 5}, 'tipo numérico'), ({'localidad': ['Paraná']}, 'localidad como lista'),
             ({'nombre': {'x': 1}}, 'nombre como objeto'), ({'dias': True}, 'días booleano'),
             ({'dias': 2.5}, 'días decimal'), ({'dias': [3]}, 'días como lista')]
    for cambio, nombre in raros:
        r = client.post('/plazos/api/calcular', json={**BODY, **cambio})
        check(f"campo de tipo inesperado ({nombre}) → 400, no 500", r.status_code == 400, r.status_code)
    r = client.post('/plazos/api/calcular', data='{"dias": 1e999, "fecha": "2026-10-05"}', content_type='application/json')
    check("días = infinito → 400, no 500", r.status_code == 400, r.status_code)
    r = client.post('/plazos/api/calcular', json={**BODY, 'nombre': 'x' * 7000})
    check("un nombre larguísimo se acepta pero se recorta", r.status_code == 200
          and len(r.get_json()['calendario']['titulo']) <= 140, r.status_code)
    r = client.post('/plazos/api/calcular', json={**BODY, 'nombre': 'x' * 20000})
    check("cuerpo de más de 8 KB → 413", r.status_code == 413, r.status_code)


def test_calendario_admin():
    app = _app()
    admin_id = _usuario(app, 'admin@foja.com', admin=True)
    user_id = _usuario(app, 'comun@foja.com', plan_max='estudio', creditos=1)

    comun = app.test_client()
    _login(comun, user_id)
    check("usuario común no entra al calendario admin", comun.get('/admin/calendario').status_code == 403)
    check("usuario común no puede cargar días", comun.post('/admin/calendario/nuevo', data={}).status_code == 403)

    admin = app.test_client()
    _login(admin, admin_id)
    r = admin.get('/admin/calendario?anio=2026')
    check("admin ve el calendario", r.status_code == 200 and 'Calendario judicial' in r.get_data(as_text=True), r.status_code)

    r = admin.post('/admin/calendario/nuevo', data={
        'desde': '2026-10-08', 'hasta': '', 'tipo': 'inhabil_judicial', 'motivo': 'Acuerdo de prueba',
        'alcance': 'provincia', 'fuero': ''})
    check("carga manual → redirige", r.status_code == 302, r.status_code)
    with app.app_context():
        fila = DiaInhabil.query.filter_by(fuente='manual').first()
        check("quedó guardado como manual", fila is not None and fila.fecha_desde == date(2026, 10, 8))
        fila_id = fila.id

    # El día cargado a mano ya cuenta: cédula 5/10, 5 hábiles: 6, 7, (8 inhábil), 9, 13 (el 12 es feriado), 14
    r = comun.post('/plazos/api/calcular', json={**BODY})
    check("el día manual se descuenta en el cómputo (vence 14/10)", r.get_json()['resultado']['vencimiento'] == '2026-10-14',
          r.get_json()['resultado']['vencimiento'])

    admin.post(f'/admin/calendario/{fila_id}/activo', data={'activo': '0'})
    r = comun.post('/plazos/api/calcular', json={**BODY})
    check("desactivado, deja de descontarse (vuelve al 13/10)", r.get_json()['resultado']['vencimiento'] == '2026-10-13')

    # El botón manda el estado deseado: repetir el mismo pedido (doble clic) no lo invierte
    admin.post(f'/admin/calendario/{fila_id}/activo', data={'activo': '0'})
    with app.app_context():
        check("desactivar dos veces sigue desactivado (doble clic)", DiaInhabil.query.get(fila_id).activo is False)
    admin.post(f'/admin/calendario/{fila_id}/activo', data={'activo': '1'})
    admin.post(f'/admin/calendario/{fila_id}/activo', data={'activo': '1'})
    with app.app_context():
        check("activar dos veces sigue activado (doble clic)", DiaInhabil.query.get(fila_id).activo is True)
    r = comun.post('/plazos/api/calcular', json={**BODY})
    check("reactivado, vuelve a descontarse (14/10)", r.get_json()['resultado']['vencimiento'] == '2026-10-14')
    r = admin.post(f'/admin/calendario/{fila_id}/activo')
    with app.app_context():
        check("pedido sin estado → no cambia nada", r.status_code == 302 and DiaInhabil.query.get(fila_id).activo is True)
    admin.post(f'/admin/calendario/{fila_id}/activo', data={'activo': '0'})   # se deja desactivado para el resto del test

    r = admin.post('/admin/calendario/nuevo', data={'desde': '2026-10-14', 'tipo': 'inhabil_judicial', 'motivo': '',
                                                    'alcance': 'provincia'})
    check("carga sin motivo → redirige sin guardar", r.status_code == 302)
    with app.app_context():
        check("sigue habiendo una sola fila", DiaInhabil.query.count() == 1)

    admin.post(f'/admin/calendario/{fila_id}/eliminar')
    with app.app_context():
        check("se puede borrar un día manual", DiaInhabil.query.count() == 0)

    # El botón "Sincronizar ahora" llama a sincronizar_todo (acá simulado: los tests no salen a internet)
    from modulos.plazos import sync_stjer
    original = sync_stjer.sincronizar_todo
    sync_stjer.sincronizar_todo = lambda _db: {'pagina': {'resultado': 'ok'}, 'rss': {'resultado': 'sin_cambios'}}
    try:
        r = admin.post('/admin/calendario/sincronizar')
        check("sincronizar ahora → redirige enseguida (corre en segundo plano)", r.status_code == 302, r.status_code)
        if sync_stjer.ultimo_hilo_manual:
            sync_stjer.ultimo_hilo_manual.join(10)
    finally:
        sync_stjer.sincronizar_todo = original


if __name__ == '__main__':
    print("=" * 70)
    print(" TESTS DE RUTAS DE PLAZOS")
    print("=" * 70)
    test_publico_sin_login()
    test_sin_credito_tambien_usa()
    test_limite_por_ip_sin_login()
    test_tope_global_anonimos()
    test_calendario_en_memoria()
    test_feriados_y_seo()
    test_portada_promociona_el_contador()
    test_medicion_desde_el_contador()
    test_con_plan()
    test_calendario_admin()
    print("\n" + "=" * 70)
    if _fallos:
        print(f" {len(_fallos)} FALLA(S): " + ", ".join(_fallos))
        sys.exit(1)
    print(" TODO OK")
    sys.exit(0)
