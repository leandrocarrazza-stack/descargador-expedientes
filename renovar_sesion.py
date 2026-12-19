"""
renovar_sesion.py
=================
Script para renovar la sesión de Mesa Virtual manualmente.

Uso:
    python renovar_sesion.py

Qué hace:
    1. Abre Chrome visible en tu pantalla
    2. Navega a Mesa Virtual
    3. Espera hasta 10 minutos a que completes el login
    4. Captura TODAS las cookies de TODOS los dominios (Mesa Virtual + Keycloak)
    5. Guarda las cookies en ~/.mesa_virtual_sesion.pkl
    6. Muestra la ruta del archivo para que lo subas al panel admin de Render

Por qué capturar cookies de todos los dominios:
    Mesa Virtual usa Keycloak SSO (ol-sso.jusentrerios.gov.ar).
    Sin las cookies de Keycloak, el servidor no puede autenticarse aunque
    tenga las cookies de Mesa Virtual.
"""

import sys
import time
import pickle
import argparse
from pathlib import Path

# Agregar el proyecto al path para poder importar los módulos
sys.path.insert(0, str(Path(__file__).parent))

from selenium import webdriver
# Selenium 4.6+ incluye Selenium Manager: no necesitamos webdriver_manager.

URL_MESA_VIRTUAL = "https://mesavirtual.jusentrerios.gov.ar/"
ARCHIVO_SESION = Path.home() / ".mesa_virtual_sesion.pkl"
# Perfil propio de Chrome: recuerda el usuario (por "Seguir conectado") y, si VOS lo guardás en el
# administrador de contraseñas de Chrome, también la clave. El script nunca lee ni escribe credenciales.
PERFIL_CHROME = Path.home() / ".mesa_virtual_chrome"
TIMEOUT_SEGUNDOS = 600  # 10 minutos

# ── Login automático (sin intervención) ─────────────────────────────────────────
# Cómo funciona (se arma UNA vez con `python renovar_sesion.py --guardar-credenciales` y después
# `python renovar_sesion.py --vincular-pc`):
#   · usuario y clave quedan en el Administrador de credenciales de Windows (cifrados con tu usuario de Windows);
#   · --vincular-pc le agrega a tu cuenta un autenticador propio de la PC (el tuyo del celular no se toca), guarda su
#     secreto en Windows y anota el id de ese autenticador. Mesa Virtual valida el código contra UN solo autenticador
#     (el que dice el campo oculto selectedCredentialId), así que el login automático fija ese id antes de mandar el código.
# Nada de esto queda en archivos del proyecto ni en git.
SERVICIO_CREDENCIALES = "mesa_virtual_er"
CLAVES_CREDENCIALES = ("usuario", "clave", "totp", "credencial_id")
KEYCLOAK = "https://ol-sso.jusentrerios.gov.ar"
URL_CUENTA = KEYCLOAK + "/realms/mesavirtual/account/"
ETIQUETA_PC = "PC automática (no borrar)"
# Si Mesa Virtual rechaza un intento, se crea esta marca y NO se vuelve a intentar hasta que alguien lo arregle:
# así nunca se acumulan intentos fallidos (que bloquean la cuenta).
MARCA_PAUSA = Path.home() / ".mesa_virtual_login_pausado"
# Códigos de salida del login automático
SALIDA_OK, SALIDA_ERROR, SALIDA_RECHAZADO, SALIDA_PAUSADO, SALIDA_SIN_VINCULAR = 0, 1, 3, 4, 5

SEL_OTP = "input#otp, input[name='otp']"
SEL_ERROR = "#input-error, .alert-error, .kc-feedback-text"
SEL_ENVIAR = "input[type='submit'], button[type='submit']"


def _leer(clave):
    try:
        import keyring
        return keyring.get_password(SERVICIO_CREDENCIALES, clave)
    except Exception:
        return None


def leer_credenciales():
    """{'usuario','clave','totp','credencial_id'}; los que todavía no se guardaron valen None."""
    return {k: _leer(k) for k in CLAVES_CREDENCIALES}


def _totp(valor):
    """TOTP a partir de lo guardado: una URI otpauth:// (con algoritmo/dígitos/período) o el secreto pelado."""
    import pyotp
    return pyotp.parse_uri(valor) if valor.startswith("otpauth://") else pyotp.TOTP(valor)


