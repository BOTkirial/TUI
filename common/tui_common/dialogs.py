"""Fenêtres modales partagées par les TUI.

Toutes se ferment par Échap ou « Annuler » sans résultat (None, False pour
`ConfirmPrompt`) ; les boutons déclenchent des actions de l'écran
(`Button(action="screen.…")`) plutôt qu'un aiguillage dans `on_button_pressed`.
"""

from __future__ import annotations

from typing import Iterable, TypeVar

from rich.text import Text
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical
from textual.screen import ModalScreen
from textual.widgets import Button, Input, Label, OptionList

from .lists import PickList

ResultT = TypeVar("ResultT")
ValueT = TypeVar("ValueT")


def cancel_button(label: str = "Annuler") -> Button:
    """Bouton qui ferme la fenêtre sans résultat."""
    return Button(label, id="cancel", action="screen.cancel")


class Dialog(ModalScreen[ResultT]):
    """Fenêtre modale centrée (`#dialog`) ; Échap = Annuler (résultat None)."""

    BINDINGS = [Binding("escape", "cancel", "Annuler")]

    def action_cancel(self) -> None:
        self.dismiss(None)


class ConfirmPrompt(Dialog[bool]):
    """Demande de confirmation d'une action destructrice (bouton rouge).

    Entrée = confirmer (le bouton a le focus), Échap = annuler.
    """

    def __init__(self, message: str, ok_label: str = "OK"):
        super().__init__()
        self._message = message
        self._ok_label = ok_label

    def compose(self) -> ComposeResult:
        with Vertical(id="dialog"):
            # Text : un nom contenant `[` ne doit pas être lu comme du markup
            yield Label(Text(self._message), classes="section")
            with Horizontal(id="dialog-buttons"):
                yield Button(self._ok_label, variant="error", id="ok", action="screen.confirm")
                yield cancel_button()

    def on_mount(self) -> None:
        self.query_one("#ok", Button).focus()

    def action_confirm(self) -> None:
        self.dismiss(True)

    def action_cancel(self) -> None:
        self.dismiss(False)


class InputPrompt(Dialog[tuple[str, str]]):
    """Saisie d'une valeur (nom, chemin…).

    Résultat : (id du bouton : « ok » ou celui d'un bouton secondaire, saisie),
    ou None si annulé (ou validé vide).
    """

    def __init__(
        self,
        label: str,
        placeholder: str = "",
        ok_label: str = "OK",
        value: str = "",
        extra_buttons: Iterable[tuple[str, str]] = (),
    ):
        super().__init__()
        self._label = label
        self._placeholder = placeholder
        self._ok_label = ok_label
        self._value = value
        # boutons secondaires (id, libellé) : renvoient (id, saisie), même vide
        self._extra_buttons = list(extra_buttons)

    def compose(self) -> ComposeResult:
        with Vertical(id="dialog"):
            # Text : le libellé contient des noms de fichiers (un `[` serait du markup)
            yield Label(Text(self._label), classes="section")
            yield Input(self._value, placeholder=self._placeholder, id="value")
            with Horizontal(id="dialog-buttons"):
                yield Button(self._ok_label, variant="primary", id="ok", action="screen.submit")
                for button_id, label in self._extra_buttons:
                    yield Button(label, id=button_id, action=f"screen.extra('{button_id}')")
                yield cancel_button()

    def on_mount(self) -> None:
        self.query_one("#value", Input).focus()

    @property
    def value(self) -> str:
        return self.query_one("#value", Input).value

    def action_submit(self) -> None:
        self.dismiss(("ok", self.value) if self.value else None)

    def action_extra(self, button_id: str) -> None:
        self.dismiss((button_id, self.value))

    def on_input_submitted(self, event: Input.Submitted) -> None:
        self.action_submit()


class ChoicePrompt(Dialog[ValueT]):
    """Choix d'une valeur dans une courte liste ; résultat = valeur choisie, None si annulé."""

    def __init__(
        self,
        label: str,
        choices: Iterable[tuple[ValueT, str | Text]],
        default: ValueT | None = None,
        ok_label: str = "OK",
    ):
        super().__init__()
        self._label = label
        self._choices = list(choices)
        self._default = default
        self._ok_label = ok_label

    def compose(self) -> ComposeResult:
        with Vertical(id="dialog"):
            yield Label(Text(self._label), classes="section")
            yield PickList(id="choices", classes="framed")
            with Horizontal(id="dialog-buttons"):
                yield Button(self._ok_label, variant="primary", id="ok", action="screen.submit")
                yield cancel_button()

    def on_mount(self) -> None:
        values = [value for value, _ in self._choices]
        options = self.query_one("#choices", PickList)
        # pré-sélection : choix par défaut (ex. dernier utilisé), sinon le premier
        default = values.index(self._default) if self._default in values else 0
        options.set_labels((label for _, label in self._choices), highlight=default)
        options.focus()

    def action_submit(self) -> None:
        index = self.query_one("#choices", PickList).highlighted
        self.dismiss(self._choices[index][0] if index is not None else None)

    def on_option_list_option_selected(self, event: OptionList.OptionSelected) -> None:
        self.action_submit()
