"""Écriture de fichiers contenant des secrets (mots de passe, jetons, requêtes)."""

from __future__ import annotations

import os
import tempfile
from pathlib import Path


def write_private(path: str | Path, text: str, dir_mode: int | None = None) -> None:
    """Écrit `text` dans `path`, lisible du seul propriétaire (0600), de façon atomique.

    Fichier temporaire (créé en 0600 par mkstemp) dans le même dossier puis
    renommage : une écriture interrompue (disque plein, arrêt) ne laisse jamais
    un fichier tronqué, et le contenu n'est à aucun moment lisible par d'autres.
    `dir_mode` : droits du dossier s'il doit être créé.
    """
    path = Path(path)
    if dir_mode is None:
        path.parent.mkdir(parents=True, exist_ok=True)
    else:
        path.parent.mkdir(mode=dir_mode, parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
