#!/usr/bin/env python3
"""

Author : Fernando Corrales <fscpython@gmail.com>

Date   : 21-feb-2026

Purpose: Connect to Sistema de Gestion de Obras (SGO) and download reports
"""

__all__ = [
    "ConnectSGO",
    "login",
    "logout",
    "go_to_report",
    "go_back_to_reports_list",
    "read_xls_file",
    "SGOReportManager",
]

import argparse
import asyncio
import io
import os
from abc import ABC, abstractmethod
from dataclasses import dataclass
from enum import Enum
from pathlib import Path

import pandas as pd
from playwright._impl._browser import Browser, BrowserContext, Page
from playwright.async_api import (
    Download,
    Playwright,
    async_playwright,
)
from playwright.async_api import TimeoutError as PlaywrightTimeoutError

# --------------------------------------------------
# Constantes del login del SGO: NO requiere Cloudflare, es un login por
# formulario (ASP.NET MVC) que redirige a la grilla de obras.
SGO_URL = "https://obras.invico.gob.ar/Account/Login"
CHROME_PATH = r"C:\Program Files\Google\Chrome\Application\chrome.exe"
# El SGO es lento: tiempos de espera mas generosos que en los otros bots.
LOGIN_TIMEOUT_MS = 60_000
LISTADO_TIMEOUT_MS = 120_000


# --------------------------------------------------
def get_args() -> argparse.Namespace:
    """Get command-line arguments"""

    parser = argparse.ArgumentParser(
        description="Connect to SGO and download reports",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )

    parser.add_argument(
        "-u",
        "--username",
        help="Username for SGO access",
        metavar="username",
        type=str,
        default=None,
    )

    parser.add_argument(
        "-p",
        "--password",
        help="Password for SGO access",
        metavar="password",
        type=str,
        default=None,
    )

    args = parser.parse_args()

    if args.username is None or args.password is None:
        from ...config import settings

        args.username = settings.SGO_USERNAME
        args.password = settings.SGO_PASSWORD
        if args.username is None or args.password is None:
            parser.error("Both --username and --password are required.")

    return args


# --------------------------------------------------
@dataclass
class ConnectSGO:
    browser: Browser = None
    context: BrowserContext = None
    home_page: Page = None
    reports_page: Page = None


# --------------------------------------------------
class ReportCategory(str, Enum):
    """Secciones de reportes del SGO."""

    ListadoObras = "Listado de Obras"


# --------------------------------------------------
async def login(
    username: str, password: str, playwright: Playwright = None, headless: bool = False
) -> ConnectSGO:
    if playwright is None:
        playwright = await async_playwright().start()

    browser = await playwright.chromium.launch(
        executable_path=CHROME_PATH,
        headless=headless,
        args=["--start-maximized"],
    )
    context = await browser.new_context(no_viewport=True)
    page = await context.new_page()
    # El SGO es lento: timeout por defecto alto para todas las acciones.
    page.set_default_timeout(LOGIN_TIMEOUT_MS)

    try:
        "Open SGO webpage"
        await page.goto(SGO_URL)

        "Login with credentials"
        # Esperar a que el div de login este presente
        await page.wait_for_selector("//div[@class='login']")

        # Completar credenciales y presionar el boton de acceso
        await page.fill("//input[@id='UserName']", username)
        await page.fill("//input[@id='Password']", password)
        await page.click("//*[@id='formConEstilo']/form/button")

        # Espera a que el trafico de red se detenga y la grilla de obras
        # (landing tras el login) este visible con al menos una fila
        await page.wait_for_load_state("networkidle")
        await page.wait_for_selector("//*[@id='grillaObras']/tbody/tr[2]")

    except Exception as e:
        # Un login fallido no debe devolver un ConnectSGO invalido: se
        # cierra el navegador y se propaga el error.
        await browser.close()
        raise RuntimeError(f"No se pudo iniciar sesion en el SGO: {e}") from e

    return ConnectSGO(
        browser=browser, context=context, home_page=page, reports_page=None
    )


# --------------------------------------------------
async def go_to_report(connect: ConnectSGO, report: ReportCategory) -> None:
    """Asegura que la pagina activa muestre el reporte pedido.

    Tras el login el SGO aterriza en el Listado de Obras, por lo que
    normalmente no hay que navegar. Si el encabezado del reporte no
    aparece en la landing, se intenta por el menu 'Obras' del header.
    """
    if connect is None or connect.home_page is None:
        raise RuntimeError("No hay sesion activa en el SGO (connect es None).")

    page = connect.reports_page or connect.home_page
    connect.reports_page = page

    try:
        # Caso habitual: la landing ya es el Listado de Obras
        try:
            await page.wait_for_selector(
                f"text={report.value}", timeout=LISTADO_TIMEOUT_MS
            )
            await page.wait_for_load_state("networkidle")
            return
        except PlaywrightTimeoutError:
            # No aparecio el encabezado: se intenta navegar por el menu
            pass

        # Fallback: menu 'Obras' del header
        await page.click("//*[@id='header']//a[contains(normalize-space(.), 'Obras')]")
        await page.wait_for_load_state("networkidle")
        await page.wait_for_selector(f"text={report.value}", timeout=LISTADO_TIMEOUT_MS)
    except Exception as e:
        raise RuntimeError(
            f"No se pudo acceder al reporte '{report.value}' del SGO: {e}"
        ) from e


