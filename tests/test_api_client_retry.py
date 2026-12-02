"""
Tests de ``_request_retrying`` (reintento ante estados transitorios).

Koyeb duerme la instancia y durante la reactivación responde
502/503/504 o rechaza la conexión. El control de banco encadena ~30 GET
+ 2 POST grandes de corrido, así que casi garantiza tocar esa ventana:
un solo 503 abortaba ``compute_control_cruzado`` entero (snapshot SIIF
actualizado pero SSCC/cruzado sin persistir).

Los tests son puros: ``httpx.get``/``httpx.post`` y ``time.sleep`` se
reemplazan por fakes que registran cada intento, sin red ni esperas.
"""

import httpx
import pytest

from src.services import api_client
from src.services.api_client import fetch_data, post_request
from src.utils.exceptions import APIConnectionError, APIResponseError

ENDPOINT = "/control/controlBancoCruzado"
_REQUEST = httpx.Request("GET", "https://ejemplo.test")


# -------------------------------------------------
class _Respuesta:
    """Duck-typing de ``httpx.Response`` para ``_handle_response``."""

    def __init__(self, status_code: int, payload: object = None) -> None:
        self.status_code = status_code
        self._payload = [{"id": 1}] if payload is None else payload
        self.text = "El servidor está despertando. Reintente en unos segundos..."

    def json(self) -> object:
        return self._payload


# -------------------------------------------------
@pytest.fixture
def sleeps(monkeypatch: pytest.MonkeyPatch) -> list:
    """Reemplaza ``time.sleep`` registrando las esperas (sin esperar)."""

    esperas: list = []
    monkeypatch.setattr(api_client.time, "sleep", esperas.append)
    return esperas


# -------------------------------------------------
def _instalar_http(
    monkeypatch: pytest.MonkeyPatch, metodo: str, secuencia: list
) -> dict:
    """Reemplaza ``httpx.<metodo>`` con una secuencia de respuestas/excepciones.

    Args:
        monkeypatch: Fixture de pytest.
        metodo: ``"get"`` o ``"post"``.
        secuencia: Elementos a devolver en orden; el último se repite.

    Returns:
        Dict con ``calls`` (cantidad de intentos observados).
    """

    estado = {"calls": 0}

    def _fake(_url: str, **_kwargs: object) -> _Respuesta:
        paso = secuencia[min(estado["calls"], len(secuencia) - 1)]
        estado["calls"] += 1
        if isinstance(paso, Exception):
            raise paso
        return paso

    monkeypatch.setattr(httpx, metodo, _fake)
    return estado


# ──────────────────────────────────────────────
# Reintento ante 502/503/504 (despertar de Koyeb)
# ──────────────────────────────────────────────


# -------------------------------------------------
def test_503_reintenta_y_recupera(
    monkeypatch: pytest.MonkeyPatch, sleeps: list
) -> None:
    """REGRESIÓN: un 503 a mitad de `compute_control_cruzado` no debe abortar."""
    estado = _instalar_http(
        monkeypatch, "get", [_Respuesta(503), _Respuesta(503), _Respuesta(200)]
    )

    data = fetch_data(ENDPOINT, token="tk")

    assert data == [{"id": 1}]
    assert estado["calls"] == 3
    assert sleeps == [3.0, 6.0]  # backoff exponencial 3s, 6s


# -------------------------------------------------
def test_503_agotado_propaga_mensaje_despertando(
    monkeypatch: pytest.MonkeyPatch, sleeps: list
) -> None:
    """Agotados los intentos, el error original llega al caller (AGENTS §3)."""
    estado = _instalar_http(monkeypatch, "get", [_Respuesta(503)])

    with pytest.raises(APIConnectionError, match="despertando"):
        fetch_data(ENDPOINT, token="tk")

    assert estado["calls"] == api_client._REINTENTOS_MAX  # 4 intentos
    assert sleeps == [3.0, 6.0, 12.0]


# -------------------------------------------------
def test_502_y_504_tambien_se_reintentan(
    monkeypatch: pytest.MonkeyPatch, sleeps: list
) -> None:
    estado = _instalar_http(
        monkeypatch, "get", [_Respuesta(502), _Respuesta(504), _Respuesta(200)]
    )

    data = fetch_data(ENDPOINT, token="tk")

    assert data == [{"id": 1}]
    assert estado["calls"] == 3
    assert len(sleeps) == 2


# ──────────────────────────────────────────────
# Lo que NO se debe reintentar
# ──────────────────────────────────────────────


# -------------------------------------------------
def test_500_no_se_reintenta(
    monkeypatch: pytest.MonkeyPatch, sleeps: list
) -> None:
    """Un error real del backend no es transitorio: un solo intento."""
    estado = _instalar_http(monkeypatch, "get", [_Respuesta(500)])

    with pytest.raises(APIResponseError, match=r"Error de API \(500\)"):
        fetch_data(ENDPOINT, token="tk")

    assert estado["calls"] == 1
    assert sleeps == []


# -------------------------------------------------
def test_read_timeout_no_se_reintenta(
    monkeypatch: pytest.MonkeyPatch, sleeps: list
) -> None:
    """Reintentar un ReadTimeout de 90s multiplicaría la espera sin resolver."""
    timeout = httpx.ReadTimeout("lectura lenta", request=_REQUEST)
    estado = _instalar_http(monkeypatch, "get", [timeout])

    with pytest.raises(APIConnectionError, match=r"Error de conexión \(GET\)"):
        fetch_data(ENDPOINT, token="tk")

    assert estado["calls"] == 1
    assert sleeps == []


# ──────────────────────────────────────────────
# Conexión rechazada (instancia dormida)
# ──────────────────────────────────────────────


# -------------------------------------------------
def test_conexion_rechazada_se_reintenta(
    monkeypatch: pytest.MonkeyPatch, sleeps: list
) -> None:
    error = httpx.ConnectError("rechazada", request=_REQUEST)
    estado = _instalar_http(monkeypatch, "get", [error, _Respuesta(200)])

    data = fetch_data(ENDPOINT, token="tk")

    assert data == [{"id": 1}]
    assert estado["calls"] == 2
    assert sleeps == [3.0]


# -------------------------------------------------
def test_conexion_rechazada_agotada_propaga(
    monkeypatch: pytest.MonkeyPatch, sleeps: list
) -> None:
    error = httpx.ConnectError("rechazada", request=_REQUEST)
    estado = _instalar_http(monkeypatch, "get", [error])

    with pytest.raises(APIConnectionError, match=r"Error de conexión \(GET\)"):
        fetch_data(ENDPOINT, token="tk")

    assert estado["calls"] == api_client._REINTENTOS_MAX
    assert len(sleeps) == 3


# ──────────────────────────────────────────────
# POST (snapshots): reintentable a nivel de estado del proxy
# ──────────────────────────────────────────────


# -------------------------------------------------
def test_post_503_se_reintenta(
    monkeypatch: pytest.MonkeyPatch, sleeps: list
) -> None:
    """El POST del snapshot también debe sobrevivir el despertar."""
    estado = _instalar_http(
        monkeypatch, "post", [_Respuesta(503), _Respuesta(200, payload={"ok": True})]
    )

    respuesta = post_request(ENDPOINT, json_body=[{"ejercicio": 2026}], token="tk")

    assert respuesta == {"ok": True}
    assert estado["calls"] == 2
    assert sleeps == [3.0]
