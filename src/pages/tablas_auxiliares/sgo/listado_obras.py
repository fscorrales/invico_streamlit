"""Tabla Auxiliar: SGO - Listado de Obras."""

from typing import Any

import pandas as pd
import streamlit as st
from playwright.async_api import async_playwright

from src.automation.sgo.listado_obras import ListadoObras
from src.components import dataframe, text_filters_bar
from src.constants.endpoints import Endpoints
from src.services import apply_text_filters, fetch_dataframe
from src.utils import (
    APIConnectionError,
    APIResponseError,
)
from src.utils.transform_data import formato_moneda_us, parse_moneda_ar
from src.views import (
    report_template,
    request_sgo_credentials_modal,
)

ENDPOINT = Endpoints.SGO_LISTADO_OBRAS.value
REPORTE = "listado_obras_sgo"
# Columnas del DataFrame que NO se muestran en la grilla (id interno de
# Mongo). Se excluyen de ``column_order``, lo que hace que Streamlit las
# oculte sin perderlas del DataFrame.
CAMPOS_OCULTOS: tuple[str, ...] = ("id", "_id")
# Filtros particulares de la grilla (frontend puro): se renderizan con
# text_filters_bar() y se aplican en cascada con apply_text_filters()
# sobre el DataFrame ya obtenido de la API, sin volver a tocar la API.
FILTROS_TABLA: list[dict[str, str]] = [
    {
        "label": "Obra",
        "column": "obra",
        "placeholder": "Ej: VIVIENDA",
        "help": "Busqueda parcial de la denominacion de la obra, sin distinguir mayusculas.",
    },
    {
        "label": "Contratista",
        "column": "contratista",
        "placeholder": "Ej: MONZON",
        "help": "Busqueda parcial del contratista, sin distinguir mayusculas.",
    },
    {
        "label": "Localidad",
        "column": "localidad",
        "placeholder": "Ej: CAPITAL",
        "help": "Busqueda parcial de la localidad, sin distinguir mayusculas.",
    },
]
# Columnas con importes: se formatean como moneda (estilo US) en la grilla
# y son las que alimentan la franja de subtotales.
COLUMNAS_IMPORTE: tuple[str, ...] = (
    "monto",
    "monto_total",
    "monto_certificado",
    "monto_pagado",
)
# Subtotales de la franja bajo la grilla (etiqueta visible, columnas que
# se suman): el acumulado de la vista filtrada por cada monto.
COLUMNAS_SUBTOTALES: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("Monto Total", ("monto_total",)),
    ("Monto Certificado", ("monto_certificado",)),
    ("Monto Pagado", ("monto_pagado",)),
)


# --------------------------------------------------
@st.cache_data(show_spinner="Consultando base de datos...", ttl="1d")
def get_sgo_listado_obras(
    params: dict[str, Any] | None = None, update_trigger: int = 0
) -> pd.DataFrame:
    df = fetch_dataframe(ENDPOINT, params=params)
    if not df.empty:
        df = df.sort_values(["cod_obra"], ascending=[True])

    return df


# --------------------------------------------------
async def run_automation(username: str, password: str, reporte: str) -> list:
    """Descarga el Listado de Obras completo y lo sincroniza al backend."""
    async with async_playwright() as p:
        sgo = ListadoObras()
        results: list = []
        try:
            await sgo.login(
                username=username,
                password=password,
                playwright=p,
                headless=False,
            )
            df_clean = await sgo.download_and_process_report()
            if df_clean is None or df_clean.empty:
                raise ValueError(
                    "El Listado de Obras vino vacio o no se pudo procesar."
                )
            # Send to backend (snapshot completo)
            response = sgo.sync_to_backend()
            results.append(f"Listado de Obras: {response}")
        finally:
            await sgo.logout()
        return results


