"""Pagina Principal: Tablas Auxiliares - SGO."""

import streamlit as st

from src.pages.tablas_auxiliares.sgo import listado_obras


def main() -> None:

    (tab_listado_obras, tab_otro) = st.tabs(
        [
            "Listado de Obras",
            "EN PROCESO",
        ],
        on_change="rerun",
    )

    if tab_listado_obras.open:
        listado_obras.render()

    if tab_otro.open:
        pass


if __name__ == "__main__":
    main()