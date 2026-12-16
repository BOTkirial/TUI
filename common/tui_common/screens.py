"""Écrans et comportements d'écran partagés : accueil, en-tête, plein écran,
avertissement avant abandon."""

from __future__ import annotations

from rich.text import Text
from textual.app import ComposeResult
from textual.binding import Binding
from textual.dom import DOMNode
from textual.screen import Screen
from textual.widget import Widget
from textual.widgets import Label, TabbedContent, Tabs

# mêmes touches dans toutes les TUI (à placer dans les BINDINGS de l'écran :
# Textual ne lit pas les BINDINGS d'un mixin)
FULLSCREEN_BINDING = Binding("ctrl+f", "toggle_fullscreen", "Plein écran")

# changement d'onglet (action `next_tab` de l'écran, voir `switch_tab`)
TAB_BINDINGS = [
    Binding("ctrl+pagedown", "next_tab(1)", "Onglet suivant", show=False),
    Binding("ctrl+pageup", "next_tab(-1)", "Onglet précédent", show=False),
]


def switch_tab(tabbed: TabbedContent, step: int) -> None:
    """Onglet suivant (step > 0) ou précédent de `tabbed`.

    Actions natives de la barre d'onglets : `TabbedContent.active` modifié deux
    fois de suite perd parfois le 2e changement.
    """
    tabs = tabbed.query_one(Tabs)
    if step > 0:
        tabs.action_next_tab()
    else:
        tabs.action_previous_tab()


class FullscreenMixin:
    """Plein écran (ctrl+f) : les widgets de classe `chrome` (titre, barres de
    boutons, éditeurs secondaires…) sont masqués et la zone principale prend
    toute la place. Échap en sort avant toute autre chose (`leave_fullscreen`).
    """

    FULLSCREEN_CLASS = "-fullscreen"

    def fullscreen_target(self) -> Widget | None:
        """Widget à focaliser quand le focus est dans une partie masquée."""
        return None

    def fullscreen_changed(self, full: bool) -> None:
        """Appelé après la bascule (libellé d'un bouton…)."""

    @property
    def is_fullscreen(self) -> bool:
        return self.has_class(self.FULLSCREEN_CLASS)

    def action_toggle_fullscreen(self) -> None:
        full = self.toggle_class(self.FULLSCREEN_CLASS).has_class(self.FULLSCREEN_CLASS)
        self.fullscreen_changed(full)
        focused = self.focused
        # le focus ne peut pas rester sur un widget masqué
        if full and (focused is None or _in_chrome(focused)):
            target = self.fullscreen_target()
            if target is not None:
                target.focus()

    def leave_fullscreen(self) -> bool:
        """Quitte le plein écran ; False s'il n'était pas actif."""
        if not self.is_fullscreen:
            return False
        self.action_toggle_fullscreen()
        return True


def _in_chrome(node: DOMNode) -> bool:
    return any(n.has_class("chrome") for n in node.ancestors_with_self)


class DiscardGuard:
    """Avertit une fois avant d'abandonner des modifications non enregistrées ;
    recommencer le même geste confirme l'abandon."""

    def __init__(self, node: DOMNode) -> None:
        self._node = node
        self._warned = False

    def reset(self) -> None:
        """Nouvelle modification : le prochain abandon avertira de nouveau."""
        self._warned = False

    def allow(self, dirty: bool, message: str) -> bool:
        """Faut-il continuer ? Non (avec avertissement) la première fois si `dirty`."""
        if not dirty or self._warned:
            return True
        self._warned = True
        self._node.notify(message, severity="warning")
        return False


class HomeScreen(Screen):
    """Écran d'accueil (liste principale) : bloc centré `.home`, compacté sur un
    terminal bas (classe -short, moins de 30 lignes) pour garder boutons et
    ligne d'état visibles en 80x24."""

    VERTICAL_BREAKPOINTS = [(0, "-short"), (30, "-tall")]
    DEFAULT_CLASSES = "home-screen"


def page_header(title: str, hint: str = "") -> ComposeResult:
    """Titre d'écran (et ligne d'aide), masqués en plein écran."""
    # Text : titres construits avec des noms de fichiers, tables, conteneurs…
    yield Label(Text(title), classes="title chrome")
    if hint:
        yield Label(Text(hint), classes="hint chrome")
