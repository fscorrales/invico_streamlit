#!/usr/bin/env python3
"""
Author : Fernando Corrales <fscpython@gmail.com>
Date   : 21-feb-2026
Purpose: Read, process and write SGO's Listado de Obras report
"""

__all__ = ["ListadoObras"]

import argparse
import asyncio
import inspect
import os
from pathlib import Path
from typing import List

import numpy as np
import pandas as pd
from playwright.async_api import Download, Page, async_playwright

from src.constants.endpoints import Endpoints
from src.services import post_request
from src.utils import sanitize_dataframe_for_json

from .connect_sgo import ReportCategory, SGOReportManager

# Timeouts (segundos): el SGO es lento y el boton "Exportar Completo"
# demora bastante en generar y descargar el Excel con todas las obras.
EXPORT_TIMEOUT: int = 120
DOWNLOAD_TIMEOUT: int = 600


# --------------------------------------------------
def get_args() -> argparse.Namespace:
    """Get command-line arguments"""

    parser = argparse.ArgumentParser(
        description="Read, process and write SGO's Listado de Obras report",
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

    parser.add_argument(
        "-d",
        "--download",
        help="Download report from SGO (Exportar Completo)",
        action="store_true",
    )

    parser.add_argument(
        "--sync",
        help="POST the processed report to the backend /sgo/listadoObras",
        action="store_true",
    )

    parser.add_argument(
        "--headless", help="Run browser in headless mode", action="store_true"
    )

    parser.add_argument(
        "-f",
        "--file",
        metavar="xls_file",
        default=None,
        type=str,
        help="SGO's Listado de Obras .xlsx report path (offline mode)",
    )

    args = parser.parse_args()

    if args.username is None or args.password is None:
        from ...config import settings

        args.username = settings.SGO_USERNAME
        args.password = settings.SGO_PASSWORD
        if args.username is None or args.password is None:
            parser.error("Both --username and --password are required.")

    if args.file and args.download:
        parser.error("You cannot use --file and --download together. Choose one.")
    if not args.file and not args.download:
        parser.error("You must use --download or --file. Choose one.")
    if args.sync and not args.download:
        parser.error("--sync requires --download (there is nothing to upload).")

    return args


# --------------------------------------------------
class ListadoObras(SGOReportManager):
    # --------------------------------------------------
    async def download_and_process_report(self) -> pd.DataFrame:
        """Download and process the full Listado de Obras report."""
        await self.go_to_specific_report()
        self.download = await self.download_report()
        if self.download is None:
            raise ValueError("No se pudo descargar el reporte Listado de Obras.")
        await self.read_xls_file()
        return await self.process_dataframe()

    # --------------------------------------------------
    def sync_to_backend(self) -> dict:
        """POST del DataFrame procesado al backend (snapshot completo).

        Cada sincronizacion reemplaza la coleccion ``sgo_listado_obras``
        en el backend (el reporte es el listado completo de obras).
        """
        if self.clean_df is None or self.clean_df.empty:
            raise ValueError(
                "No hay datos procesados para sincronizar. Ejecuta "
                "download_and_process_report() antes de sync_to_backend()."
            )
        json_data = sanitize_dataframe_for_json(self.clean_df).to_dict(
            orient="records"
        )
        return post_request(Endpoints.SGO_LISTADO_OBRAS.value, json_body=json_data)

    # --------------------------------------------------
    async def go_to_specific_report(self) -> None:
        await self.go_to_report(report=ReportCategory.ListadoObras)

    # --------------------------------------------------
    async def download_report(self) -> Download:
        """Click en 'Exportar Completo' y espera larga de la descarga."""
        self.download = None
        page = self.sgo.reports_page or self.sgo.home_page

        # El SGO no expone IDs estables en los botones de exportacion:
        # se busca por texto, tolerando button / a / input[value].
        btn_export_completo = page.locator(
            "button:has-text('Exportar Completo'), "
            "a:has-text('Exportar Completo'), "
            "input[value='Exportar Completo']"
        ).first
        await btn_export_completo.wait_for(
            state="visible", timeout=EXPORT_TIMEOUT * 1000
        )

        # Listeners a nivel de contexto: la descarga puede llegar directa
        # o desde una ventana emergente (context.on cubre todas las
        # pestanas del contexto).
        loop = asyncio.get_running_loop()
        download_future: "asyncio.Future[Download]" = loop.create_future()
        popup_pages: List[Page] = []

        def on_download(download: Download) -> None:
            if not download_future.done():
                download_future.set_result(download)

        def on_new_page(new_page: Page) -> None:
            popup_pages.append(new_page)
            new_page.on("download", on_download)

        self.sgo.context.on("page", on_new_page)
        self.sgo.context.on("download", on_download)
        try:
            await btn_export_completo.click()

            # SGO tarda bastante en generar el Excel completo: se espera
            # con un timeout largo en lugar de networkidle (la pagina
            # sigue haciendo trafico mientras arma el reporte).
            try:
                self.download = await asyncio.wait_for(
                    download_future, timeout=DOWNLOAD_TIMEOUT
                )
            except asyncio.TimeoutError:
                raise TimeoutError(
                    "La descarga del Listado de Obras no se inicio dentro "
                    f"de los {DOWNLOAD_TIMEOUT} segundos."
                ) from None

            # Si se abrio una ventana emergente y redirigio al login, la
            # sesion expiro durante la generacion del reporte.
            for popup_page in popup_pages:
                if "login" in popup_page.url.lower():
                    raise RuntimeError(
                        "La sesion expiro al intentar generar el Listado "
                        "de Obras en SGO."
                    )
            return self.download
        finally:
            self.sgo.context.remove_listener("page", on_new_page)
            self.sgo.context.remove_listener("download", on_download)
            for popup_page in popup_pages:
                if not popup_page.is_closed():
                    await popup_page.close()


# --------------------------------------------------
    async def process_dataframe(self, dataframe: pd.DataFrame = None) -> pd.DataFrame:
        """ "Transform read xls file" """
        if dataframe is None:
            if self.df is None:
                raise ValueError(
                    "No se ha leido ningun archivo: 'self.df' es None. "
                    "Ejecuta read_xls_file() antes de process_dataframe()."
                )
            df = self.df.copy()
        else:
            df = dataframe.copy()

        df = df.iloc[4:, :]

        df = df.rename(
            {
                "0": "cod_obra",
                "1": "mes_basico_obra",
                "2": "cod_contrato",
                "3": "obra",
                "4": "mes_basico_contrato",
                "5": "tipo_obra",
                "6": "localidad",
                "7": "contratista",
                "8": "activa",
                "9": "monto",
                "10": "monto_total",
                "11": "representante",
                "12": "operatoria",
                "13": "q_rubros",
                "14": "id_inspector",
                "15": "iniciador",
                "16": "estado",
                "17": "fecha_inicio",
                "18": "fecha_contrato",
                "19": "borrar",
                "20": "fecha_fin",
                "21": "plazo_est_dias",
                "22": "fecha_fin_est",
                "23": "plazo_ampl_est_dias",
                "24": "fecha_fin_ampl_est",
                "25": "avance_fis_real",
                "26": "avance_fciero_real",
                "27": "avance_fis_est",
                "28": "avance_fciero_est",
                "29": "monto_certificado",
                "30": "monto_certificado_obra",
                "31": "monto_pagado",
                "32": "borrar2",
                "33": "nro_ultimo_certif",
                "34": "nro_ultimo_certif_bc",
                "35": "mes_obra_certif",
                "36": "año_obra_certif",
                "37": "fecha_ultimo_certif",
                "38": "anticipo_acum",
                "39": "cant_anticipo",
                "40": "porc_anticipo",
                "41": "cant_certif_anticipo",
                "42": "fdo_reparo_acum",
                "43": "desc_fdo_reparo_acum",
                "44": "monto_redeterminado",
                "45": "nro_ultima_rederterminacion",
                "46": "mes_ultimo_basico",
                "47": "año_ultimo_basico",
                "48": "nro_ultima_medicion",
                "49": "mes_ultima_medicion",
                "50": "año_ultima_medicion",
            },
            axis="columns",
        )

        df[["mes_basico_obra", "año_basico_obra"]] = df[
            "mes_basico_obra"
        ].str.split(pat="/", n=1, expand=True)
        df["mes_basico_obra"] = df["mes_basico_obra"].astype(str)
        df["año_basico_obra"] = df["año_basico_obra"].astype(str)
        df["mes_basico_obra"] = (
            df["mes_basico_obra"].str.zfill(2) + "/" + df["año_basico_obra"]
        )
        df[["mes_basico_contrato", "año_basico_contrato"]] = df[
            "mes_basico_contrato"
        ].str.split(pat="/", n=1, expand=True)
        df["mes_basico_contrato"] = df["mes_basico_contrato"].astype(str)
        df["año_basico_contrato"] = df["año_basico_contrato"].astype(str)
        df["mes_basico_contrato"] = (
            df["mes_basico_contrato"].str.zfill(2) + "/" + df["año_basico_contrato"]
        )

        df["mes_obra_certif"] = np.where(
            df["mes_obra_certif"] != "",
            df["mes_obra_certif"].str.zfill(2) + "/" + df["año_obra_certif"],
            "",
        )
        df["mes_ultimo_basico"] = np.where(
            df["mes_ultimo_basico"] != "",
            df["mes_ultimo_basico"].str.zfill(2) + "/" + df["año_ultimo_basico"],
            "",
        )
        df["mes_ultima_medicion"] = np.where(
            df["mes_ultima_medicion"] != "",
            df["mes_ultima_medicion"].str.zfill(2) + "/" + df["año_ultima_medicion"],
            "",
        )

        df = df.drop(
            [
                "activa",
                "borrar",
                "borrar2",
                "año_obra_certif",
                "año_ultimo_basico",
                "año_ultima_medicion",
                "año_basico_obra",
                "año_basico_contrato",
            ],
            axis=1,
        )

        # Formateamos columnas
        to_numeric_cols = [
            "monto",
            "monto_total",
            "avance_fis_real",
            "avance_fciero_real",
            "avance_fis_est",
            "avance_fciero_est",
            "monto_certificado",
            "monto_certificado_obra",
            "monto_pagado",
            "anticipo_acum",
            "porc_anticipo",
            "fdo_reparo_acum",
            "desc_fdo_reparo_acum",
            "monto_redeterminado",
        ]
        df[to_numeric_cols] = df[to_numeric_cols].apply(pd.to_numeric)
        to_round_cols = [
            "avance_fis_real",
            "avance_fciero_real",
            "avance_fis_est",
            "avance_fciero_est",
            "anticipo_acum",
            "porc_anticipo",
        ]
        df[to_round_cols] = df[to_round_cols].apply(lambda x: x.round(4))

        to_date_cols = [
            "fecha_inicio",
            "fecha_fin",
            "fecha_contrato",
            "fecha_fin_est",
            "fecha_fin_ampl_est",
            "fecha_ultimo_certif",
        ]
        df[to_date_cols] = df[to_date_cols].apply(pd.to_datetime)

        self.clean_df = df
        return self.clean_df


# --------------------------------------------------
async def main():
    """Make a jazz noise here"""

    args = get_args()

    save_path = os.path.dirname(
        os.path.abspath(inspect.getfile(inspect.currentframe()))
    )

    async with async_playwright() as p:
        sgo = ListadoObras()
        try:
            await sgo.login(
                username=args.username,
                password=args.password,
                playwright=p,
                headless=args.headless,
            )
            if args.download:
                await sgo.download_and_process_report()
                await sgo.save_xls_file(
                    save_path=save_path, file_name="ListadoDeObras.xlsx"
                )
                print(sgo.df)
                print(sgo.clean_df)
                if args.sync:
                    print(sgo.sync_to_backend())
            else:
                await sgo.read_xls_file(Path(args.file))
                print(sgo.df)
                await sgo.process_dataframe()
                print(sgo.clean_df)
        finally:
            await sgo.logout()


# --------------------------------------------------
if __name__ == "__main__":
    asyncio.run(main())
    # From /invico_streamlit
    # poetry run python -m src.automation.sgo.listado_obras -d --sync