# --------------------------------------------------
async def go_back_to_reports_list(connect: ConnectSGO) -> None:
    """Vuelve/valida el listado de obras (la landing del SGO)."""
    if connect is None or connect.reports_page is None:
        return
    try:
        await connect.reports_page.wait_for_selector(
            "//*[@id='grillaObras']/tbody/tr[2]", timeout=LISTADO_TIMEOUT_MS
        )
    except PlaywrightTimeoutError as e:
        raise RuntimeError("La grilla de obras del SGO no volvio a cargarse.") from e


# --------------------------------------------------
async def read_xls_file(file_path: Path) -> pd.DataFrame:
    """Read xls/xlsx file downloaded from SGO.

    El contenido se lee via BytesIO para que pandas detecte el motor
    por sniffing (el temporal de Playwright no tiene extension).
    """
    with open(file_path, "rb") as f:
        file_bytes = f.read()
    df = pd.read_excel(
        io.BytesIO(file_bytes),
        index_col=None,
        header=None,
        na_filter=False,
        dtype=str,
    )
    df.columns = [str(x) for x in range(df.shape[1])]
    return df


# --------------------------------------------------
async def logout(connect: ConnectSGO) -> None:
    """Cierra la sesion en SGO y libera el navegador del bot."""
    if connect is None:
        return
    try:
        if connect.home_page is not None and not connect.home_page.is_closed():
            # 1. Abrir el menu de usuario del header
            await connect.home_page.click("//*[@id='header']/ul[2]/li/div")
            # 2. Clic en 'Desconectar'
            await connect.home_page.click("//*[@id='header']/ul[2]/li/div/ul/li[3]/a")
            # 3. Esperar la pagina de login para confirmar el logout
            await connect.home_page.wait_for_selector("//div[@class='login']")
            print("Sesion cerrada en el SGO.")
    except Exception as e:
        # La sesion pudo haber caido: se registra el motivo y de todos
        # modos se libera el navegador (mismo patron que SIIF/SGV).
        print(f"AVISO: no se pudo cerrar la sesion en el SGO: {e}")
    finally:
        if connect.browser is not None:
            await connect.browser.close()


# --------------------------------------------------
@dataclass
class SGOReportManager(ABC):
    sgo: ConnectSGO = None
    download: Download = None
    df: pd.DataFrame = None
    clean_df: pd.DataFrame = None

    # --------------------------------------------------
    async def login(
        self, username: str, password: str, playwright: Playwright, headless: bool
    ) -> ConnectSGO:
        self.sgo = await login(
            username=username,
            password=password,
            playwright=playwright,
            headless=headless,
        )
        return self.sgo

    # --------------------------------------------------
    async def go_to_report(self, report: ReportCategory) -> None:
        await go_to_report(connect=self.sgo, report=report)

    # --------------------------------------------------
    @abstractmethod
    async def go_to_specific_report(self) -> None:
        """Go to specific report"""
        pass

    # --------------------------------------------------
    @abstractmethod
    async def download_report(self) -> Download:
        """Download report from SGO"""
        pass

    # --------------------------------------------------
    async def go_back_to_reports_list(self) -> None:
        await go_back_to_reports_list(connect=self.sgo)

    # --------------------------------------------------
    @abstractmethod
    async def process_dataframe(self, dataframe: pd.DataFrame = None) -> pd.DataFrame:
        """ "Transform read xls file" """
        pass

    # --------------------------------------------------
    async def read_xls_file(self, file_path: Path = None) -> pd.DataFrame:
        """Read xls file"""
        if file_path is None:
            if self.download is None:
                raise ValueError(
                    "No se ha descargado ningun archivo. 'self.download' es None."
                )
            file_path = await self.download.path()
        self.df = await read_xls_file(file_path=file_path)
        return self.df

    # --------------------------------------------------
    async def save_xls_file(self, save_path: Path, file_name: str) -> None:
        """Save xls file"""
        if self.download is None:
            raise ValueError(
                "No se ha descargado ningun archivo. 'self.download' es None."
            )

        file_path = os.path.join(save_path, file_name)
        if os.path.isfile(file_path):
            os.remove(file_path)

        await self.download.save_as(file_path)
        print(f"Reporte descargado en: {file_path}")

    # --------------------------------------------------
    async def logout(self) -> None:
        await logout(connect=self.sgo)
        self.sgo = None


# --------------------------------------------------
async def main():
    """Make a jazz noise here"""

    args = get_args()

    async with async_playwright() as p:
        connect_sgo = await login(
            args.username, args.password, playwright=p, headless=False
        )
        await go_to_report(connect=connect_sgo, report=ReportCategory.ListadoObras)
        await logout(connect=connect_sgo)


# --------------------------------------------------
if __name__ == "__main__":
    asyncio.run(main())
    # From /invico_streamlit
    # poetry run python -m src.automation.sgo.connect_sgo
