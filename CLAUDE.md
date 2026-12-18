# Foja — Descargador de expedientes (Mesa Virtual STJER, Entre Ríos)

App Flask (`servidor.py`) que descarga y unifica en un PDF los expedientes de la
Mesa Virtual del Poder Judicial de Entre Ríos, con créditos/planes (Mercado Pago),
avisos por mail y contador de plazos. Se despliega en Render (`render.yaml`,
`Dockerfile`). Dueño: abogado de Entre Ríos; el código maneja datos de
expedientes y credenciales de clientes.

## Comandos

```bash
pip install -r requirements.txt -r requirements-dev.txt   # en Python 3.13 psycopg2-binary==2.9.9 no compila: producción usa 3.11
python servidor.py                                        # desarrollo local (SQLite)
python3 -m pytest tests -q -p no:cacheprovider --ignore=tests/test_e2e_completo.py --ignore=tests/test_e2e_flujo_completo.py --ignore=tests/test_descarga_completa.py --deselect tests/test_descarga.py::test_pipeline --deselect tests/test_referidos.py::test_registro
bash scripts/verificar.sh                                 # el mismo chequeo que corre el hook Stop
```

- Los 5 tests excluidos arriba necesitan red real o un servidor levantado
  (Mesa Virtual en vivo, `127.0.0.1:5000`, o DNS para validar `gmail.com` en
  `email-validator`). Fallan en el sandbox cloud sin que sea un bug; en una
  máquina con internet correrlos a mano antes de tocar descarga o registro.
- Varios archivos de `tests/` son scripts con `check(...)` propio, no tests
  pytest puros; pytest igual los recoge.

## Dónde engaña el código

- **Migraciones:** no hay Alembic. Una columna nueva se declara en el modelo
  Y en `modulos/migraciones.py` (`aplicar_migraciones_ligeras`), siempre
  NULLABLE y sin default; el código lee NULL como "fila vieja". Si no, rompe
  en producción aunque los tests pasen (`create_all()` no agrega columnas).
- **Mesa Virtual cambia sin aviso:** el HTML/paginador del STJER ya rompió la
  descarga varias veces (ver `git log -- modulos/descarga.py`). Cualquier fix
  de scraping va con un test que fije el HTML nuevo como fixture.
- **selenium está fijado en 4.20.0** a propósito: no subir a >=4.27 sin adaptar
  `RemoteConnection.set_timeout` en `modulos/auth_mv.py`.
- **Memoria en producción:** plan de 512 MB, 1 worker gunicorn gthread y
  `MAX_NAVEGADORES` bajo. Un hilo o navegador de más reinicia la instancia por
  OOM; ver el comentario del `CMD` en el `Dockerfile` antes de cambiar números.
- **Unificación de PDFs:** `qpdf` devuelve código 3 con advertencias aunque haya
  generado la salida; eso NO es error (`modulos/unificacion.py`).
- **Dos archivos de modelos** (`modulos/modelos.py` y `modulos/models.py`):
  confirmar cuál usa la ruta que tocás antes de editar.
- **Plazos:** el cálculo hábil depende de feriados y días inhábiles del
  calendario en memoria (`modulos/plazos/`); no calcular fechas procesales a
  mano fuera de ese módulo.

## Seguridad y datos

- Nunca leer, imprimir ni commitear `.env*`, `*.pkl`, `.mesa_virtual_*`,
  `output/`, `pdf_store/` ni CSV de destinatarios: son cookies, expedientes y
  mails de clientes. `.claude/settings.json` lo bloquea; `.env.example` sí se lee.
- Las credenciales de Mesa Virtual de los usuarios van cifradas (Fernet,
  `ENCRYPTION_KEY`); no loguearlas ni guardarlas en claro.
- Antes de tocar auth, pagos o cifrado, leer `AUDITORIA_SEGURIDAD_2026-10-25.md`.

## Flujo de trabajo

- Ramas `claude/<tema>`; PR contra `main` solo si el usuario lo pide. `git push`
  pide confirmación (regla `ask`).
- Mensajes de commit en español, formato `tipo(área): descripción`
  (`fix(plazos): …`, `feat(plazos): …`).
- Textos de cara al usuario y comentarios en español rioplatense, tono técnico
  jurídico.
- Un cambio de comportamiento lleva su test en `tests/` y el chequeo de arriba
  pasando antes de dar la tarea por terminada; reportar la salida real.
