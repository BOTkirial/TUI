"""Lecture et écriture des requêtes `.http` (format type REST Client / IntelliJ).

Un fichier = une requête, le nom de fichier sert de nom affiché :

    GET https://api.example.com/users/{{ID}}
    Authorization: Bearer {{token}}

    { "body": "éventuel" }

Les fichiers peuvent être rangés dans des sous-dossiers du répertoire des requêtes.
`Authorization: Basic {{user}}:{{password}}` peut s'écrire en clair : il est
encodé en base64 à l'envoi, une fois les variables remplacées.
"""

from __future__ import annotations

import os
import re
import shutil
from dataclasses import dataclass, field
from pathlib import Path

# ordre d'affichage dans le sélecteur de méthode
METHODS = ("GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS", "TRACE")

# version HTTP optionnelle en fin de ligne de requête (`GET /x HTTP/1.1`)
_HTTP_VERSION_RE = re.compile(r"\s+HTTP/\d(?:\.\d)?\s*$")


@dataclass
class HttpRequest:
    name: str = "Nouvelle requête"
    method: str = "GET"
    url: str = ""
    headers: dict[str, str] = field(default_factory=dict)
    body: str = ""
    # sous-dossier relatif au répertoire des requêtes ("" = racine, séparateur `/`)
    folder: str = ""

    def headers_text(self) -> str:
        return format_headers(self.headers)


def format_headers(headers: dict[str, str]) -> str:
    return "\n".join(f"{k}: {v}" for k, v in headers.items())


def invalid_header_lines(lines: list[str]) -> list[str]:
    """Lignes non vides sans `:`, ignorées par `parse_headers`."""
    return [line.strip() for line in lines if line.strip() and ":" not in line]


def clear_basic_credentials(value: str) -> str | None:
    """`user:password` d'une valeur `Basic user:password` écrite en clair, sinon None.

    Du base64 ne contient jamais `:` : une valeur déjà encodée renvoie None.
    """
    scheme, _, credentials = value.strip().partition(" ")
    credentials = credentials.strip()
    if scheme.lower() != "basic" or ":" not in credentials:
        return None
    return credentials


def parse_headers(lines: list[str]) -> dict[str, str]:
    headers: dict[str, str] = {}
    for line in lines:
        if ":" in line:
            key, _, value = line.partition(":")
            headers[key.strip()] = value.strip()
    return headers


def _parse_block(name: str, lines: list[str]) -> HttpRequest | None:
    # on saute les commentaires et lignes vides en tête
    idx = 0
    while idx < len(lines):
        stripped = lines[idx].strip()
        if stripped and not stripped.startswith(("#", "//", "@")):
            break
        idx += 1
    else:
        return None  # bloc sans ligne de requête

    # ligne "METHOD URL [HTTP/x]" ; l'URL peut contenir des espaces (`?q=a b`)
    line = _HTTP_VERSION_RE.sub("", lines[idx].strip())
    first, _, rest = line.partition(" ")
    if first.upper() in METHODS:
        method, url = first.upper(), rest.strip()
    else:
        method, url = "GET", line
    idx += 1

    # en-têtes jusqu'à une ligne vide
    header_lines: list[str] = []
    while idx < len(lines) and lines[idx].strip():
        header_lines.append(lines[idx])
        idx += 1

    # corps = le reste (l'indentation de la 1re ligne est conservée)
    body = "\n".join(lines[idx + 1:]).strip("\n").rstrip() if idx < len(lines) else ""

    return HttpRequest(
        name=name,
        method=method,
        url=url,
        headers=parse_headers(header_lines),
        body=body,
    )


def parse_request_file(path: str | Path) -> HttpRequest | None:
    """Parse un fichier contenant **une** requête ; le nom vient du nom de fichier."""
    p = Path(path)
    if not p.is_file():
        return None
    # errors="replace" : un fichier non UTF-8 s'affiche (accents abîmés) au lieu de
    # faire échouer le chargement de toutes les requêtes ; illisible = ignoré
    try:
        lines = p.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return None
    # on tolère une éventuelle ligne de titre `###` héritée de l'ancien format
    if lines and lines[0].startswith("###"):
        lines = lines[1:]
    return _parse_block(p.stem, lines)


