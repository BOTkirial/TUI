"""Listes filtrables partagées par les TUI : champ filtre, liste de choix, compteur.

Toutes les listes (requêtes HTTP, connexions et tables SQL, onglets Docker,
historique…) se manipulent de la même façon :

- la frappe d'un caractère sur la liste part dans le champ filtre ;
- depuis le champ, ↑↓ / PgPréc / PgSuiv déplacent le curseur de la liste ;
- Entrée dans le champ = Entrée sur la liste ;
- Suppr en fin de saisie = suppression de l'élément courant (si l'écran le permet).

`FilterKeys` porte ce comportement : à mélanger à l'écran ou au conteneur qui
contient le champ et la liste.
"""

from __future__ import annotations

from typing import Iterable

from rich.text import Text
from textual import events
from textual.widget import Widget
from textual.widgets import Input, OptionList, Static

from .textfilter import filter_terms

# touches du champ filtre transmises à la liste (action de la liste appelée)
_CURSOR_KEYS = {
    "up": "cursor_up",
    "down": "cursor_down",
    "pageup": "page_up",
    "pagedown": "page_down",
}


class FilterInput(Input):
    """Champ filtre d'une liste.

    `select_on_focus=False` : la lettre redirigée depuis la liste serait sinon
    sélectionnée au focus, puis écrasée par la suivante.
    """

    def __init__(self, placeholder: str = "filtrer…", **kwargs) -> None:
        kwargs.setdefault("select_on_focus", False)
        super().__init__(placeholder=placeholder, **kwargs)
        self.add_class("filter")

    @property
    def terms(self) -> list[str]:
        """Mots du filtre, en minuscules (voir `textfilter.matches`)."""
        return filter_terms(self.value)

    def set_quietly(self, value: str) -> None:
        """Change la saisie sans émettre `Input.Changed` (la liste est reconstruite à part)."""
        with self.prevent(Input.Changed):
            self.value = value


class PickList(OptionList):
    """Liste de choix sans retour circulaire en bout de liste (comme les arbres
    et tableaux ; OptionList repart du début par défaut).

    OptionList plutôt que ListView : pas un widget monté par élément, le filtre
    reste fluide avec des milliers d'éléments.
    """

    def action_cursor_up(self) -> None:
        if self.highlighted is None or self.highlighted > 0:
            super().action_cursor_up()

    def action_cursor_down(self) -> None:
        if self.highlighted is None or self.highlighted < self.option_count - 1:
            super().action_cursor_down()

    def set_labels(self, labels: Iterable[str | Text], highlight: int = 0) -> None:
        """Remplace le contenu et surligne l'élément `highlight` (borné à la liste)."""
        self.clear_options()
        # Text : un nom contenant `[` ne doit pas être lu comme du markup
        self.add_options(label if isinstance(label, Text) else Text(label) for label in labels)
        count = self.option_count
        self.highlighted = min(max(highlight, 0), count - 1) if count else None


class CountLabel(Static):
    """Compteur sous une liste filtrable : « 3 / 12 requête(s) »."""

    DEFAULT_CLASSES = "count"

    def show_count(self, shown: int, total: int, noun: str, extra: str = "") -> None:
        text = f"{shown} / {total} {noun}" if shown != total else f"{total} {noun}"
        self.update(Text(f"{text}{extra}"))


class FilterKeys:
    """Comportement « champ filtre + liste », à mélanger à un `Screen` ou un conteneur.

    La classe fournit `filter_input` et `list_widget` (attributs ou propriétés)
    et peut redéfinir les points d'extension :

    - `filter_changed()` : le texte du filtre a changé (reconstruire la liste) ;
    - `filter_submitted()` : Entrée dans le champ (défaut : Entrée sur la liste) ;
    - `filter_delete()` : Suppr en fin de saisie ; renvoie True si traité
      (défaut : False, la touche garde son effet dans le champ).
    """

    filter_input: Input
    list_widget: Widget

    def filter_changed(self) -> None:
        """Le texte du filtre a changé."""

    def filter_submitted(self) -> None:
        """Entrée dans le champ filtre : comme Entrée sur la liste."""
        widget = self.list_widget
        # OptionList : `select` ; Tree / DataTable : `select_cursor`
        action = getattr(widget, "action_select_cursor", None) or getattr(widget, "action_select")
        action()

    def filter_delete(self) -> bool:
        """Suppr à la fin du champ filtre ; True si la suppression a été prise en charge."""
        return False

    def clear_filter(self) -> bool:
        """Vide le filtre ; False s'il l'était déjà (Échap peut alors servir à autre chose)."""
        if not self.filter_input.value:
            return False
        self.filter_input.value = ""
        return True

    # --- évènements ---------------------------------------------------------------
    def on_input_changed(self, event: Input.Changed) -> None:
        if event.input is self.filter_input:
            event.stop()
            self.filter_changed()

    def on_input_submitted(self, event: Input.Submitted) -> None:
        if event.input is self.filter_input:
            event.stop()
            self.filter_submitted()

    def on_key(self, event: events.Key) -> None:
        filter_input, widget = self.filter_input, self.list_widget
        focused = filter_input.screen.focused
        if focused is filter_input:
            action = _CURSOR_KEYS.get(event.key)
            if action is not None:
                method = getattr(widget, f"action_{action}", None)
                if method is not None:
                    method()
                event.stop()
                event.prevent_default()
            elif (
                event.key == "delete"
                and filter_input.cursor_position >= len(filter_input.value)
                and self.filter_delete()
            ):
                event.stop()
                event.prevent_default()
        # frappe d'un caractère sur la liste : redirigée vers le filtre
        # (sauf espace, qui plie/déplie un nœud d'arbre)
        elif (
            focused is widget and event.is_printable
            and event.character and event.key != "space"
        ):
            filter_input.focus()
            filter_input.insert_text_at_cursor(event.character)
            event.stop()
            event.prevent_default()
