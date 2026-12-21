#!/usr/bin/env python3
"""

Author : Fernando Corrales <fscpython@gmail.com>

Date   : 13-feb-2025

Purpose: Connect to SIIF
"""

__all__ = [
    "ConnectSIIF",
    "login",
    "logout",
    "close",
    "go_to_reports",
    "SIIFReportManager",
]

import argparse
import asyncio
import datetime as dt
import io
import os
import subprocess
import unicodedata
from abc import ABC, abstractmethod
from dataclasses import dataclass
from enum import Enum
from pathlib import Path

import httpx
import pandas as pd
from playwright._impl._browser import Browser, BrowserContext, Page
from playwright.async_api import (
    Download,
    Error as PlaywrightError,
    Playwright,
    TimeoutError as PlaywrightTimeoutError,
    async_playwright,
)


# --------------------------------------------------
def get_args():
    """Get command-line arguments"""

    parser = argparse.ArgumentParser(
        description="Connect to SIIF",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )

    parser.add_argument(
        "-u",
        "--username",
        help="Username for SIIF access",
        metavar="username",
        type=str,
        default=None,
    )

    parser.add_argument(
        "-p",
        "--password",
        help="Password for SIIF access",
        metavar="password",
        type=str,
        default=None,
    )

    args = parser.parse_args()

    if args.username is None or args.password is None:
        from ...config import settings

        args.username = settings.SIIF_USERNAME
        args.password = settings.SIIF_PASSWORD
        if args.username is None or args.password is None:
            parser.error("Both --username and --password are required.")

    return args


# --------------------------------------------------
@dataclass
class ConnectSIIF:
    browser: Browser = None
    context: BrowserContext = None
    home_page: Page = None
    reports_page: Page = None
    # Proceso de Chrome lanzado manualmente (se cierra en close() para
    # que las cookies de Cloudflare se persistan con un flush limpio).
    chrome_process: subprocess.Popen = None


# --------------------------------------------------
class ReportCategory(str, Enum):
    Gastos = "SUB - SISTEMA DE CONTROL DE GASTOS"
    Recursos = "SUB - SISTEMA DE CONTROL de RECURSOS"
    Contabilidad = "SUB - SISTEMA DE CONTABILIDAD PATRIMONIAL"
    Formulacion = "SUB - SISTEMA DE FORMULACION PRESUPUESTARIA"
    Clasificadores = "SUB - SISTEMA DE CLASIFICADORES"


# --------------------------------------------------
# Constantes del login del SIIF (Cloudflare Turnstile)
SIIF_URL = "https://siif.cgpc.gob.ar/mainSiif/faces/login.jspx"
SIIF_ORIGIN = "https://siif.cgpc.gob.ar"
CHROME_PATH = r"C:\Program Files\Google\Chrome\Application\chrome.exe"
# Perfil de Chrome persistente: conserva las cookies de Cloudflare
# (cf_clearance, __cf_bm) entre corridas para no repetir el desafío cada
# vez que se ejecuta el bot.
SIIF_PROFILE_DIR = (
    Path(os.environ.get("LOCALAPPDATA", str(Path.home())))
    / "invico_streamlit"
    / "chrome_profile_siif"
)

# Esperas del lanzamiento manual de Chrome: archivo DevToolsActivePort
# (puerto efímero de depuración) y servidor CDP en 127.0.0.1.
CHROME_STARTUP_TIMEOUT_MS = 15_000
CHROME_POLL_INTERVAL_MS = 250

# Tiempos de espera del desafío (milisegundos). Se resuelven con esperas
# explícitas de Playwright (wait_for_function / wait_for_selector),
# nunca con time.sleep().
TURNSTILE_DETECT_MS = 15_000  # espera a que el widget aparezca
TURNSTILE_TIMEOUT_MS = 180_000  # total para resolver "Soy humano" a mano
TURNSTILE_POLL_MS = 5_000  # rebanada de cada chequeo de resolución
LOGIN_FORM_TIMEOUT_MS = 30_000  # espera del formulario de login
LOGIN_CONFIRM_TIMEOUT_MS = 60_000  # espera de la pantalla de reportes
MAX_TURNSTILE_ATTEMPTS = 3  # reintentos ante "La verificación falló"

