"""Zones de texte partagées par les TUI."""

from __future__ import annotations

from textual.binding import Binding
from textual.message import Message
from textual.widgets import TextArea


class SubmitTextArea(TextArea):
    """Zone de texte : Entrée valide, shift+Entrée insère un saut de ligne."""

    # priority : passe avant la gestion native d'Entrée par TextArea ;
    # alt+Entrée / ctrl+j = repli pour les terminaux qui ne distinguent
    # pas shift+Entrée d'Entrée
    BINDINGS = [
        Binding("enter", "submit", show=False, priority=True),
        Binding("shift+enter,alt+enter,ctrl+j", "newline", show=False, priority=True),
    ]

    class Submitted(Message):
        """Validation du contenu (exécution d'une requête, saisie d'une cellule)."""

    def action_submit(self) -> None:
        self.post_message(self.Submitted())

    def action_newline(self) -> None:
        # remplace la sélection éventuelle, comme une frappe normale
        self.replace("\n", *self.selection)


class TextViewer(TextArea):
    """Texte en lecture seule (réponse HTTP, docker inspect…) ;
    sans sélection, ctrl+shift+c copie tout le contenu."""

    def __init__(self, text: str = "", **kwargs) -> None:
        kwargs.setdefault("read_only", True)
        super().__init__(text, **kwargs)

    def copy_text(self) -> str:
        """Hook de copie de BaseApp : tout le texte."""
        return self.text
