__all__ = [
    "metric_card",
    "control_metric_card",
]

import streamlit as st


# --------------------------------------------------
def metric_card(title, value, delta):
    """Un componente reutilizable para mostrar métricas."""
    with st.container(border=True):
        st.write(f"### {title}")
        st.metric(label="Estado actual", value=value, delta=delta)
        if st.button(f"Ver detalles de {title}", key=title):
            st.info(f"Desglosando datos para {title}...")


# --------------------------------------------------
def control_metric_card(
    titulo: str,
    icono: str,
    valor: str,
    caption: str,
    pagina: str,
    ayuda: str = "",
) -> None:
    """Tarjeta de resumen de un control para el Dashboard.

    Contenedor con borde que muestra el importe total de diferencias
    del control (``st.metric``), un caption de estado (cantidad de
    registros con diferencias, motivo de ausencia de datos o error de
    API) y un link a la página de ese control.

    Es un componente "tonto" (SoC): no fetchea datos; recibe el valor ya
    formateado como string. Cuando ``valor`` es ``"—"`` no hay datos
    calculables y el ``caption`` explica el motivo.

    Nota: ``st.page_link`` no acepta ``key`` (Streamlit 1.55); la
    identidad del elemento la da el contenedor de cada tarjeta, por lo
    que dos links al mismo path (p. ej. las dos pestañas de Control
    Recursos) no colisionan.

    Args:
        titulo: Nombre visible del control (sin el ícono).
        icono: Emoji que precede al título en la etiqueta de la métrica.
        valor: Importe total ya formateado (ej. ``"$ 1,234.57"``) o
            ``"—"`` cuando no hay datos.
        caption: Texto de estado bajo la métrica.
        pagina: Path de la página del control (para ``st.page_link``).
        ayuda: Tooltip del ``st.metric`` describiendo el cálculo.
    """
    with st.container(border=True):
        st.metric(label=f"{icono} {titulo}", value=valor, help=ayuda or None)
        st.caption(caption)
        st.page_link(
            pagina,
            label="Ver control",
            icon="↗️",
        )
