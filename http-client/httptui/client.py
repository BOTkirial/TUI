"""Exécution d'une requête HTTP et mise en forme de la réponse."""

from __future__ import annotations

import base64
import json
import time
from dataclasses import dataclass, field
from http.cookiejar import CookieJar

import httpx

from .httpfile import HttpRequest, clear_basic_credentials


@dataclass
class HttpResult:
    status: int
    reason: str
    elapsed_ms: float
    size: int
    headers: dict[str, str]
    body: str
    error: str | None = None
    # redirections suivies avant la réponse finale : « 302 https://… »
    redirects: list[str] = field(default_factory=list)
    # envoyée sans vérifier le certificat TLS (bascule de la palette)
    tls_unverified: bool = False


class _NoCookieJar(CookieJar):
    """Jar qui ne retient aucun cookie reçu.

    Le client est partagé entre toutes les requêtes (et le fuzzing) : un
    `Set-Cookie` mémorisé serait renvoyé en douce aux requêtes suivantes et
    fausserait les tests (requête « non authentifiée », brute force…). Seul
    l'en-tête `Cookie` écrit dans la requête est envoyé (y compris pendant
    une chaîne de redirections : un cookie posé par un 302 n'est pas suivi).
    """

    def extract_cookies(self, response, request) -> None:
        pass

    def set_cookie(self, cookie) -> None:
        pass


def _encode_basic_auth(headers: dict[str, str]) -> dict[str, str]:
    """En-têtes à envoyer : `Authorization: Basic user:password` en clair encodé en base64.

    Fait ici, au dernier moment, pour que variables d'environnement et
    balises de fuzzing aient déjà été remplacées.
    """
    encoded = {}
    for key, value in headers.items():
        credentials = clear_basic_credentials(value) if key.lower() == "authorization" else None
        if credentials is not None:
            value = "Basic " + base64.b64encode(credentials.encode("utf-8")).decode()
        encoded[key] = value
    return encoded


def make_client(timeout: float = 30.0, verify: bool = True) -> httpx.AsyncClient:
    """Crée un client réutilisable (connexions persistantes / keep-alive).

    `verify=False` accepte tout certificat TLS (auto-signé, expiré, autre nom) :
    client distinct, pour ne pas mélanger ses connexions avec celles vérifiées.
    """
    return httpx.AsyncClient(
        # le jar lui-même : un `httpx.Cookies` serait recopié dans un CookieJar standard
        timeout=timeout, follow_redirects=True, cookies=_NoCookieJar(), verify=verify,
    )


async def send_request(
    request: HttpRequest,
    timeout: float = 30.0,
    client: httpx.AsyncClient | None = None,
) -> HttpResult:
    """Envoie une requête et renvoie un résultat normalisé (jamais d'exception).

    Si `client` est fourni, il est réutilisé (keep-alive) ; sinon un client
    jetable est créé le temps de l'appel.
    """
    start = time.perf_counter()
    headers = _encode_basic_auth(request.headers) or None
    try:
        if client is not None:
            response = await client.request(
                request.method,
                request.url,
                headers=headers,
                content=request.body.encode("utf-8") if request.body else None,
            )
        else:
            async with make_client(timeout) as owned:
                response = await owned.request(
                    request.method,
                    request.url,
                    headers=headers,
                    content=request.body.encode("utf-8") if request.body else None,
                )
        elapsed = (time.perf_counter() - start) * 1000
        return HttpResult(
            status=response.status_code,
            reason=response.reason_phrase,
            elapsed_ms=elapsed,
            size=len(response.content),
            headers=dict(response.headers),
            body=_pretty_body(response),
            redirects=[f"{r.status_code} {r.url}" for r in response.history],
        )
    except Exception as exc:  # réseau, DNS, timeout, URL invalide...
        elapsed = (time.perf_counter() - start) * 1000
        return HttpResult(
            status=0, reason="ERREUR", elapsed_ms=elapsed, size=0,
            # str(exc) est souvent vide (timeouts httpx) : le type reste lisible
            headers={}, body="", error=f"{type(exc).__name__}: {exc}".rstrip(": "),
        )


def _pretty_body(response: httpx.Response) -> str:
    """Indente le JSON pour la lisibilité, sinon renvoie le texte brut."""
    content_type = response.headers.get("content-type", "")
    text = response.text
    if "json" in content_type:
        try:
            return json.dumps(response.json(), indent=2, ensure_ascii=False)
        except Exception:
            return text
    return text
