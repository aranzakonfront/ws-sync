"""
ws_client.py
Cliente del WS AcademicPartnership (vía Azure API Management).

Autenticación:
  1. Token OAuth2 client_credentials contra Azure AD:
       POST https://login.microsoftonline.com/{WS_TENANT_ID}/oauth2/v2.0/token
       (x-www-form-urlencoded: client_id, client_secret, scope, grant_type)
     El token se cachea (compartido entre los 5 threads de main.py) y se
     renueva 2 min antes de expirar. Si el WS responde 401 se fuerza uno nuevo.
  2. Cada request al APIM lleva 3 headers:
       Authorization: Bearer <token>
       Ocp-Apim-Subscription-Key: <WS_APIM_KEY>
       vpd: <WS_VPD, default AOL>

Rutas (GET):  {WS_BASE_URL}/Student | /Enrollment | /Billing | /Section | /Applicant

Billing: CODIGO_DETALLE, DESCRIPCION_DETALLE, FECHA_TRANSACCION, CODIGO y
DESCRIPCION se normalizan a MAYÚSCULAS aunque lleguen con otro formato.

Variables de entorno (NINGÚN secreto va en el código):
  WS_CLIENT_ID        (obligatoria)
  WS_CLIENT_SECRET    (obligatoria)
  WS_APIM_KEY         (obligatoria)  -> Ocp-Apim-Subscription-Key
  WS_TENANT_ID        (opcional, default: tenant de Anáhuac)
  WS_SCOPE            (opcional, default: api://b5a64239-.../.default)
  WS_VPD              (opcional, default: AOL)
  WS_BASE_URL         (opcional, default: APIMDEV01 -> cambiar al host productivo)
"""

from __future__ import annotations

import logging
import os
import threading
import time

import requests

try:
    from dotenv import load_dotenv
    load_dotenv()
except ImportError:  # en producción las variables vienen del entorno
    pass

logger = logging.getLogger(__name__)

# ------------------------------------------------------------------
# Configuración
# ------------------------------------------------------------------
TENANT_ID = os.environ.get("WS_TENANT_ID") or "0d8d6b97-e05d-460c-b6b5-19b7d020f47a"
TOKEN_URL = f"https://login.microsoftonline.com/{TENANT_ID}/oauth2/v2.0/token"
SCOPE = os.environ.get("WS_SCOPE") or "api://b5a64239-ff9c-4adf-aea7-b5103cbdd9a4/.default"
VPD = os.environ.get("WS_VPD") or "AOL"
BASE_URL = (
    os.environ.get("WS_BASE_URL")
    or "https://APIMDEV01.redanahuac.mx/api-pub-academicpartnership/v1/api"
).rstrip("/")

MAX_INTENTOS = 3
ESPERA_REINTENTO_SEG = 10
TIMEOUT_SEG = 300            # Student puede tardar ~2 min
TOKEN_TIMEOUT_SEG = 30
MARGEN_EXPIRACION_SEG = 120  # renovar el token 2 min antes de que expire

ENDPOINTS = ("Student", "Enrollment", "Billing", "Section", "Applicant")

# Billing: campos que ahora llegan en MAYÚSCULAS. Clave = forma canónica
# (mayúsculas sin "_") para reconocer CodigoDetalle, codigo_detalle, etc.
_BILLING_CAMPOS = ("CODIGO_DETALLE", "DESCRIPCION_DETALLE", "FECHA_TRANSACCION", "CODIGO", "DESCRIPCION")
_BILLING_CANON = {c.replace("_", ""): c for c in _BILLING_CAMPOS}

# ------------------------------------------------------------------
# Token (cache compartido entre threads)
# ------------------------------------------------------------------
_token_lock = threading.Lock()
_token: str | None = None
_token_expira: float = 0.0


def _requerir_env(nombre: str) -> str:
    valor = os.environ.get(nombre)
    if not valor:
        raise RuntimeError(f"Falta la variable de entorno {nombre}")
    return valor


def _pedir_token() -> tuple[str, float]:
    resp = requests.post(
        TOKEN_URL,
        data={
            "client_id": _requerir_env("WS_CLIENT_ID"),
            "client_secret": _requerir_env("WS_CLIENT_SECRET"),
            "scope": SCOPE,
            "grant_type": "client_credentials",
        },
        headers={"Content-Type": "application/x-www-form-urlencoded"},
        timeout=TOKEN_TIMEOUT_SEG,
    )
    resp.raise_for_status()
    body = resp.json()
    token = body.get("access_token")
    if not token:
        raise RuntimeError(f"Azure AD no devolvió access_token: {str(body)[:200]}")
    return token, float(body.get("expires_in", 3600))


