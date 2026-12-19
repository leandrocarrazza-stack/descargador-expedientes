"""Extensiones Flask compartidas para evitar circular imports."""

import os
from flask_limiter import Limiter
from flask_limiter.util import get_remote_address
from flask_wtf.csrf import CSRFProtect
import smtplib
from flask import current_app
from flask_mail import Mail, Connection


class _ConexionConTimeout(Connection):
    """
    Igual que la conexión de Flask-Mail, pero con timeout. Flask-Mail abre el
    SMTP sin timeout: si el servidor de mail no contesta, el request (olvidé mi
    contraseña, contacto, webhook de Mercado Pago) o el job queda colgado para
    siempre — y con 1 solo worker de gunicorn eso frena toda la app.
    """

    def configure_host(self):
        timeout = current_app.config.get('MAIL_TIMEOUT', 20)
        if self.mail.use_ssl:
            host = smtplib.SMTP_SSL(self.mail.server, self.mail.port, timeout=timeout)
        else:
            host = smtplib.SMTP(self.mail.server, self.mail.port, timeout=timeout)
        host.set_debuglevel(int(self.mail.debug))
        if self.mail.use_tls:
            host.starttls()
        if self.mail.username and self.mail.password:
            host.login(self.mail.username, self.mail.password)
        return host


class _MailConTimeout(Mail):
    def connect(self):
        app = getattr(self, 'app', None) or current_app
        return _ConexionConTimeout(app.extensions['mail'])


limiter = Limiter(
    key_func=get_remote_address,
    default_limits=[],
    storage_uri='memory://',
)

csrf = CSRFProtect()
mail = _MailConTimeout()