def walk_dir(directory: str | Path):
    """Parcourt `directory` hors dossiers cachés (`.git`…, jamais visités) :
    (dossier relatif en `a/b`, "" = racine ; sous-dossiers ; fichiers), triés."""
    base = Path(directory)
    if not base.is_dir():
        return
    for root, dirnames, filenames in os.walk(base):
        # élagage en place : os.walk ne descend pas dans les dossiers retirés
        dirnames[:] = sorted(d for d in dirnames if not d.startswith("."))
        rel = Path(root).relative_to(base).as_posix()
        yield ("" if rel == "." else rel), dirnames, sorted(filenames)


def load_requests_dir(directory: str | Path) -> list[HttpRequest]:
    """Charge récursivement les requêtes (un `*.http` = une requête).

    Le sous-dossier de chaque fichier est conservé dans `HttpRequest.folder` ;
    les dossiers cachés (`.git`…) sont ignorés.
    """
    requests: list[HttpRequest] = []
    for folder, _, filenames in walk_dir(directory):
        for filename in filenames:
            if filename.endswith(".http") and not filename.startswith("."):
                req = parse_request_file(Path(directory) / folder / filename)
                if req is not None:
                    req.folder = folder
                    requests.append(req)
    return requests


def list_request_folders(directory: str | Path) -> list[str]:
    """Sous-dossiers (relatifs, triés), y compris vides, hors dossiers cachés."""
    return sorted(
        f"{folder}/{d}" if folder else d
        for folder, dirnames, _ in walk_dir(directory)
        for d in dirnames
    )


def serialize_request(req: HttpRequest) -> str:
    """Sérialise une requête seule (sans séparateur `###`)."""
    def one_line(text: str) -> str:
        # un retour à la ligne (en-tête curl `$'…\n…'`) casserait le fichier
        return " ".join(text.splitlines())

    lines = [f"{req.method} {one_line(req.url)}"]
    for key, value in req.headers.items():
        lines.append(f"{one_line(key)}: {one_line(value)}")
    if req.body.strip():
        lines.append("")
        lines.append(req.body.rstrip())
    return "\n".join(lines) + "\n"


def split_request_path(raw: str) -> list[str]:
    """Segments de `dossier/…/nom` ; ValueError si un segment est invalide.

    Refuse `.`/`..` et les segments cachés : le chemin doit rester
    sous le répertoire des requêtes et être relu au prochain démarrage.
    """
    parts = [p.strip() for p in raw.strip().strip("/").split("/")]
    if any(not p or p.startswith(".") or "\\" in p for p in parts):
        raise ValueError("Nom de requête invalide")
    return parts


def request_path(directory: str | Path, name: str, folder: str = "") -> Path:
    """Chemin du fichier d'une requête (le nom affiché = nom de fichier)."""
    return Path(directory) / folder / f"{name}.http"


def save_request(directory: str | Path, req: HttpRequest) -> Path:
    """Écrit une requête dans `<directory>/<folder>/<nom>.http`."""
    path = request_path(directory, req.name, req.folder)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(serialize_request(req), encoding="utf-8")
    return path


def delete_request(directory: str | Path, req: HttpRequest) -> Path:
    """Supprime le fichier d'une requête (absent = jamais sauvée : rien à faire)."""
    path = request_path(directory, req.name, req.folder)
    path.unlink(missing_ok=True)
    return path


def folder_path(directory: str | Path, folder: str) -> Path:
    """Chemin d'un sous-dossier de requêtes ; refuse la racine et tout chemin
    qui sortirait du répertoire (lien symbolique, `..`)."""
    base = Path(directory).resolve()
    path = Path(directory) / folder
    if not folder or base not in path.resolve().parents:
        raise ValueError(f"Dossier invalide : {folder!r}")
    return path


def folder_files(directory: str | Path, folder: str) -> list[Path]:
    """Tous les fichiers du dossier et de ses sous-dossiers, cachés compris
    (ce que supprimerait `delete_request_folder`)."""
    path = folder_path(directory, folder)
    return [Path(root) / f for root, _, files in os.walk(path) for f in files]


def delete_request_folder(directory: str | Path, folder: str) -> None:
    """Supprime un dossier de requêtes et tout son contenu (absent : rien à faire).

    Un lien symbolique n'est pas suivi : `rmtree` le refuse (OSError).
    """
    path = folder_path(directory, folder)
    if path.exists() or path.is_symlink():
        shutil.rmtree(path)