# NOTA: NO se inyecta ningún script "stealth" sobre la página. Un chequeo
# empírico (ver diagnóstico) demostró que Chrome bajo Playwright ya expone
# un fingerprint idéntico al de un Chrome real: navigator.webdriver=false,
# plugins nativos (5), languages=es-AR y chrome.runtime=undefined. Parchear
# esos valores introducía justo las inconsistencias (propiedades propias
# con getters JS sin "native code") que Cloudflare detecta como bot.

# El widget está presente si hay iframe de challenges.cloudflare.com, el
# input oculto con la respuesta, o el contenedor data-sitekey/.cf-turnstile.
TURNSTILE_PRESENT_JS = (
    "() => Boolean(document.querySelector("
    "\"iframe[src*='challenges.cloudflare.com'], "
    "input[name='cf-turnstile-response'], "
    "textarea[name='cf-turnstile-response'], "
    "[data-sitekey], .cf-turnstile\"))"
)

# Resolución exitosa: el input de respuesta tiene token, o el widget ya
# no existe en el DOM (integraciones que lo remueven al completar).
TURNSTILE_SOLVED_JS = """() => {
  const token = document.querySelector(
    "input[name='cf-turnstile-response'], textarea[name='cf-turnstile-response']"
  );
  if (token) {
    return Boolean(token.value);
  }
  const widget = document.querySelector(
    "iframe[src*='challenges.cloudflare.com'], [data-sitekey], .cf-turnstile"
  );
  return !widget;
}"""

# Estado del input de respuesta, para diagnóstico.
TURNSTILE_TOKEN_STATE_JS = """() => {
  const el = document.querySelector(
    "input[name='cf-turnstile-response'], textarea[name='cf-turnstile-response']"
  );
  if (!el) return 'sin input de token';
  return el.value ? 'input de token CON valor' : 'input de token VACIO';
}"""

# El modo no-interactivo se resuelve solo en pocos segundos (como en un
# Chrome normal); pasado este plazo sin resolverse, se intenta un click
# automático en el checkbox "Soy humano" (modo interactivo).
AUTOCLICK_AFTER_MS = 10_000

# Captura de pantalla guardada cuando la solución falla (se sobreescribe).
DIAG_SCREENSHOT_PATH = SIIF_PROFILE_DIR.parent / "turnstile_diag.png"


# --------------------------------------------------
async def _wait_for_turnstile_widget(page: Page) -> bool:
    """Espera a que el widget de Cloudflare aparezca en la página.

    Returns:
        True si hay un widget Turnstile, False si la página no exige
        verificación (compatible con futuras retiradas del desafío).
    """
    try:
        await page.wait_for_function(TURNSTILE_PRESENT_JS, timeout=TURNSTILE_DETECT_MS)
        return True
    except PlaywrightTimeoutError:
        return False


# --------------------------------------------------
def _cp(texto: str) -> str:
    """Sanitiza texto para la consola Windows (cp1252) sin romper prints."""
    return texto.encode("cp1252", errors="replace").decode("cp1252")


# Huella de GPU: Cloudflare compara el renderer del bot (p.ej. SwiftShader
# por software) con el de un Chrome normal con GPU dedicada/integrada.
FINGERPRINT_DIAG_JS = """async () => {
  const out = {};
  try {
    const gl = document.createElement('canvas').getContext('webgl');
    if (!gl) {
      out.webgl = 'contexto webgl nulo';
    } else {
      const dbg = gl.getExtension('WEBGL_debug_renderer_info');
      out.webgl = dbg
        ? String(gl.getParameter(dbg.UNMASKED_RENDERER_WEBGL))
        : String(gl.getParameter(gl.RENDERER));
    }
  } catch (e) {
    out.webgl = 'error: ' + e;
  }
  try {
    if (navigator.gpu) {
      const adapter = await navigator.gpu.requestAdapter();
      out.webgpu = adapter && adapter.info
        ? [adapter.info.vendor, adapter.info.architecture, adapter.info.description]
            .filter(Boolean).join(' | ')
        : 'sin adapter';
    } else {
      out.webgpu = 'navigator.gpu ausente';
    }
  } catch (e) {
    out.webgpu = 'error: ' + e;
  }
  return out;
}"""


