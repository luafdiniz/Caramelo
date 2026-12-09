"""Driving distance/time via the Google Maps Routes API.

Computes the real driving distance and time from a fixed base address
(CARAMELO_BASE_ENDERECO) to a destination address, so the assistant can help
decide/estimate frete for an order.

Uses the Routes API (routes.googleapis.com, computeRoutes) — the modern
replacement for the legacy Distance Matrix API. Needs:
  - GOOGLE_MAPS_API_KEY   (API key with the Routes API enabled)
  - CARAMELO_BASE_ENDERECO (the base address to measure from)
Both are env vars (the base address is personal data — kept out of the repo).
"""

import os
import sys
import time
import requests

_ROUTES_URL = "https://routes.googleapis.com/directions/v2:computeRoutes"
# Per-attempt timeout, kept short so a retry still fits the ~10s Vercel budget.
_TIMEOUT = 6
_RETRIES = 1          # one extra attempt (so 2 total), only on fast failures
_RETRY_SLEEP = 0.3    # seconds between attempts


class MapsError(RuntimeError):
    """Raised when the distance lookup can't be completed."""


def _log(msg: str) -> None:
    """Log to stderr so it shows up in the Vercel function logs."""
    print(f"[maps] {msg}", file=sys.stderr)


def _base_endereco() -> str:
    base = (os.environ.get("CARAMELO_BASE_ENDERECO") or "").strip()
    if not base:
        raise MapsError("endereço base não configurado (CARAMELO_BASE_ENDERECO)")
    return base


def _api_key() -> str:
    key = (os.environ.get("GOOGLE_MAPS_API_KEY") or "").strip()
    if not key:
        raise MapsError("GOOGLE_MAPS_API_KEY não configurada")
    return key


def _post_routes(body: dict, field_mask: str, key: str) -> dict:
    """POST to the Routes API with a safe retry.

    Retries only on *fast* failures (connection errors, 5xx) — never on a
    timeout, since a second long wait would blow the serverless budget. Logs
    each attempt/outcome to the Vercel logs. Returns the parsed JSON (HTTP 200).
    """
    headers = {
        "Content-Type": "application/json",
        "X-Goog-Api-Key": key,
        "X-Goog-FieldMask": field_mask,
    }
    for attempt in range(_RETRIES + 1):
        tag = f"attempt {attempt + 1}/{_RETRIES + 1}"
        try:
            resp = requests.post(_ROUTES_URL, headers=headers, json=body, timeout=_TIMEOUT)
        except requests.Timeout:
            _log(f"timeout after {_TIMEOUT}s ({tag}) — not retrying")
            raise MapsError(
                "o Maps demorou demais pra responder. Tenta de novo em instantes; "
                "se continuar, me avisa pra eu olhar o código e o Vercel."
            )
        except requests.ConnectionError as e:
            _log(f"connection error ({tag}): {e}")
            if attempt < _RETRIES:
                time.sleep(_RETRY_SLEEP)
                continue
            raise MapsError(
                "falha de rede ao falar com o Maps. Tenta de novo; se persistir, "
                "me avisa pra eu checar o código e o Vercel."
            )
        except requests.RequestException as e:
            _log(f"request error ({tag}): {e}")
            raise MapsError(
                "deu um erro inesperado ao consultar o Maps. Tenta de novo; se "
                "persistir, me avisa pra olhar o código e o Vercel."
            )

        if resp.status_code >= 500 and attempt < _RETRIES:
            _log(f"HTTP {resp.status_code} ({tag}) — retrying")
            time.sleep(_RETRY_SLEEP)
            continue
        if resp.status_code != 200:
            _log(f"HTTP {resp.status_code}: {resp.text[:200]}")
            raise MapsError(
                f"o Maps recusou a consulta (HTTP {resp.status_code}). Costuma ser "
                "chave, billing ou endereço. Me avisa pra eu olhar o código e o "
                f"Vercel. Detalhe: {resp.text[:150]}"
            )
        return resp.json()

    # Exhausted retries on 5xx
    raise MapsError(
        "o Maps está instável agora. Tenta de novo em instantes; se persistir, "
        "me avisa pra eu checar."
    )


def distancia(endereco_destino: str) -> dict:
    """Driving distance/time from the base address to `endereco_destino`.

    Returns {"km": float, "minutos": int, "destino": str, "origem": str}.
    Raises MapsError on missing config or no route found.
    """
    destino = (endereco_destino or "").strip()
    if not destino:
        raise MapsError("endereço de destino vazio")

    key = _api_key()
    origem = _base_endereco()

    body = {
        "origin": {"address": origem},
        "destination": {"address": destino},
        "travelMode": "DRIVE",
        "languageCode": "pt-BR",
        "units": "METRIC",
    }
    data = _post_routes(body, "routes.distanceMeters,routes.duration", key)
    rotas = data.get("routes") or []
    if not rotas:
        raise MapsError(f"não achei rota de carro até “{destino}”")

    r = rotas[0]
    metros = r.get("distanceMeters")
    dur = r.get("duration", "")  # e.g. "1234s"
    if metros is None:
        raise MapsError("resposta do Maps sem distância")

    segundos = 0
    if isinstance(dur, str) and dur.endswith("s"):
        try:
            segundos = int(float(dur[:-1]))
        except ValueError:
            segundos = 0

    return {
        "km": round(metros / 1000, 1),
        "minutos": round(segundos / 60),
        "destino": destino,
        "origem": origem,
    }


def _parse_seconds(dur) -> int:
    if isinstance(dur, str) and dur.endswith("s"):
        try:
            return int(float(dur[:-1]))
        except ValueError:
            return 0
    return 0


def rota_otimizada(enderecos: list) -> dict:
    """Best driving order through all `enderecos`, starting and ending at base.

    Returns {"ordem": [indices into the given list], "km": float,
    "minutos": int, "origem": str}. The route is a round trip (leaves from and
    returns to the base address).
    Raises MapsError on missing config or when no route is found.
    """
    enderecos = [e.strip() for e in enderecos if e and e.strip()]
    if not enderecos:
        raise MapsError("nenhum endereço de entrega pra montar rota")

    key = _api_key()
    origem = _base_endereco()

    body = {
        "origin": {"address": origem},
        "destination": {"address": origem},  # round trip back home
        "intermediates": [{"address": e} for e in enderecos],
        "travelMode": "DRIVE",
        "optimizeWaypointOrder": True,
        "languageCode": "pt-BR",
        "units": "METRIC",
    }
    field_mask = (
        "routes.optimizedIntermediateWaypointIndex,"
        "routes.distanceMeters,routes.duration"
    )
    data = _post_routes(body, field_mask, key)
    rotas = data.get("routes") or []
    if not rotas:
        raise MapsError("não achei uma rota de carro pra esses endereços")

    r = rotas[0]
    ordem = r.get("optimizedIntermediateWaypointIndex")
    if not ordem:  # single stop or no optimization returned → keep input order
        ordem = list(range(len(enderecos)))

    metros = r.get("distanceMeters") or 0
    return {
        "ordem": ordem,
        "km": round(metros / 1000, 1),
        "minutos": round(_parse_seconds(r.get("duration", "")) / 60),
        "origem": origem,
    }
