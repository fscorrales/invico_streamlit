"""
Author: Fernando Corrales <fscpython@gmail.com>
Purpose: SIIF Haberes vs SSCC
Data required:
    - SLAVE (manual data)
    - SIIF rcg01_uejp
    - SIIF rpa03g
    - SGF Resumen de Rendiciones Proveedores
    - SSCC Resumen General de Movimientos
    - SSCC ctas_ctes (manual data)
Google Sheet:
    - https://docs.google.com/spreadsheets/d/1fQhp1CdESnvqzrp3QMV5bFSHmGdi7SNoaBRWtmw-JgA
"""

from typing import Any, Optional

import pandas as pd
import streamlit as st

from src.components import dataframe, text_filters_bar
from src.constants.endpoints import Endpoints
from src.services import (
    apply_mes_hasta_filter,
    apply_text_filters,
    get_control_sgf_vs_slave,
    get_ejercicios_list,
)
from src.utils import (
    APIConnectionError,
    APIResponseError,
)
from src.utils.transform_data import formato_moneda_us, parse_moneda_ar
from src.views import (
    report_template,
    request_siif_sscc_and_sgf_credentials_modal,
)

ENDPOINT = Endpoints.CONTROL_HONORARIOS.value
REPORTE = "control_sgf_vs_slave"
URL_SHEET = "https://docs.google.com/spreadsheets/d/1fQhp1CdESnvqzrp3QMV5bFSHmGdi7SNoaBRWtmw-JgA"
# Columnas del DataFrame que NO se muestran en la grilla (id interno de
# Mongo). Se excluyen de ``column_order``, lo que hace que Streamlit las
# oculte sin perderlas del DataFrame.
CAMPOS_OCULTOS: tuple[str, ...] = ("id", "_id")
# Columnas de importes del cruce: se formatean como moneda en la grilla,
# se suman en la franja de totales y son las que agrupa la vista de
# resumen (las diferencias no se suman: se recalculan sobre las sumas).
COLUMNAS_MONEDA: tuple[str, ...] = (
    "sgf_importe_bruto",
    "slave_importe_bruto",
    "dif_importe_bruto",
    "sgf_importe_neto",
    "slave_importe_neto",
    "dif_importe_neto",
)
# Filtros particulares de la grilla (frontend puro): se renderizan con
# text_filters_bar() y se aplican en cascada con apply_text_filters()
# sobre el DataFrame ya obtenido de la API, sin volver a tocar la API.
# "mes" es especial: se resuelve con apply_mes_hasta_filter() porque
# tiene semántica de "mes hasta" (ej: "05" -> meses 01..05 del ejercicio
# en trabajo; "05/2026" -> meses 01/2026..05/2026).
FILTROS_TABLA: list[dict[str, str]] = [
    {
        "label": "Cta. cte.",
        "column": "cta_cte",
        "placeholder": "Ej: 130101-01",
        "help": "Búsqueda parcial de la cuenta corriente, sin distinguir mayúsculas.",
    },
    {
        "label": "Beneficiario",
        "column": "beneficiario",
        "placeholder": "Ej: GONZALEZ",
        "help": "Búsqueda parcial del beneficiario, sin distinguir mayúsculas.",
    },
    {
        "label": "Mes hasta",
        "column": "mes",
        "placeholder": "Ej: 05, 5 o 05/2026",
        "help": (
            "Trae todos los meses del año hasta el indicado (inclusive). "
            "Formato: MM o MM/AAAA. Sin año explícito se usa el ejercicio "
            "seleccionado arriba."
        ),
    },
]


