"""Ligne d'état sous un écran (progression ⏳, succès ✓, erreur ✗)."""

from __future__ import annotations

from rich.text import Text
from textual.widgets import Static


class StatusLine(Static):
    """Ligne d'état ; le texte n'est jamais lu comme du markup (messages d'erreur,
    noms de fichiers ou de tables contenant des `[`).

    `hide_empty` : masquée quand elle est vide, pour rendre sa place au contenu.
    """

    def __init__(self, text: str = "", *, hide_empty: bool = False, id: str = "status", **kwargs):
        super().__init__(Text(text), id=id, **kwargs)
        self._hide_empty = hide_empty
        if hide_empty:
            self.display = bool(text)

    def set_text(self, text: str) -> None:
        self.update(Text(text))
        if self._hide_empty:
            self.display = bool(text)