# --------------------------------------------------
async def _diag_turnstile_state(page: Page) -> None:
    """Registra el estado real del widget cuando la solución NO se logra.

    Se emite SIEMPRE (a diferencia del chequeo de fallo, que depende del
    texto visible): renderer GPU, frames de Cloudflare, HTML del widget,
    estado del token y una captura de pantalla del momento del fallo,
    para poder distinguir un rechazo por bot de un problema de red/perfil
    a partir de la terminal.
    """
    try:
        fingerprint = await page.evaluate(FINGERPRINT_DIAG_JS)
        print(
            f"DIAG: renderer webgl={fingerprint.get('webgl')} | "
            f"webgpu={fingerprint.get('webgpu')}"
        )
    except PlaywrightError as exc:
        print(f"DIAG: no se pudo medir la huella de GPU: {exc}")

    try:
        token_state = await page.evaluate(TURNSTILE_TOKEN_STATE_JS)
        print(f"DIAG: {token_state}")
    except PlaywrightError as exc:
        print(f"DIAG: no se pudo leer el token de Turnstile: {exc}")

    try:
        DIAG_SCREENSHOT_PATH.parent.mkdir(parents=True, exist_ok=True)
        await page.screenshot(path=str(DIAG_SCREENSHOT_PATH))
        print(f"DIAG: captura del fallo guardada en: {DIAG_SCREENSHOT_PATH}")
    except PlaywrightError as exc:
        print(f"DIAG: no se pudo guardar la captura: {exc}")

    challenge_frames = [
        frame
        for frame in page.frames
        if "cloudflare" in (frame.url or "") or "turnstile" in (frame.url or "")
    ]
    if not challenge_frames:
        print(
            "DIAG: sin frames de Cloudflare - el widget no cargo o ya fue "
            "removido del DOM."
        )
    for frame in challenge_frames:
        url = _cp((frame.url or "")[:200])
        try:
            cuerpo = await frame.locator("body").inner_text(timeout=2_000)
            cuerpo = _cp(unicodedata.normalize("NFC", cuerpo).lower()[:300])
            html = await frame.locator("body").inner_html(timeout=2_000)
            html = _cp(unicodedata.normalize("NFC", html)[:600])
            print(f"DIAG: frame={url}")
            print(f"DIAG: widget texto: {cuerpo or '(vacio)'}")
            print(f"DIAG: widget html: {html or '(vacio)'}")
        except (PlaywrightTimeoutError, PlaywrightError):
            print(f"DIAG: frame={url} (sin body legible)")


# --------------------------------------------------
async def _turnstile_failed(page: Page) -> bool:
    """Detecta el estado "La verificación falló" dentro del iframe de
    Cloudflare (Playwright puede leer frames cross-origin vía page.frames).

    El texto se normaliza a NFC antes de comparar: una "o" con acento
    combinante no coincide con "o" precompuesto si no se normaliza.

    Returns:
        True si el widget mostró un error de verificación.
    """
    for frame in page.frames:
        frame_url = frame.url or ""
        if "cloudflare" not in frame_url and "turnstile" not in frame_url:
            continue
        try:
            body_text = await frame.locator("body").inner_text(timeout=2_000)
        except (PlaywrightTimeoutError, PlaywrightError):
            # El frame sigue cargando o fue descartado por una recarga:
            # se vuelve a chequear en la próxima pasada del bucle.
            continue
        texto = unicodedata.normalize("NFC", body_text).lower()
        if "fall" in texto or "failed" in texto or "error" in texto:
            return True
    return False