def _esperar_paso(totp, margen=3):
    """Si al código le quedan menos de `margen` segundos de vida, espera al siguiente (para no mandarlo vencido)."""
    if totp.interval - (time.time() % totp.interval) < margen:
        time.sleep(margen + 1)


def guardar_credenciales():
    """Pide usuario y clave por teclado (la clave no se ve) y los guarda en Windows."""
    import getpass, keyring
    print("Se guardan en el Administrador de credenciales de Windows (servicio "
          f"'{SERVICIO_CREDENCIALES}'). Nada queda en archivos del proyecto.\n")
    usuario = input("Usuario de Mesa Virtual: ").strip()
    clave = getpass.getpass("Clave (no se ve mientras escribís): ")
    if not usuario or not clave:
        print("✗ Faltó el usuario o la clave. No se guardó nada.")
        return False
    keyring.set_password(SERVICIO_CREDENCIALES, "usuario", usuario)
    keyring.set_password(SERVICIO_CREDENCIALES, "clave", clave)
    print("✓ Usuario y clave guardados. Siguiente paso: python renovar_sesion.py --vincular-pc")
    return True


def _en_mesa_virtual(url):
    """True si la URL es Mesa Virtual ya logueada (se mira solo dominio y ruta, no el #fragmento)."""
    from urllib.parse import urlparse
    p = urlparse(url)
    return p.netloc == "mesavirtual.jusentrerios.gov.ar" and "login" not in p.path


def _guardar_cookies(driver):
    """Captura las cookies de TODOS los dominios (Mesa Virtual + Keycloak) y las guarda en el .pkl."""
    import datetime as dt
    cookies = driver.execute_cdp_cmd('Network.getAllCookies', {}).get('cookies', [])
    if not cookies:
        print("✗ No se encontraron cookies.")
        return False
    for c in cookies:
        if c['name'] == 'KEYCLOAK_SESSION' and c.get('expires', -1) > 0:
            print(f"  KEYCLOAK_SESSION vence {dt.datetime.fromtimestamp(c['expires']):%Y-%m-%d %H:%M}")
    ARCHIVO_SESION.parent.mkdir(parents=True, exist_ok=True)
    with open(ARCHIVO_SESION, 'wb') as f:
        pickle.dump(cookies, f)
    print(f"✓ Sesión guardada en {ARCHIVO_SESION} ({len(cookies)} cookies)")
    return True


def _chrome_invisible():
    """Chrome sin ventana, con perfil temporal limpio (así Keycloak siempre pide login y la sesión nueva dura las 6 h
    completas). En Windows también oculta la consola del chromedriver, para que no aparezca nada en pantalla."""
    import os, subprocess
    options = webdriver.ChromeOptions()
    options.add_argument('--headless=new')
    options.add_argument('--window-size=1200,800')
    options.add_argument('--disable-blink-features=AutomationControlled')
    extra = {}
    if os.name == "nt":
        try:
            from selenium.webdriver.chrome.service import Service
            extra["service"] = Service(popen_kw={"creation_flags": subprocess.CREATE_NO_WINDOW})
        except Exception:
            pass
    return webdriver.Chrome(options=options, **extra)


def _llenar_login(driver, espera, usuario, clave):
    """Escribe usuario y clave en la pantalla de Keycloak y aprieta Ingresar."""
    from selenium.webdriver.common.by import By
    from selenium.webdriver.support import expected_conditions as EC
    campo = espera.until(EC.presence_of_element_located((By.CSS_SELECTOR, "input#username, input[name='username']")))
    campo.clear()
    campo.send_keys(usuario)
    c = driver.find_element(By.CSS_SELECTOR, "input#password, input[name='password']")
    c.clear()
    c.send_keys(clave)
    driver.execute_script(  # "Seguir conectado", por las dudas (no alarga la sesión, pero no molesta)
        "var c=document.querySelector('input[name=rememberMe],#rememberMe'); if(c&&!c.checked)c.click();")
    driver.find_element(By.CSS_SELECTOR, SEL_ENVIAR).click()


def _rechazado(motivo):
    """Mesa Virtual rechazó un intento: avisa y deja la marca de pausa (no se reintenta hasta arreglarlo)."""
    import datetime as dt
    print(f"✗ {motivo}")
    try:
        MARCA_PAUSA.write_text(f"{dt.datetime.now():%Y-%m-%d %H:%M} {motivo}", encoding="utf-8")
    except Exception:
        pass
    return SALIDA_RECHAZADO