def get_token(rechazado: str | None = None) -> str:
    """
    Devuelve un token vigente (cacheado). Lo renueva si está por expirar.
    rechazado: token que el WS respondió con 401; si sigue siendo el cacheado
    se descarta. Si otro thread ya lo renovó, se reutiliza el nuevo (evita que
    5 threads pidan 5 tokens a la vez).
    """
    global _token, _token_expira
    with _token_lock:
        if rechazado is not None and rechazado == _token:
            _token = None
        if _token is None or time.time() >= _token_expira:
            _token, expires_in = _pedir_token()
            _token_expira = time.time() + expires_in - MARGEN_EXPIRACION_SEG
            logger.info(f"Token Azure AD renovado (vigente ~{int(expires_in)}s)")
        return _token


def _get(url: str, params: dict, token: str) -> requests.Response:
    return requests.get(
        url,
        params=params,
        headers={
            "Authorization": f"Bearer {token}",
            "Ocp-Apim-Subscription-Key": _requerir_env("WS_APIM_KEY"),
            "vpd": VPD,
        },
        timeout=TIMEOUT_SEG,
    )


# ------------------------------------------------------------------
# Normalización de respuesta
# ------------------------------------------------------------------
def _extraer_lista(data) -> list:
    if isinstance(data, list):
        return data
    if isinstance(data, dict):
        for k in ("response", "data"):
            if isinstance(data.get(k), list):
                return data[k]
    raise ValueError(f"Respuesta inesperada del WS (no es lista): {str(data)[:200]}")


def _normalizar_billing(registros: list) -> list:
    """Renombra a MAYÚSCULAS los 5 campos de Billing, sea cual sea su formato."""
    for r in registros:
        if not isinstance(r, dict):
            continue
        for k in list(r.keys()):
            destino = _BILLING_CANON.get(k.upper().replace("_", ""))
            if destino and k != destino:
                r[destino] = r.pop(k)
    return registros


# ------------------------------------------------------------------
# API pública
# ------------------------------------------------------------------
def llamar_endpoint(nombre: str, params: dict) -> list:
    """
    GET {WS_BASE_URL}/{nombre}?params con hasta 3 intentos (10s entre ellos).

    Args:
        nombre: 'Student' | 'Enrollment' | 'Billing' | 'Section' | 'Applicant'
        params: query params (periodo, fecha_inicio, fecha_fin, ...)

    Returns:
        Lista de dicts con los registros del WS.

    Raises:
        RuntimeError si el nombre no es válido, falta configuración o fallan
        los 3 intentos.
    """
    if nombre not in ENDPOINTS:
        raise RuntimeError(f"Endpoint desconocido: {nombre!r} (válidos: {', '.join(ENDPOINTS)})")
    for var in ("WS_CLIENT_ID", "WS_CLIENT_SECRET", "WS_APIM_KEY"):
        _requerir_env(var)

    url = f"{BASE_URL}/{nombre}"
    ultimo_error = None

    for intento in range(1, MAX_INTENTOS + 1):
        try:
            logger.info(f"[{nombre}] Intento {intento}/{MAX_INTENTOS} | params={params}")

            token = get_token()
            resp = _get(url, params, token)
            if resp.status_code == 401:
                # Token rechazado: forzar uno nuevo y repetir de inmediato
                logger.warning(f"[{nombre}] 401 del WS, renovando token y reintentando")
                resp = _get(url, params, get_token(rechazado=token))
            resp.raise_for_status()

            registros = _extraer_lista(resp.json())
            if nombre == "Billing":
                registros = _normalizar_billing(registros)

            logger.info(f"[{nombre}] OK → {len(registros)} registros")
            return registros

        except (requests.RequestException, ValueError, RuntimeError) as e:
            ultimo_error = e
            logger.warning(f"[{nombre}] Intento {intento} falló: {e}")
            if intento < MAX_INTENTOS:
                logger.info(f"[{nombre}] Esperando {ESPERA_REINTENTO_SEG}s antes de reintentar...")
                time.sleep(ESPERA_REINTENTO_SEG)

    raise RuntimeError(
        f"[{nombre}] Falló después de {MAX_INTENTOS} intentos. "
        f"Último error: {ultimo_error}"
    )
