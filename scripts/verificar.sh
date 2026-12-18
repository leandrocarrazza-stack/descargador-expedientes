#!/usr/bin/env bash
# Chequeo pass/fail del proyecto. Lo usa el hook Stop de .claude/settings.json
# y se puede correr a mano: bash scripts/verificar.sh
#
# - Sin cambios en código (.py/.html/.js) respecto de origin/main: no hace nada.
# - Sin dependencias instaladas: avisa y no bloquea (no es un fallo del código).
# - Con fallos: imprime el resumen por stderr y sale con 2 (el hook se lo
#   devuelve a Claude como motivo para seguir trabajando).
#
# Se excluyen los tests que necesitan red real o un servidor levantado
# (Mesa Virtual en vivo, 127.0.0.1:5000, DNS de gmail.com): corrélos a mano.
set -u
cd "$(dirname "$0")/.." || exit 0

cambios=$(git status --porcelain -- '*.py' '*.html' '*.js' 2>/dev/null)
if [ -z "$cambios" ] && git rev-parse --verify -q origin/main >/dev/null 2>&1; then
    cambios=$(git diff --name-only origin/main...HEAD -- '*.py' '*.html' '*.js' 2>/dev/null)
fi
[ -z "$cambios" ] && exit 0

if ! python3 -c "import pytest, flask, selenium" 2>/dev/null; then
    echo "verificar.sh: faltan dependencias (pip install -r requirements.txt -r requirements-dev.txt); no se corrieron los tests." >&2
    exit 0
fi

salida=$(timeout 280 python3 -m pytest tests -q -p no:cacheprovider -W ignore \
    --ignore=tests/test_e2e_completo.py \
    --ignore=tests/test_e2e_flujo_completo.py \
    --ignore=tests/test_descarga_completa.py \
    --deselect tests/test_descarga.py::test_pipeline \
    --deselect tests/test_referidos.py::test_registro 2>&1)
codigo=$?
if [ $codigo -ne 0 ]; then
    echo "verificar.sh: la suite falló (código $codigo). Últimas líneas:" >&2
    echo "$salida" | tail -40 >&2
    exit 2
fi
echo "$salida" | tail -1
exit 0