# --------------------------------------------------
def _render_totales_sgf_vs_slave(df: pd.DataFrame) -> None:
    """Franja compacta bajo la grilla con los totales del cruce
    SGF vs Slave: importe bruto de cada sistema y sus diferencias
    bruta y neta.

    Los totales quedan FUERA del dataframe —siempre a la vista— para que
    el usuario no tenga que desplazarse hasta la última fila. Es una
    franja HTML flex de dos líneas por ítem (etiqueta arriba, valor en
    negrita abajo), idéntica en estilo a la del control de obras
    (``_render_totales_control_obras``). Sin ``nowrap`` ni ellipsis: el
    texto nunca se recorta. Hereda los colores del tema (no se fijan
    colores en el markup) y los ``title`` nativos del HTML muestran el
    tooltip al hacer hover, sin JS.

    Se suman los valores de las columnas visibles con
    ``parse_moneda_ar`` (acepta tanto el número crudo de la API como una
    cadena ya formateada) y las diferencias se formatean con
    ``formato_moneda_us``.

    Args:
        df: Vista del cruce SGF vs Slave —la grilla ya filtrada por
            ``text_filters_bar()``— (se espera que tenga las columnas
            ``sgf_importe_bruto``, ``slave_importe_bruto``,
            ``dif_importe_bruto`` y ``dif_importe_neto``).
    """
    columnas_requeridas = {
        "sgf_importe_bruto",
        "slave_importe_bruto",
        "dif_importe_bruto",
        "dif_importe_neto",
    }
    if not columnas_requeridas.issubset(df.columns):
        return

    total_sgf_bruto: float = df["sgf_importe_bruto"].apply(parse_moneda_ar).sum()
    total_slave_bruto: float = df["slave_importe_bruto"].apply(parse_moneda_ar).sum()
    dif_bruto: float = df["dif_importe_bruto"].apply(parse_moneda_ar).sum()
    dif_neto: float = df["dif_importe_neto"].apply(parse_moneda_ar).sum()

    metricas: tuple[tuple[str, float, str], ...] = (
        (
            "Total SGF Bruto",
            total_sgf_bruto,
            "Suma de la columna sgf_importe_bruto de todas las filas visibles",
        ),
        (
            "Total Slave Bruto",
            total_slave_bruto,
            "Suma de la columna slave_importe_bruto de todas las filas visibles",
        ),
        (
            "Diferencia Bruto",
            dif_bruto,
            "Suma de la columna dif_importe_bruto de todas las filas visibles",
        ),
        (
            "Diferencia Neto",
            dif_neto,
            "Suma de la columna dif_importe_neto de todas las filas visibles",
        ),
    )

    items: list[str] = []
    for etiqueta, total, ayuda in metricas:
        valor = formato_moneda_us(total)
        # Dos ítems: etiqueta (línea 1) + valor en negrita (línea 2).
        # Sin nowrap/ellipsis para que el total nunca aparezca cortado.
        items.append(
            f'<div title="{ayuda}" '
            f'style="flex:1 1 0; min-width:0; text-align:center;">'
            f'<div style="font-size:11px; opacity:0.75; '
            f'white-space:normal;">{etiqueta}</div>'
            f'<div style="font-size:13px; font-weight:600;">'
            f"{valor}</div></div>"
        )

    st.markdown(
        '<div style="display:flex; gap:0.75rem; font-size:13px; '
        'align-items:flex-start;">' + "".join(items) + "</div>",
        unsafe_allow_html=True,
    )


# --------------------------------------------------
def _resumen_mensual(df: pd.DataFrame) -> pd.DataFrame:
    """Resumen del cruce a nivel de **ejercicio + mes** (vista mensual).

    El control se revisa mes a mes: esta vista agrega en el *front*
    —sin volver a tocar la API— las filas del cruce (que vienen con
    granularidad ``ejercicio/mes/cta_cte/beneficiario``) a un renglón
    por mes y ejercicio. Las columnas de importes se parsean con
    ``parse_moneda_ar`` antes de sumar (acepta tanto el número crudo de
    la API como una cadena ya formateada) y las diferencias se
    recalculan sobre las sumas (no se suma la diferencia fila a fila)
    para que el total del mes coincida exactamente con ``sgf - slave``.

    Args:
        df: Vista del cruce —ya filtrada por la barra de filtros— con
            las columnas de importes de :data:`COLUMNAS_MONEDA` (y
            ``ejercicio``/``mes`` si existen; sin ellas se agrupa por
            lo que haya disponible).

    Returns:
        DataFrame ordenado por ``ejercicio`` y ``mes`` con una fila por
        combinación, las columnas de importes y las diferencias bruta y
        netas.
    """
    group_cols: list[str] = [col for col in ("ejercicio", "mes") if col in df.columns]
    if not group_cols:
        return df.copy()

    # Importes "base": las diferencias no se suman, se recalculan.
    importes_base: tuple[str, ...] = (
        "sgf_importe_bruto",
        "slave_importe_bruto",
        "sgf_importe_neto",
        "slave_importe_neto",
    )
    columnas_importe: list[str] = [col for col in importes_base if col in df.columns]

    resumen: pd.DataFrame = df[group_cols + columnas_importe].copy()
    for columna in columnas_importe:
        resumen[columna] = resumen[columna].apply(parse_moneda_ar)
    resumen = resumen.groupby(group_cols, as_index=False)[columnas_importe].sum()

    if {"sgf_importe_bruto", "slave_importe_bruto"}.issubset(resumen.columns):
        resumen["dif_importe_bruto"] = (
            resumen["sgf_importe_bruto"] - resumen["slave_importe_bruto"]
        )
    if {"sgf_importe_neto", "slave_importe_neto"}.issubset(resumen.columns):
        resumen["dif_importe_neto"] = (
            resumen["sgf_importe_neto"] - resumen["slave_importe_neto"]
        )

    # Mismo orden de columnas que el detalle (bruto y luego neto).
    orden_importes: list[str] = [
        col for col in COLUMNAS_MONEDA if col in resumen.columns
    ]
    return (
        resumen[group_cols + orden_importes]
        .sort_values(group_cols, kind="stable")
        .reset_index(drop=True)
    )


