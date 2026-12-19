#!/usr/bin/env python3
"""
Tests del envío de mails (reset de contraseña, contacto, avisos de descarga y
timeout SMTP). `python tests/test_emails_envio.py`.

Usa mail.record_messages() para ver los mails sin mandarlos de verdad.
"""

import sys
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).parent.parent))

import config
config.SQLALCHEMY_DATABASE_URI = 'sqlite:///:memory:'
config.TESTING = True                      # Flask-Mail suprime el envío real
config.MAIL_DEFAULT_SENDER = 'foja@example.com'
config.BASE_URL = 'https://foja.example'
config.CONTACT_EMAIL = 'soporte@example.com'

from modulos.database import db
from modulos.extensions import mail
from modulos.auth import crear_usuario
from modulos import emails
from servidor import crear_app

_fallos = []


def check(nombre, condicion, detalle=""):
    print(f"{'  OK  ' if condicion else ' FALLA'} {nombre}" + (f" -> {detalle}" if detalle else ""))
    if not condicion:
        _fallos.append(nombre)


app = crear_app()
app.config['WTF_CSRF_ENABLED'] = False


def test_reset_usa_base_url_y_no_el_host():
    with app.app_context():
        crear_usuario('reset.test.foja@gmail.com', 'Reset', 'Clave-segura-123')
    with mail.record_messages() as outbox:
        r = app.test_client().post(
            '/auth/olvide-contrasena', json={'email': 'reset.test.foja@gmail.com'},
            headers={'Host': 'evil.example'}, base_url='http://evil.example',
        )
    check('reset responde 200', r.status_code == 200, r.status_code)
    check('manda 1 mail', len(outbox) == 1, len(outbox))
    if outbox:
        html = outbox[0].html
        check('link con BASE_URL https', 'https://foja.example/auth/reset-contrasena/' in html, html[:300])
        check('link sin el Host falsificado', 'evil.example' not in html)


def test_contacto_nombre_con_saltos_de_linea():
    with mail.record_messages() as outbox:
        r = app.test_client().post('/contacto/', data={
            'nombre': 'Ana\r\nBcc: x@y.com', 'email': 'ana@example.com',
            'asunto': 'Otro', 'mensaje': 'Mensaje de prueba largo',
        })
    check('contacto redirige', r.status_code == 302, r.status_code)
    check('el mail de contacto sale', len(outbox) == 1, len(outbox))
    if outbox:
        check('asunto en una línea', '\n' not in outbox[0].subject and '\r' not in outbox[0].subject)


def test_aviso_de_error_escapa_html():
    with app.app_context():
        user = type('U', (), {'id': 1, 'email': 'u@example.com'})()
        with mail.record_messages() as outbox:
            emails.enviar_email_error(user, 'X-1', '<script>alert(1)</script>')
        check('sale el mail de error', len(outbox) == 1)
        if outbox:
            check('HTML escapado', '<script>' not in outbox[0].html and '&lt;script&gt;' in outbox[0].html)


def test_smtp_con_timeout():
    with app.app_context():
        app.config['MAIL_SUPPRESS_SEND'] = False
        conn = mail.connect()
        conn.mail.suppress = False
        with mock.patch('modulos.extensions.smtplib.SMTP') as smtp:
            conn.mail.use_ssl = False
            conn.mail.use_tls = False
            conn.mail.username = conn.mail.password = None
            conn.configure_host()
        check('SMTP se abre con timeout', smtp.call_args.kwargs.get('timeout') == config.MAIL_TIMEOUT, smtp.call_args)


if __name__ == '__main__':
    test_reset_usa_base_url_y_no_el_host()
    test_contacto_nombre_con_saltos_de_linea()
    test_aviso_de_error_escapa_html()
    test_smtp_con_timeout()
    print('\nFALLARON:' if _fallos else '\nTodo OK', _fallos or '')
    sys.exit(1 if _fallos else 0)