# --------------------------------------------------
async def _attempt_turnstile_click(page: Page) -> bool:
    """Click automático en el checkbox "Soy humano" (modo interactivo).

    Si el modo no-interactivo no se resolvió en ``AUTOCLICK_AFTER_MS``,
    se asume que el widget pide interacción. El click se emite vía CDP
    (Input domain), por lo que llega a la página como un evento confiable
    equivalente al de un usuario.

    Returns:
        True si se realizó algún click, False si no se encontró el widget.
    """
    for frame in page.frames:
        frame_url = frame.url or ""
        if "cloudflare" not in frame_url and "turnstile" not in frame_url:
            continue
        try:
            checkbox = frame.locator("input[type='checkbox']")
            if await checkbox.count() > 0:
                await checkbox.first.click(timeout=3_000)
                print("INFO: click automatico en el checkbox de Turnstile.")
                return True
        except (PlaywrightTimeoutError, PlaywrightError):
            # No había checkbox visible o ya desapareció: se prueba la
            # posición habitual del checkbox dentro del widget (300x65).
            pass
        try:
            await frame.locator("body").click(
                position={"x": 30, "y": 32}, timeout=3_000
            )
            print(
                "INFO: click automatico en la zona del checkbox de Turnstile."
            )
            return True
        except (PlaywrightTimeoutError, PlaywrightError):
            print(
                "AVISO: no se pudo hacer click automatico en el widget "
                "(hacelo a mano en la ventana de Chrome)."
            )
            return False
    print("AVISO: no se encontro el widget de Turnstile para el click.")
    return False


