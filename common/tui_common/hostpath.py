"""Conteneur qui exécute la TUI et traduction de ses chemins en chemins de l'hôte.

Dans Docker, `/work/...` n'a pas de sens pour l'hôte (éditeur, terminal) : le
chemin hôte est retrouvé dans les montages du conteneur (`docker inspect`, le
CLI et le socket Docker étant disponibles dans l'image).
"""

from __future__ import annotations

import json
import re
import subprocess
from functools import cache
from pathlib import Path, PurePosixPath

from textual.app import App

from .clipboard import to_clipboard

_CONTAINER_ID = re.compile(r"/containers/([0-9a-f]{64})/")


def own_container_id() -> str:
    """ID (12 caractères) du conteneur qui exécute la TUI, "" hors Docker.

    Lu dans les montages de /etc/hostname, /etc/hosts… que Docker fait depuis
    `/var/lib/docker/containers/<id>/` (le nom d'hôte ne sert à rien : le
    conteneur `tui` est en `network_mode: host`, il a celui de la machine).
    """
    try:
        with open("/proc/self/mountinfo", encoding="utf-8") as f:
            m = _CONTAINER_ID.search(f.read())
    except OSError:
        return ""
    return m[1][:12] if m else ""


@cache
def _mounts(container: str) -> list[tuple[PurePosixPath, str]]:
    """(destination dans le conteneur, source sur l'hôte), destinations les plus
    longues d'abord : le montage le plus précis l'emporte. Lu une fois par
    session (les montages d'un conteneur ne changent pas)."""
    try:
        out = subprocess.run(
            ["docker", "inspect", "--format", "{{json .Mounts}}", container],
            capture_output=True, text=True, timeout=5, check=True,
        ).stdout
        mounts = json.loads(out) or []
    except (OSError, subprocess.SubprocessError, ValueError):
        return []
    pairs = [
        (PurePosixPath(m["Destination"]), m["Source"])
        for m in mounts
        if m.get("Destination") and m.get("Source")
    ]
    return sorted(pairs, key=lambda p: len(p[0].parts), reverse=True)


def host_path(path: str | Path) -> str | None:
    """Chemin de `path` vu de l'hôte : inchangé hors Docker, None si aucun
    montage ne le contient (ou si `docker inspect` échoue)."""
    resolved = PurePosixPath(Path(path).resolve())
    container = own_container_id()
    if not container:
        return str(resolved)
    for dest, source in _mounts(container):
        if resolved == dest or dest in resolved.parents:
            return str(PurePosixPath(source) / resolved.relative_to(dest))
    return None


def copy_host_path(app: App, path: str | Path) -> None:
    """Copie le chemin hôte de `path` dans le presse-papiers (à coller dans un
    éditeur ou un terminal hors du conteneur) ; à défaut, le chemin du conteneur
    avec un avertissement."""
    text = host_path(path)
    if text is None:
        # hors des montages ou docker inspect en échec : mieux que rien
        text = str(Path(path).resolve())
        app.notify(
            f"Chemin sur l'hôte introuvable, chemin du conteneur copié : {text}",
            severity="warning",
        )
    else:
        app.notify(f"Chemin copié : {text}", timeout=3)
    to_clipboard(app, text)