# --------------------------------------------------
def render(
    automation_func: Optional[Any] = None,
    skip_func: Optional[Any] = None,
) -> None:

    mis_filtros = [
        {
            "label": "Elija los ejercicios a consultar",
            "options": get_ejercicios_list(),
            "query_param": "ejercicio",
            "key": "ejercicios_" + REPORTE,
            "default": get_ejercicios_list()[-1],
        },
    ]

    report_template(
        key=REPORTE,
        title=REPORTE.replace("_", " ").title(),
        endpoint=ENDPOINT,
        description=f"La actualización (Ejecutar u Omitir) y la exportación impactan en las 2 pestañas. Cruce de SGF vs SLAVE. Datos exportados en [Google Sheet]({URL_SHEET}).",
        filters_config=mis_filtros,
        update_func=lambda: request_siif_sscc_and_sgf_credentials_modal(
            automation_func,
            key=REPORTE,
            downloaded_info="SIIF: rcg01_uejp y rpa03g. SSCC's Resumen General de Movimientos y ctas_ctes. SGF: Resumen de Rendiciones Proveedores.",
            skip_callback=(lambda: skip_func(REPORTE)) if skip_func else None,
        ),
        max_selections=1,
        export_endpoint=ENDPOINT + "/export",
        export_mode="sheet",
    )

    if st.session_state.get(f"{REPORTE}_automation_success"):
        # Limpiamos el flag para que no entre en bucle infinito
        st.session_state[f"{REPORTE}_automation_success"] = False

        # Incrementamos el trigger de forma síncrona y segura
        actual = st.session_state.get(f"{REPORTE}_uploader_iteration", 0)
        st.session_state[f"{REPORTE}_uploader_iteration"] = actual + 1

        # Forzamos el recálculo total de la página con el nuevo trigger
        st.rerun()

    # Capturamos el filtro del session_state (que el fragmento actualizó)
    filtro_actual = st.session_state.get(f"{REPORTE}_advanced_filter", "")
    trigger = st.session_state.get(f"{REPORTE}_uploader_iteration", 0)

    # 1. Inicializamos df con un DataFrame vacío para evitar el UnboundLocalError
    df = pd.DataFrame()

    try:
        df = get_control_sgf_vs_slave(
            filtro_actual,
            update_trigger=trigger,
        )

        if df.empty:
            st.info("No se encontraron resultados.")

    except APIConnectionError as e:
        st.error(f"⚠️ Error de conexión: {e}")
    except APIResponseError as e:
        st.error(f"⚠️ Error de API: {e}")

    # 2. Mostrar resultados (usando session_state para que no desaparezcan)
    if not df.empty:
        # Filtros particulares de la grilla (frontend puro, sin llamadas
        # a la API): declarativos en FILTROS_TABLA y aplicados en cascada.
        valores_filtro = text_filters_bar(FILTROS_TABLA, key_prefix=REPORTE)
        # "mes" no es un contains simple: se resuelve con semántica de
        # "mes hasta" ("05"/"5" -> meses 01..05 del ejercicio en trabajo;
        # "05/2026" -> meses 01/2026..05/2026).
        valor_mes: str = valores_filtro.pop("mes", "").strip()
        df_vista = apply_text_filters(df, valores_filtro)

        ejercicios_trabajo: list[int] = st.session_state.get(
            f"ejercicios_{REPORTE}", []
        )
        if isinstance(ejercicios_trabajo, int):
            ejercicios_trabajo = [ejercicios_trabajo]
        try:
            df_vista = apply_mes_hasta_filter(
                df_vista,
                valor_mes,
                ejercicios_trabajo,
            )
        except ValueError as exc:
            st.warning(f"⚠️ Filtro 'Mes hasta' no aplicado: {exc}")

        if df_vista.empty:
            st.info("No se encontraron resultados con los filtros de la barra.")

        # Vista del cruce: detalle (mes/cta. cte./beneficiario) o
        # resumen mensual por ejercicio. El resumen agrega en el front
        # —sin llamar a la API— porque el control se revisa mes a mes.
        vista = st.radio(
            "Vista",
            options=["Resumen mensual", "Detalle"],
            horizontal=True,
            key=f"{REPORTE}_vista",
            help=(
                "Detalle: filas del cruce por mes/cta. cte./beneficiario. "
                "Resumen mensual: un renglón por ejercicio y mes con los "
                "totales del mes. Los filtros de la barra siguen aplicando "
                "en ambas vistas."
            ),
        )

        # Definimos las columnas que NO queremos mostrar
        if vista == "Resumen mensual":
            df_vista = _resumen_mensual(df_vista)
            first_cols = ["ejercicio", "mes"]
            df_key = f"{REPORTE}_df_mensual"
        else:
            first_cols = ["ejercicio"]
            df_key = f"{REPORTE}_df_control_sgf_vs_slave"

        # Generamos el orden dinámico: todas las de la vista que no estén
        # en la lista negra ni en CAMPOS_OCULTOS (id/_id se ocultan en la
        # grilla)
        orden_dinamico = first_cols + [
            col
            for col in df_vista.columns
            if col not in first_cols and col not in CAMPOS_OCULTOS
        ]

        dataframe(
            df_vista,
            key=df_key,
            column_order=orden_dinamico,
            columnas_importe=COLUMNAS_MONEDA,
        )

        # Franja de totales: bruto SGF vs Slave y diferencias bruta/neta
        # de las filas visibles (tras los filtros de la barra), siempre
        # fuera de la grilla.
        if not df_vista.empty:
            _render_totales_sgf_vs_slave(df_vista)


if __name__ == "__main__":
    render()