def login_automatico(cred):
    """Login completo sin intervención y sin ventanas. Devuelve un código de salida (ver SALIDA_*)."""
    from selenium.webdriver.common.by import By
    from selenium.webdriver.support.ui import WebDriverWait

    if MARCA_PAUSA.exists():
        try:
            motivo = MARCA_PAUSA.read_text(encoding="utf-8")
        except Exception:
            motivo = ""
        print(f"⏸ Login automático en pausa desde un intento rechazado ({motivo}). No se contactó a Mesa Virtual. "
              "Para volver a vincular la PC: python renovar_sesion.py --vincular-pc")
        return SALIDA_PAUSADO
    if not (cred.get("totp") and cred.get("credencial_id")):
        print("✗ La PC todavía no está vinculada a tu cuenta. Corré: python renovar_sesion.py --vincular-pc")
        return SALIDA_SIN_VINCULAR

    print("Login automático (Chrome invisible, perfil limpio)...")
    driver = _chrome_invisible()
    espera = WebDriverWait(driver, 30)
    try:
        driver.execute_cdp_cmd('Network.enable', {})
        driver.get(URL_MESA_VIRTUAL)

        # 1) Usuario y clave
        _llenar_login(driver, espera, cred["usuario"], cred["clave"])
        espera.until(lambda d: _en_mesa_virtual(d.current_url) or d.find_elements(By.CSS_SELECTOR, SEL_OTP)
                     or d.find_elements(By.CSS_SELECTOR, SEL_ERROR))

        if not _en_mesa_virtual(driver.current_url):
            if not driver.find_elements(By.CSS_SELECTOR, SEL_OTP):
                return _rechazado("Mesa Virtual rechazó el usuario o la clave.")

            # 2) Fijar el autenticador de la PC (si no se puede, NO se manda ningún código)
            if not driver.execute_script(
                    "var h=document.getElementById('selectedCredentialId'); if(!h) return false;"
                    "h.value=arguments[0]; return h.value===arguments[0];", cred["credencial_id"]):
                print("✗ La pantalla del código no tiene el selector esperado. No se envió ningún código.")
                return SALIDA_ERROR

            # 3) Código 2FA de la PC
            totp = _totp(cred["totp"])
            _esperar_paso(totp)
            otp = driver.find_element(By.CSS_SELECTOR, SEL_OTP)
            otp.clear()
            otp.send_keys(totp.now())
            driver.find_element(By.CSS_SELECTOR, SEL_ENVIAR).click()

            try:
                WebDriverWait(driver, 40).until(lambda d: _en_mesa_virtual(d.current_url)
                                                or d.find_elements(By.CSS_SELECTOR, SEL_ERROR))
            except Exception:
                print("✗ Mesa Virtual no respondió después del código (sin rechazo claro). Se puede reintentar.")
                return SALIDA_ERROR
            if not _en_mesa_virtual(driver.current_url):
                msg = " ".join(e.text.strip() for e in driver.find_elements(By.CSS_SELECTOR, SEL_ERROR) if e.text.strip())
                return _rechazado(f"Mesa Virtual rechazó el código de la PC: {msg or 'sin detalle'}")

        time.sleep(5)  # que se asienten todas las cookies
        return SALIDA_OK if _guardar_cookies(driver) else SALIDA_ERROR
    except Exception as e:
        print(f"✗ Error en el login automático: {type(e).__name__}: {str(e)[:200]}")
        return SALIDA_ERROR
    finally:
        try:
            driver.quit()
        except Exception:
            pass


# Para --vincular-pc: guarda las respuestas de la API de la cuenta (lista de autenticadores) que la página pide sola.
HOOK_CREDENCIALES = r"""
(function(){
  window.__cr = [];
  function guardar(u, t){ try{ if(String(u).indexOf('/credentials')>=0){ window.__cr.push(JSON.parse(t)); } }catch(e){} }
  var f = window.fetch;
  if (f) window.fetch = function(){
    var u = (arguments[0] && arguments[0].url) ? arguments[0].url : arguments[0];
    var p = f.apply(this, arguments);
    try{ if(String(u).indexOf('/credentials')>=0){ p.then(function(r){ r.clone().text().then(function(t){ guardar(u,t); }); }); } }catch(e){}
    return p;
  };
  var o = XMLHttpRequest.prototype.open;
  XMLHttpRequest.prototype.open = function(m,u){
    this.__u = u; this.addEventListener('load', function(){ guardar(this.__u, this.responseText); });
    return o.apply(this, arguments);
  };
})();
"""