# --------------------------------------------------
def _render_subtotales_sgo_listado_obras(df: pd.DataFrame) -> None:
    """Franja compacta bajo la grilla con los subtotales de montos.

    Los subtotales quedan FUERA del dataframe —siempre a la vista— para
    que el usuario no tenga que desplazarse hasta la ultima fila. Mismo
    estilo que la franja de los demas reportes: HTML flex de dos lineas
    por item (etiqueta arriba, valor en negrita abajo), heredando los
    colores del tema y sin JS.

    Cada item suma sus :data:`COLUMNAS_SUBTOTALES` con
    ``parse_moneda_ar`` (acepta tanto el numero crudo de la API como la
    cadena ya formateada) y el resultado se vuelve a formatear con
    ``formato_moneda_us``. Las columnas ausentes se ignoran.

    Args:
        df: Vista del reporte —la grilla ya filtrada por
            ``text_filters_bar()``.
    """
    items: list[str] = []
    for etiqueta, columnas in COLUMNAS_SUBTOTALES:
        columnas_presentes = [col for col in columnas if col in df.columns]
        if not columnas_presentes:
            continue
        total: float = sum(
            df[col].apply(parse_moneda_ar).sum() for col in columnas_presentes
        )
        valor = formato_moneda_us(total)
        ayuda = "Subtotal de la vista filtrada: " + " + ".join(columnas_presentes)
        items.append(
            f'<div title="{ayuda}" '
            f'style="flex:1 1 0; min-width:0; text-align:center;">'
            f'<div style="font-size:11px; opacity:0.75; '
            f'white-space:normal;">{etiqueta}</div>'
            f'<div style="font-size:13px; font-weight:600;">'
            f"{valor}</div></div>"
        )

    if not items:
        return

    st.markdown(
        '<div style="display:flex; gap:0.75rem; font-size:13px; '
        'align-items:flex-start;">' + "".join(items) + "</div>",
        unsafe_allow_html=True,
    )


# --------------------------------------------------
def render() -> None:

    # El SGO exporta el listado COMPLETO de obras (sin filtros de
    # formulario), por lo que no hay filtros obligatorios de API: solo
    # el filtro avanzado y los filtros de texto de la grilla.
    report_template(
        key=REPORTE,
        title="SGO - Listado de Obras",
        endpoint=ENDPOINT,
        description=(
            "Listado completo de obras del Sistema de Gestion de Obras "
            "(SGO). La descarga via 'Exportar Completo' demora varios minutos."
        ),
        filters_config=[],
        allow_no_filters=True,
        update_func=lambda: request_sgo_credentials_modal(
            run_automation,
            key=REPORTE,
            downloaded_info="Listado de Obras (Exportar Completo)",
        ),
    )

    if st.session_state.get(f"{REPORTE}_automation_success"):
        # Limpiamos el flag para que no entre en bucle infinito
        st.session_state[f"{REPORTE}_automation_success"] = False

        # Incrementamos el trigger de forma sincrona y segura
        actual = st.session_state.get(f"{REPORTE}_uploader_iteration", 0)
        st.session_state[f"{REPORTE}_uploader_iteration"] = actual + 1

        # Forzamos el recalculo total de la pagina con el nuevo trigger
        st.rerun()

    # Capturamos el filtro del session_state (que el fragmento actualizo)
    filtro_actual = st.session_state.get(f"{REPORTE}_advanced_filter", "")
    trigger = st.session_state.get(f"{REPORTE}_uploader_iteration", 0)

    # 1. Inicializamos df con un DataFrame vacio para evitar el UnboundLocalError
    df = pd.DataFrame()

    try:
        df = get_sgo_listado_obras(
            filtro_actual,
            update_trigger=trigger,
        )

        if df.empty:
            st.info("No se encontraron resultados.")

    except APIConnectionError as e:
        st.error(f"⚠️ Error de conexión: {e}")
    except APIResponseError as e:
        st.error(f"⚠️ Error de API: {e}")

    # 4. Mostrar resultados (usando session_state para que no desaparezcan)
    if not df.empty:
        # Filtros particulares de la grilla (frontend puro, sin llamadas
        # a la API): declarativos en FILTROS_TABLA y aplicados en cascada.
        valores_filtro = text_filters_bar(FILTROS_TABLA, key_prefix=REPORTE)
        df_vista = apply_text_filters(df, valores_filtro)

        if df_vista.empty:
            st.info("No se encontraron resultados con los filtros de la barra.")

        # Definimos las columnas que NO queremos mostrar
        first_cols = [
            "cod_obra",
            "obra",
            "contratista",
            "localidad",
            "estado",
        ]

        # Generamos el orden dinamico: todas las de la vista que no esten
        # en la lista negra ni en CAMPOS_OCULTOS (id/_id se ocultan)
        orden_dinamico = first_cols + [
            col
            for col in df_vista.columns
            if col not in first_cols and col not in CAMPOS_OCULTOS
        ]

        dataframe(
            df_vista,
            key=f"{REPORTE}_df_listado_obras",
            column_order=orden_dinamico,
            columnas_importe=COLUMNAS_IMPORTE,
        )

        # Franja de subtotales: montos de las filas visibles (tras los
        # filtros de la barra), siempre fuera de la grilla.
        if not df_vista.empty:
            _render_subtotales_sgo_listado_obras(df_vista)