# --------------------------------------------------
async def _wait_for_turnstile_solution(
    page: Page, timeout_ms: int = TURNSTILE_TIMEOUT_MS
) -> bool:
    """Espera a que el desafío de Cloudflare quede resuelto.

    El usuario puede hacer click en "Soy humano" en la ventana de Chrome;
    el bot espera con rebanadas de ``TURNSTILE_POLL_MS`` y aborta antes si
    detecta el estado "La verificación falló" (para reintentar con una
    recarga de la página).

    Returns:
        True si el widget quedó resuelto, False si falló o se agotó el
        tiempo disponible.
    """
    total_slices = max(1, timeout_ms // TURNSTILE_POLL_MS)
    elapsed_ms = 0
    auto_click_done = False
    for _ in range(total_slices):
        try:
            await page.wait_for_function(
                TURNSTILE_SOLVED_JS, timeout=TURNSTILE_POLL_MS
            )
            return True
        except (PlaywrightTimeoutError, PlaywrightError):
            # Rebanada agotada o el contexto se recargó: se sigue
            # chequeando hasta agotar el tiempo total.
            if await _turnstile_failed(page):
                await _diag_turnstile_state(page)
                return False
            elapsed_ms += TURNSTILE_POLL_MS
            if not auto_click_done and elapsed_ms >= AUTOCLICK_AFTER_MS:
                auto_click_done = True
                await _attempt_turnstile_click(page)
    # Se agotó el tiempo sin resolver (y sin detectar texto de error):
    # se registra el estado real para diagnóstico.
    await _diag_turnstile_state(page)
    return False


# --------------------------------------------------
async def _launch_chrome() -> tuple[subprocess.Popen, int]:
    """Lanza Chrome manualmente (SIN los ~35 switches de Playwright).

    Es idéntico a la apertura que hace un usuario a mano: por eso
    Cloudflare resuelve el desafío solo (validado empíricamente con este
    mismo perfil y sin automatización). Playwright NO arranca el navegador:
    solo se adjunta después por ``connect_over_cdp``.

    Usa ``--remote-debugging-port=0`` (puerto efímero) para evitar
    conflictos; Chrome informa el puerto real en ``DevToolsActivePort``.

    Returns:
        Tupla (proceso de Chrome, puerto CDP).
    """
    SIIF_PROFILE_DIR.mkdir(parents=True, exist_ok=True)
    port_file = SIIF_PROFILE_DIR / "DevToolsActivePort"
    try:
        # Puerto de la corrida anterior: si queda, engañaría la espera.
        port_file.unlink(missing_ok=True)
    except OSError as exc:
        print(f"AVISO: no se pudo limpiar el puerto previo: {exc}")

    process = subprocess.Popen(
        [
            CHROME_PATH,
            f"--user-data-dir={SIIF_PROFILE_DIR}",
            "--remote-debugging-port=0",
            # INDISPENSABLE: bajo CDP Chrome expone navigator.webdriver=true
            # (medido empíricamente) y Cloudflare rechaza el widget.
            "--disable-blink-features=AutomationControlled",
            # Silencia el banner cosmético por la bandera anterior.
            "--test-type",
            "--no-first-run",
            "--no-default-browser-check",
            "--start-maximized",
            # SIIF abre pestañas/ventanas nuevas con window.open (p.ej. la
            # ventana de reportes que consume go_to_reports() vía
            # expect_page, o determinados enlaces del sistema). Sin este
            # flag Chrome las bloquea y habría que permitirlas a mano en
            # cada perfil nuevo. Es el perfil dedicado del bot, no el
            # Chrome personal del usuario.
            "--disable-popup-blocking",
            SIIF_URL,
        ]
    )

    poll_seconds = CHROME_POLL_INTERVAL_MS / 1000
    max_tries = CHROME_STARTUP_TIMEOUT_MS // CHROME_POLL_INTERVAL_MS

    # 1) Esperar el archivo con el puerto (Chrome lo escribe al iniciar)
    for _ in range(max_tries):
        if port_file.exists():
            break
        if process.poll() is not None:
            raise RuntimeError(
                "Chrome se cerró al iniciar: hay otra ventana del bot o "
                "de Chrome usando el perfil. Cerrala y volvé a ejecutar."
            )
        await asyncio.sleep(poll_seconds)
    else:
        process.terminate()
        raise RuntimeError(
            "Chrome no publicó el puerto de depuración "
            "(DevToolsActivePort) a tiempo."
        )

    try:
        port = int(port_file.read_text(encoding="ascii").splitlines()[0])
    except (OSError, ValueError) as exc:
        process.terminate()
        raise RuntimeError(f"Archivo DevToolsActivePort ilegible: {exc}") from exc

    # 2) Esperar a que el servidor CDP responda en 127.0.0.1
    async with httpx.AsyncClient() as client:
        for _ in range(max_tries):
            if process.poll() is not None:
                raise RuntimeError(
                    "Chrome se cerró antes de levantar el puerto de "
                    "depuración. Cerrá ventanas previas del bot y reintentá."
                )
            try:
                response = await client.get(
                    f"http://127.0.0.1:{port}/json/version", timeout=1.0
                )
                if response.status_code == 200:
                    return process, port
            except httpx.RequestError:
                # Todavía no acepta conexiones: se reintenta en la
                # próxima pasada del bucle.
                pass
            await asyncio.sleep(poll_seconds)

    process.terminate()
    raise RuntimeError("Chrome no levantó el servidor de depuración (CDP).")


# --------------------------------------------------
async def _sign_in(page: Page, username: str, password: str) -> None:
    """Navega al SIIF, espera la resolución de Cloudflare y valida el login.

    Raises:
        RuntimeError: si la verificación falló tras los reintentos o si el
            login no se completó (credenciales inválidas / desafío pendiente).
    """
    attempt = 0
    while True:
        attempt += 1
        # La pestaña ya abrió en el SIIF con el lanzamiento manual: solo
        # se navega si quedó en otra URL (no recargar preserva el estado
        # del desafío que pudo resolverse antes de adjuntar el CDP).
        if not page.url.startswith(SIIF_ORIGIN):
            await page.goto(SIIF_URL)

        # Esperamos a que el primer input esté listo e interactuable y
        # completamos las credenciales ANTES del captcha (misma UX que el
        # login manual: el usuario ve usuario y contraseña ya cargados).
        input_user = page.locator("id=pt1:it1::content")
        await input_user.wait_for(state="visible", timeout=LOGIN_FORM_TIMEOUT_MS)
        await input_user.fill(username)
        input_pass = page.locator("id=pt1:it2::content")
        await input_pass.wait_for(state="visible")
        await input_pass.fill(password)

        # Cloudflare: esperar la resolución ANTES de clickear "Acceder"
        if await _wait_for_turnstile_widget(page):
            print(
                "ATENCION: Cloudflare requiere verificacion humana - hace "
                "click en 'Soy humano' en la ventana de Chrome. El bot "
                f"espera hasta {TURNSTILE_TIMEOUT_MS // 1000} segundos..."
            )
            if not await _wait_for_turnstile_solution(page):
                if attempt >= MAX_TURNSTILE_ATTEMPTS:
                    raise RuntimeError(
                        "La verificación de Cloudflare ('Soy humano') sigue "
                        f"fallando tras {MAX_TURNSTILE_ATTEMPTS} intentos. "
                        "Cerrá la ventana de Chrome, revisá que no haya "
                        "extensiones o VPN bloqueando challenge.cloudflare.com "
                        "y volvé a ejecutar."
                    )
                print(
                    "AVISO: La verificacion fallo "
                    f"(intento {attempt}/{MAX_TURNSTILE_ATTEMPTS}). "
                    "Recargando la pagina..."
                )
                continue

        # Login con credenciales
        btn_connect = page.locator("id=pt1:cb1")
        await btn_connect.click()
        await page.wait_for_load_state("networkidle")

        # Confirmación explícita del login: sin esto, un fallo silencioso
        # recién se vería en go_to_reports() con un timeout poco claro.
        btn_reports = page.locator("id=pt1:cb12")
        try:
            await btn_reports.wait_for(
                state="visible", timeout=LOGIN_CONFIRM_TIMEOUT_MS
            )
        except PlaywrightTimeoutError as exc:
            raise RuntimeError(
                "El login en SIIF no llegó a la pantalla de reportes: "
                "verificá credenciales y que la verificación de Cloudflare "
                "esté resuelta, y volvé a ejecutar."
            ) from exc
        return


# --------------------------------------------------
async def login(
    username: str, password: str, playwright: Playwright = None, headless: bool = False
) -> ConnectSIIF:
    if playwright is None:
        playwright = await async_playwright().start()
    if headless:
        # Sin emojis en print(): la consola Windows (cp1252) no los
        # soporta y lanzaría UnicodeEncodeError en plena ejecución.
        print(
            "INFO: El SIIF tras Cloudflare requiere interfaz grafica, "
            "se ignora headless=True."
        )

    # 1) Chrome se lanza a mano (apertura idéntica a la de un usuario;
    #    validado empíricamente: en ese modo el desafío se resuelve solo).
    chrome_process, port = await _launch_chrome()

    # 2) Playwright solo se ADJUNTA por CDP; no controla el arranque ni
    #    inyecta sus switches por defecto.
    try:
        browser = await playwright.chromium.connect_over_cdp(
            f"http://127.0.0.1:{port}"
        )
    except PlaywrightError as exc:
        if chrome_process.poll() is None:
            chrome_process.terminate()
        raise RuntimeError(
            "No se pudo adjuntar Playwright a Chrome por CDP."
        ) from exc

    context = (
        browser.contexts[0] if browser.contexts else await browser.new_context()
    )

    # Elegir la pestaña del SIIF abierta por el lanzamiento manual
    home_page: Page = None
    for opened_page in context.pages:
        if opened_page.url.startswith(SIIF_ORIGIN):
            home_page = opened_page
            break
    if home_page is None:
        home_page = (
            context.pages[0] if context.pages else await context.new_page()
        )

    connect = ConnectSIIF(
        browser=browser,
        context=context,
        home_page=home_page,
        chrome_process=chrome_process,
    )
    try:
        await _sign_in(page=home_page, username=username, password=password)
    except BaseException:
        await close(connect)
        raise

    return connect


# --------------------------------------------------
async def go_to_reports(connect: ConnectSIIF) -> None:
    # La pestaña de reportes ya quedó abierta al encadenar varios reportes
    # en la misma sesión (p.ej. rcg01 -> rpa03g -> rfondos04): una segunda
    # apertura cuelga/timeout en SIIF. Solo se navega si no hay pestaña.
    if connect.reports_page is not None and not connect.reports_page.is_closed():
        return
    try:
        btn_reports = connect.home_page.locator("id=pt1:cb12")
        await btn_reports.wait_for()
        await btn_reports.click()
        await connect.home_page.wait_for_load_state("networkidle")
        # New Tab generated
        async with connect.context.expect_page() as new_page_info:
            btn_ver_reportes = connect.home_page.locator("id=pt1:cb14")
            await btn_ver_reportes.wait_for()
            await btn_ver_reportes.click()  # Opens a new tab
        connect.reports_page = await new_page_info.value
    except Exception as e:
        print(f"Ocurrio un error: {e}")
        await logout(connect)
        raise RuntimeError(
            f"No se pudo acceder a la sección de reportes del SIIF: {e}"
        ) from e


# --------------------------------------------------
async def go_back_to_reports_list(connect: ConnectSIIF) -> None:
    try:
        btn_volver = connect.reports_page.locator("xpath=//div[@id='pt1:btnVolver']")
        await btn_volver.click()
        await connect.reports_page.wait_for_load_state("networkidle")
    except Exception as e:
        print(f"Ocurrio un error: {e}")
        await logout(connect)
        raise RuntimeError(
            f"No se pudo volver a la lista de reportes del SIIF: {e}"
        ) from e


# --------------------------------------------------
async def read_xls_file(file_path: Path) -> pd.DataFrame:
    """Read xls file"""
    try:
        with open(file_path, "rb") as f:
            file_bytes = f.read()
        # Convertir a DataFrame en memoria
        df = pd.read_excel(
            io.BytesIO(file_bytes),
            index_col=None,
            header=None,
            na_filter=False,
            dtype=str,
        )
        df.columns = [str(x) for x in range(df.shape[1])]
        return df

    except Exception as e:
        print(f"Error al leer el archivo: {e}")
        return None


# --------------------------------------------------
async def close(connect: ConnectSIIF) -> None:
    """Cierra la sesión del bot: pestañas, conexión CDP y proceso Chrome.

    El cierre debe ser ORDENADO (nunca terminate directo): Chrome
    persiste las cookies de Cloudflare (cf_clearance) al salir limpio, y
    ese historial del dispositivo es lo que hace que el desafío se
    resuelva solo en las corridas siguientes. Idempotente.
    """
    if connect is None:
        return

    process = getattr(connect, "chrome_process", None)

    # 1) Cerrar las pestañas para que Chrome salga solo (flush de cookies)
    if connect.context is not None:
        for page in list(connect.context.pages):
            if process is not None and process.poll() is not None:
                break
            try:
                await page.close()
            except PlaywrightError as exc:
                print(f"AVISO: no se pudo cerrar una pestana: {exc}")
                break  # la conexión CDP ya murió

    # 2) Desconectar de CDP (solo si Chrome sigue vivo)
    if connect.browser is not None:
        if process is None or process.poll() is None:
            try:
                await connect.browser.close()
            except PlaywrightError as exc:
                print(f"AVISO: no se pudo desconectar de CDP: {exc}")
        connect.browser = None

    # 3) Esperar la salida ordenada; si no sale, terminarlo como último
    #    recurso (async, sin bloquear el event loop).
    if process is None:
        return
    for _ in range(25):  # hasta ~5 segundos
        if process.poll() is not None:
            return
        await asyncio.sleep(0.2)
    process.terminate()
    print("AVISO: Chrome no salio solo y fue terminado.")


# --------------------------------------------------
async def logout(connect: ConnectSIIF) -> None:
    """Cierra la sesión en SIIF y libera la ventana de Chrome del bot."""
    try:
        # NOTA: BrowserContext NO tiene is_closed() en Playwright (solo
        # Browser y Page). Se hace el click directo y se captura cualquier
        # PlaywrightError (incluye timeout y conexión CDP ya cerrada).
        if connect.context is not None and connect.home_page is not None:
            try:
                btn_logout = connect.home_page.locator("id=pt1:pt_np1:pt_cni1")
                await btn_logout.click()
                await connect.home_page.wait_for_load_state("networkidle")
            except PlaywrightError as exc:
                # La sesión pudo haber caído; se registra y de todos modos
                # se libera el navegador para no dejar el perfil bloqueado.
                print(f"AVISO: No se pudo cerrar la sesion en SIIF: {exc}")
    finally:
        await close(connect)


# --------------------------------------------------
@dataclass
class SIIFReportManager(ABC):
    siif: ConnectSIIF = None
    download: Download = None
    df: pd.DataFrame = None
    clean_df: pd.DataFrame = None

    # --------------------------------------------------
    async def login(
        self, username: str, password: str, playwright: Playwright, headless: bool
    ) -> ConnectSIIF:
        self.siif = await login(
            username=username,
            password=password,
            playwright=playwright,
            headless=headless,
        )
        return self.siif

    # --------------------------------------------------
    async def go_to_reports(self) -> None:
        await go_to_reports(connect=self.siif)

    # --------------------------------------------------
    @abstractmethod
    async def go_to_specific_report(self) -> None:
        """Go to specific report"""
        pass

    # --------------------------------------------------
    @abstractmethod
    async def download_report(
        self, ejercicio: str = str(dt.datetime.now().year)
    ) -> Download:
        """Download report from SIIF"""
        pass

    # --------------------------------------------------
    async def go_back_to_reports_list(self) -> None:
        await go_back_to_reports_list(connect=self.siif)

    # --------------------------------------------------
    @abstractmethod
    async def process_dataframe(self, dataframe: pd.DataFrame = None) -> pd.DataFrame:
        """ "Transform read xls file"""
        pass

    # --------------------------------------------------
    async def read_xls_file(self, file_path: Path = None) -> pd.DataFrame:
        """Read xls file"""
        try:
            if file_path is None:
                if self.download is None:
                    raise ValueError(
                        "No se ha leído el archivo. 'self.download' es None."
                    )
                file_path = await self.download.path()
            self.df = await read_xls_file(file_path=file_path)
            return self.df

        except Exception as e:
            print(f"Error al leer el archivo: {e}")
            return None

    # --------------------------------------------------
    async def save_xls_file(self, save_path: Path, file_name: str) -> None:
        """Save xls file"""
        try:
            # Wait for the download process to complete and save the downloaded file somewhere
            if self.download is None:
                raise ValueError(
                    "No se ha descargado ningún archivo. 'self.download' es None."
                )

            # Definir la ruta de guardado
            file_path = os.path.join(save_path, file_name)

            # Si el archivo ya existe, eliminarlo antes de guardar el nuevo
            if os.path.isfile(file_path):
                os.remove(file_path)

            # Guardar el archivo descargado
            await self.download.save_as(file_path)
            print(f"Reporte descargado en: {file_path}")
        except Exception as e:
            print(f"Error al descargar el reporte: {e}")
            # await self.logout()

    # --------------------------------------------------
    async def select_report_module(self, module: ReportCategory) -> None:
        try:
            await self.siif.reports_page.click(
                "xpath=//select[@id='pt1:socModulo::content']"
            )
            cmb_modulo = self.siif.reports_page.locator(
                "xpath=//select[@id='pt1:socModulo::content']"
            )
            await cmb_modulo.wait_for(state="visible")
            await cmb_modulo.select_option(value=module.value)
            await self.siif.reports_page.wait_for_load_state("networkidle")

        except Exception as e:
            print(f"Error al seleccionar el módulo de reportes: {e}")

    # --------------------------------------------------
    async def select_specific_report_by_id(self, report_id: str) -> None:
        try:
            input_filter = self.siif.reports_page.locator(
                "input[id='_afrFilterpt1_afr_pc1_afr_tableReportes_afr_c1::content']"
            )
            await input_filter.wait_for(state="visible")
            await input_filter.clear()
            await input_filter.fill(report_id)
            await input_filter.press("Enter")
            btn_siguiente = self.siif.reports_page.locator(
                "div[id='pt1:pc1:btnSiguiente']"
            )
            await self.siif.reports_page.wait_for_load_state("networkidle")
            await btn_siguiente.click()
        except Exception as e:
            print(f"Error al seleccionar el módulo de reportes: {e}")

    # --------------------------------------------------
    async def logout(self) -> None:
        await logout(connect=self.siif)


# --------------------------------------------------
async def main():
    """Make a jazz noise here"""

    args = get_args()

    async with async_playwright() as p:
        connect_siif = await login(
            args.username, args.password, playwright=p, headless=False
        )
        await go_to_reports(connect=connect_siif)
        await logout(connect=connect_siif)


# --------------------------------------------------
if __name__ == "__main__":
    asyncio.run(main())
    # From /invico_streamlit
    # poetry run python -m src.automation.siif.connect_siif