JS_DESCRIBIR = r"""
return Array.from(document.querySelectorAll('input,button,select,a[id]')).map(function(e){
  return e.tagName.toLowerCase()+(e.id?'#'+e.id:'')+(e.name?'['+e.name+']':'')+' '+(e.type||'')+' | '+
         (e.textContent||'').replace(/\s+/g,' ').trim().slice(0,40);}).join('\n   ');
"""


def _describir(driver):
    """Muestra dónde quedó el navegador (sin valores de campos), para diagnosticar si cambia la página."""
    from urllib.parse import urlparse
    p = urlparse(driver.current_url)
    print(f"   Página: {p.netloc}{p.path[-70:]}")
    try:
        print("   Campos y botones:\n   " + driver.execute_script(JS_DESCRIBIR))
    except Exception:
        pass


def _autenticadores(datos):
    """De las respuestas de la API busca todos los autenticadores: {id: etiqueta}."""
    hallados = {}

    def recorrer(x):
        if isinstance(x, dict):
            if "id" in x and "userLabel" in x:
                hallados[x["id"]] = x.get("userLabel") or ""
            for v in x.values():
                recorrer(v)
        elif isinstance(x, list):
            for v in x:
                recorrer(v)
    recorrer(datos)
    return hallados


def _leer_ids(driver):
    """Abre la pantalla "Inicio de sesión" de la cuenta y devuelve {id: etiqueta} de los autenticadores (los pide la
    propia página; el gancho HOOK_CREDENCIALES los captura). Prueba las rutas de la consola de cuenta nueva y vieja."""
    from selenium.webdriver.common.by import By
    ids = {}
    for destino in (URL_CUENTA + "account-security/signing-in", URL_CUENTA + "#/security/signingin", None):
        if destino:
            driver.get(destino)
        else:  # último recurso: tocar el menú
            for texto in ("Inicio de sesión", "Signing in", "Seguridad de la cuenta"):
                for e in driver.find_elements(By.XPATH, f"//*[self::a or self::button][contains(., '{texto}')]"):
                    try:
                        driver.execute_script("arguments[0].click();", e)
                        time.sleep(1)
                    except Exception:
                        pass
        for _ in range(20):
            ids = _autenticadores(driver.execute_script("return window.__cr") or [])
            if ids:
                return ids
            time.sleep(1)
    return ids


def buscar_id():
    """Si --vincular-pc creó el autenticador pero no pudo leer su id: entra con el código del celular, lo busca y prueba."""
    import re, keyring
    from selenium.webdriver.common.by import By
    from selenium.webdriver.support.ui import WebDriverWait
    usuario, clave, uri = _leer("usuario"), _leer("clave"), _leer("totp")
    if not (usuario and clave and uri):
        print("✗ Falta usuario, clave o el secreto de la PC. Corré --vincular-pc.")
        return False
    print("Buscando el autenticador de la PC en tu cuenta (Chrome invisible)...")
    driver = _chrome_invisible()
    espera = WebDriverWait(driver, 30)
    try:
        driver.execute_cdp_cmd('Network.enable', {})
        driver.execute_cdp_cmd('Page.addScriptToEvaluateOnNewDocument', {'source': HOOK_CREDENCIALES})
        driver.get(URL_CUENTA)
        _llenar_login(driver, espera, usuario, clave)
        espera.until(lambda d: d.find_elements(By.CSS_SELECTOR, SEL_OTP) or d.find_elements(By.CSS_SELECTOR, SEL_ERROR))
        if not driver.find_elements(By.CSS_SELECTOR, SEL_OTP):
            print("✗ Mesa Virtual rechazó el usuario o la clave guardados.")
            return False
        print("\nHace falta UNA vez el código de 6 dígitos que muestra tu celular.")
        codigo = input("Escribilo acá y apretá Enter: ").strip().replace(" ", "")
        otp = driver.find_element(By.CSS_SELECTOR, SEL_OTP)
        otp.clear()
        otp.send_keys(codigo)
        driver.find_element(By.CSS_SELECTOR, SEL_ENVIAR).click()
        try:
            espera.until(lambda d: "login-actions" not in d.current_url or d.find_elements(By.CSS_SELECTOR, SEL_ERROR))
        except Exception:
            print("✗ Mesa Virtual no respondió después del código.")
            return False
        if "login-actions" in driver.current_url:
            print("✗ Mesa Virtual rechazó el código del celular. Probá de nuevo con el código nuevo.")
            return False
        time.sleep(3)
        ids = _leer_ids(driver)
        nuevo = [i for i, e in ids.items() if e == ETIQUETA_PC]
        if not nuevo:
            print("✗ No encontré el autenticador de la PC. Autenticadores que ve la cuenta:", list(ids.values()))
            _describir(driver)
            return False
        keyring.set_password(SERVICIO_CREDENCIALES, "credencial_id", nuevo[-1])
        MARCA_PAUSA.unlink(missing_ok=True)
        print("✓ PC vinculada. Autenticadores de tu cuenta:")
        for e in ids.values():
            print(f"   - {e or '(sin nombre)'}")
    except Exception as e:
        print(f"✗ Error: {type(e).__name__}: {str(e)[:300]}")
        return False
    finally:
        try:
            driver.quit()
        except Exception:
            pass
    print("\nProbando el login automático completo...")
    time.sleep(2)
    return login_automatico(leer_credenciales()) == SALIDA_OK


def vincular_pc():
    """Le agrega a tu cuenta un autenticador propio de la PC, todo en un Chrome invisible.
    Lo único que escribís vos: el código de 6 dígitos que muestra tu celular (una sola vez)."""
    import hashlib, base64, secrets, re, uuid, keyring
    from urllib.parse import quote
    from selenium.webdriver.common.by import By
    from selenium.webdriver.support.ui import WebDriverWait

    usuario, clave = _leer("usuario"), _leer("clave")
    if not (usuario and clave):
        print("✗ Primero guardá usuario y clave: python renovar_sesion.py --guardar-credenciales")
        return False
    MARCA_PAUSA.unlink(missing_ok=True)
    for k in ("credencial_id", "dispositivo"):  # lo anterior ya no sirve
        try:
            keyring.delete_password(SERVICIO_CREDENCIALES, k)
        except Exception:
            pass

    verificador = secrets.token_urlsafe(48)
    desafio = base64.urlsafe_b64encode(hashlib.sha256(verificador.encode()).digest()).decode().rstrip("=")
    url = (f"{KEYCLOAK}/realms/mesavirtual/protocol/openid-connect/auth?client_id=account-console"
           f"&redirect_uri={quote(URL_CUENTA, safe='')}&state={uuid.uuid4()}&response_mode=query&response_type=code"
           f"&scope=openid&nonce={uuid.uuid4()}&code_challenge={desafio}&code_challenge_method=S256"
           "&kc_action=CONFIGURE_TOTP")

    print("Vinculando la PC (Chrome invisible)...")
    driver = _chrome_invisible()
    espera = WebDriverWait(driver, 30)
    try:
        driver.execute_cdp_cmd('Network.enable', {})
        driver.execute_cdp_cmd('Page.addScriptToEvaluateOnNewDocument', {'source': HOOK_CREDENCIALES})
        driver.get(url)

        # 1) Usuario y clave guardados
        _llenar_login(driver, espera, usuario, clave)
        espera.until(lambda d: d.find_elements(By.CSS_SELECTOR, SEL_OTP) or d.find_elements(By.CSS_SELECTOR, SEL_ERROR)
                     or d.find_elements(By.CSS_SELECTOR, "#totp, input[name='totp']"))
        if driver.find_elements(By.CSS_SELECTOR, SEL_ERROR) and not driver.find_elements(By.CSS_SELECTOR, SEL_OTP):
            print("✗ Mesa Virtual rechazó el usuario o la clave guardados. Volvé a cargarlos: "
                  "python renovar_sesion.py --guardar-credenciales")
            return False

        # 2) El único paso humano: el código del celular (con el autenticador que Mesa Virtual ya elige solo)
        if driver.find_elements(By.CSS_SELECTOR, SEL_OTP):
            print("\nAhora hace falta UNA vez el código de 6 dígitos que muestra tu celular (Google Authenticator).")
            codigo = input("Escribilo acá y apretá Enter: ").strip().replace(" ", "")
            otp = driver.find_element(By.CSS_SELECTOR, SEL_OTP)
            otp.clear()
            otp.send_keys(codigo)
            driver.find_element(By.CSS_SELECTOR, SEL_ENVIAR).click()
            try:
                espera.until(lambda d: d.find_elements(By.CSS_SELECTOR, "#totp, input[name='totp']")
                             or d.find_elements(By.CSS_SELECTOR, SEL_ERROR))
            except Exception:
                print("✗ Después del código no apareció la pantalla de configuración del autenticador.")
                _describir(driver)
                return False
            if not driver.find_elements(By.CSS_SELECTOR, "#totp, input[name='totp']"):
                msg = " ".join(e.text.strip() for e in driver.find_elements(By.CSS_SELECTOR, SEL_ERROR) if e.text.strip())
                print(f"✗ Mesa Virtual rechazó el código del celular: {msg}. Volvé a correr --vincular-pc con el código nuevo.")
                return False

        # 3) Pantalla de "configurar autenticador": leer el secreto (el modo "no puedo escanear")
        if not driver.find_elements(By.ID, "kc-totp-secret-key"):
            for loc in (By.ID, "mode-manual"), (By.PARTIAL_LINK_TEXT, "escane"), (By.PARTIAL_LINK_TEXT, "scan"):
                enlaces = driver.find_elements(*loc)
                if enlaces:
                    driver.execute_script("arguments[0].click();", enlaces[0])
                    break
            time.sleep(1.5)
        elems = driver.find_elements(By.ID, "kc-totp-secret-key")
        if not elems:
            print("✗ No encontré el secreto en la pantalla de configuración (¿cambió la página?).")
            _describir(driver)
            return False
        secreto = re.sub(r"[^A-Za-z2-7]", "", elems[0].text).upper()
        texto = driver.find_element(By.TAG_NAME, "body").text
        m = re.search(r"SHA(1|256|512)", texto.replace("Hmac", ""))
        algoritmo = f"SHA{m.group(1)}" if m else "SHA1"
        uri = f"otpauth://totp/MesaVirtual?secret={secreto}&algorithm={algoritmo}&digits=6&period=30"
        totp = _totp(uri)

        # Guardar el secreto ANTES de confirmarlo (si algo falla después, no se pierde)
        keyring.set_password(SERVICIO_CREDENCIALES, "totp", uri)

        # 4) Confirmar: código de la PC + nombre, sin cerrar tus otras sesiones
        for caja in driver.find_elements(By.CSS_SELECTOR, "#logout-sessions, input[name='logout-sessions']"):
            if caja.is_selected():
                driver.execute_script("arguments[0].click();", caja)
        etiqueta = driver.find_elements(By.CSS_SELECTOR, "#userLabel, input[name='userLabel']")
        if etiqueta:
            etiqueta[0].clear()
            etiqueta[0].send_keys(ETIQUETA_PC)
        _esperar_paso(totp, margen=5)
        campo = driver.find_element(By.CSS_SELECTOR, "#totp, input[name='totp']")
        campo.clear()
        campo.send_keys(totp.now())
        paso_usado = int(time.time() // totp.interval)
        botones = driver.find_elements(By.CSS_SELECTOR, "#saveTOTPBtn") or driver.find_elements(By.CSS_SELECTOR, SEL_ENVIAR)
        botones[0].click()
        try:
            espera.until(lambda d: "login-actions" not in d.current_url or d.find_elements(By.CSS_SELECTOR, SEL_ERROR))
        except Exception:
            print("✗ Keycloak no respondió al confirmar el autenticador.")
            _describir(driver)
            return False
        if driver.find_elements(By.CSS_SELECTOR, SEL_ERROR) and "login-actions" in driver.current_url:
            msg = " ".join(e.text.strip() for e in driver.find_elements(By.CSS_SELECTOR, SEL_ERROR) if e.text.strip())
            print(f"✗ Keycloak no aceptó el autenticador: {msg}")
            return False
        print("✓ Autenticador de la PC creado en tu cuenta.")

        # 5) Averiguar el id del autenticador nuevo (lo pide la propia página de la cuenta)
        ids = _leer_ids(driver)
        nuevo = [i for i, e in ids.items() if e == ETIQUETA_PC]
        if not nuevo:
            print("✗ El autenticador se creó, pero no pude leer su id. Autenticadores que ve la cuenta:", list(ids.values()))
            _describir(driver)
            return False
        keyring.set_password(SERVICIO_CREDENCIALES, "credencial_id", nuevo[-1])
        print("✓ PC vinculada. Autenticadores de tu cuenta ahora:")
        for e in ids.values():
            print(f"   - {e or '(sin nombre)'}")
    except Exception as e:
        print(f"✗ Error al vincular: {type(e).__name__}: {str(e)[:300]}")
        return False
    finally:
        try:
            driver.quit()
        except Exception:
            pass

    # 6) Prueba completa con un Chrome nuevo (esperando al siguiente código, que no se repita el ya usado)
    print("\nProbando el login automático completo...")
    while int(time.time() // totp.interval) <= paso_usado:
        time.sleep(1)
    return login_automatico(leer_credenciales()) == SALIDA_OK


def renovar_sesion():
    print("=" * 60)
    print("  RENOVAR SESIÓN DE MESA VIRTUAL")
    print("=" * 60)
    print()
    print("Abriendo Chrome...")
    print("→ Cuando se abra el navegador, completá el login normalmente.")
    print(f"→ Tenés {TIMEOUT_SEGUNDOS // 60} minutos.")
    print()

    # Abrir Chrome VISIBLE (sin headless)
    options = webdriver.ChromeOptions()
    options.add_argument('--window-size=1200,800')
    options.add_argument(f'--user-data-dir={PERFIL_CHROME}')
    # Dejar activo el administrador de contraseñas de Chrome (Selenium lo apaga por defecto)
    options.add_experimental_option('excludeSwitches', ['enable-automation'])
    options.add_experimental_option('prefs', {'credentials_enable_service': True,
                                              'profile.password_manager_enabled': True})

    driver = webdriver.Chrome(options=options)  # Selenium Manager elige el driver automáticamente

    try:
        # Habilitar CDP Network para poder acceder a todas las cookies
        driver.execute_cdp_cmd('Network.enable', {})

        driver.get(URL_MESA_VIRTUAL)

        tiempo_esperado = 0
        intervalo = 1
        urls_vistas = []
        tildado = False  # ya se marcó "Seguir conectado"?

        while tiempo_esperado < TIMEOUT_SEGUNDOS:
            url_actual = driver.current_url

            # Tilda "Seguir conectado" (el "Recordarme" de Keycloak) en la página de login.
            # Solo marca la casilla: usuario, clave y código 2FA los ponés vos.
            # Sirve para que la sesión dure más de las 6 h normales.
            if not tildado and "ol-sso" in url_actual:
                try:
                    tildado = bool(driver.execute_script(
                        "var c=document.querySelector('input[name=rememberMe],#rememberMe')"
                        "||document.querySelector('input[type=checkbox]');"
                        "if(!c)return false; if(!c.checked)c.click(); return c.checked;"))
                    if tildado:
                        print("  ✓ Casilla 'Seguir conectado' marcada")
                except Exception:
                    pass

            # Mostrar cada URL nueva que aparezca (para seguimiento)
            if url_actual not in urls_vistas:
                urls_vistas.append(url_actual)
                print(f"  > {url_actual[:80]}")

            # Detectar cuando estamos en Mesa Virtual (login exitoso)
            if ("mesavirtual.jusentrerios.gov.ar" in url_actual and
                    "ol-sso" not in url_actual and
                    "login" not in url_actual):

                print()
                print("✓ Login detectado. Esperando 5 segundos para que se asienten todas las cookies...")
                time.sleep(5)

                # Usar CDP para obtener TODAS las cookies de TODOS los dominios.
                # Esto incluye las cookies de Keycloak (ol-sso.jusentrerios.gov.ar)
                # que son necesarias para que el servidor pueda autenticarse.
                # driver.get_cookies() solo retorna las cookies del dominio actual.
                resultado = driver.execute_cdp_cmd('Network.getAllCookies', {})
                todas_las_cookies = resultado.get('cookies', [])

                if not todas_las_cookies:
                    print("✗ No se encontraron cookies. Intentá de nuevo.")
                    return False

                print(f"  Cookies capturadas: {len(todas_las_cookies)}")
                for c in todas_las_cookies:
                    print(f"    - {c['name']:35s} dominio={c.get('domain', '')}")

                # Cuánto va a durar la sesión según Keycloak (solo fechas, nunca valores)
                import datetime as dt
                for c in todas_las_cookies:
                    if c['name'] in ('KEYCLOAK_SESSION', 'KEYCLOAK_IDENTITY'):
                        v = c.get('expires', -1)
                        print(f"  {c['name']}: " + (f"vence {dt.datetime.fromtimestamp(v):%Y-%m-%d %H:%M}"
                              if v and v > 0 else "de sesión (se borra al cerrar Chrome)"))

                ARCHIVO_SESION.parent.mkdir(parents=True, exist_ok=True)
                with open(ARCHIVO_SESION, 'wb') as f:
                    pickle.dump(todas_las_cookies, f)

                tamaño = ARCHIVO_SESION.stat().st_size
                print()
                print("=" * 60)
                print("  SESIÓN GUARDADA CORRECTAMENTE")
                print("=" * 60)
                print()
                print(f"Archivo: {ARCHIVO_SESION}")
                print(f"Tamaño:  {tamaño} bytes")
                print()
                print("PRÓXIMO PASO:")
                print("  1. Entrá al panel admin de Render:")
                print("     https://descargador-expedientes.onrender.com/admin")
                print("  2. Sección 'Sesión Mesa Virtual' → subí ese archivo")
                print()
                return True

            time.sleep(intervalo)
            tiempo_esperado += intervalo

        print("✗ Tiempo agotado. No se completó el login.")
        return False

    except Exception as e:
        print(f"✗ Error: {e}")
        import traceback
        traceback.print_exc()
        return False

    finally:
        # Cerrar Chrome al terminar
        try:
            driver.quit()
        except Exception:
            pass


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description="Renueva la sesión de Mesa Virtual (login automático o manual en Chrome).")
    ap.add_argument("--auto", action="store_true",
                    help="modo tarea programada: si la PC está vinculada hace el login solo e invisible; "
                         "si no hay usuario/clave guardados, espera 30 min el login manual. No pide Enter al final")
    ap.add_argument("--guardar-credenciales", action="store_true",
                    help="guarda usuario y clave en el Administrador de credenciales de Windows (una sola vez)")
    ap.add_argument("--vincular-pc", action="store_true",
                    help="agrega a tu cuenta un autenticador propio de la PC y lo prueba (pide UNA vez el código del celular)")
    ap.add_argument("--buscar-id", action="store_true",
                    help="completa --vincular-pc si el autenticador se creó pero no se leyó su id (pide el código del celular)")
    ap.add_argument("--reanudar", action="store_true",
                    help="borra la marca de pausa del login automático (después de un intento rechazado)")
    ap.add_argument("--ver-codigo", action="store_true",
                    help="muestra en vivo el código de 6 dígitos que calcula la PC")
    ap.add_argument("--manual", action="store_true",
                    help="con --auto: ignora las credenciales guardadas y abre Chrome para el login a mano")
    args = ap.parse_args()
    if args.guardar_credenciales:
        sys.exit(0 if guardar_credenciales() else 1)
    if args.vincular_pc:
        sys.exit(0 if vincular_pc() else 1)
    if args.buscar_id:
        sys.exit(0 if buscar_id() else 1)
    if args.reanudar:
        MARCA_PAUSA.unlink(missing_ok=True)
        print("✓ Pausa borrada: el login automático vuelve a intentar.")
        sys.exit(0)
    if args.ver_codigo:
        valor = _leer("totp")
        if not valor:
            sys.exit("No hay secreto guardado: corré primero --vincular-pc")
        totp = _totp(valor)
        print("Código de la PC (se actualiza solo; Ctrl+C para salir):\n")
        try:
            while True:
                resto = int(totp.interval - time.time() % totp.interval)
                print(f"\r   {totp.now()}   (cambia en {resto:2d} s) ", end="", flush=True)
                time.sleep(1)
        except KeyboardInterrupt:
            sys.exit(0)
    if args.auto:
        TIMEOUT_SEGUNDOS = 1800
        cred = None if args.manual else leer_credenciales()
        if cred and cred["usuario"] and cred["clave"]:
            sys.exit(login_automatico(cred))  # 0 ok · 1 error · 3 rechazado · 4 en pausa · 5 sin vincular
    exito = renovar_sesion()
    if not exito:
        print("La sesión NO se renovó. Intentá de nuevo.")
    if not args.auto:
        input("\nPresioná Enter para cerrar...")
    sys.exit(0 if exito else 1)
