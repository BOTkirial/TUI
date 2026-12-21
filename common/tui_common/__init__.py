"""Briques partagées entre les TUI (HTTP, SQL, Docker)."""

from .baseapp import COMMON_CSS, BaseApp
from .clipboard import to_clipboard
from .dialogs import ChoicePrompt, ConfirmPrompt, Dialog, InputPrompt, cancel_button
from .files import write_private
from .hostpath import copy_host_path, host_path, own_container_id
from .lists import CountLabel, FilterInput, FilterKeys, PickList
from .screens import (
    FULLSCREEN_BINDING,
    TAB_BINDINGS,
    DiscardGuard,
    FullscreenMixin,
    HomeScreen,
    page_header,
    switch_tab,
)
from .status import StatusLine
from .tables import AutoWidthTable, CopyTable, SortState
from .textareas import SubmitTextArea, TextViewer
from .textfilter import filter_terms, matches
from .threads import call_ui

__all__ = [
    "AutoWidthTable",
    "BaseApp",
    "COMMON_CSS",
    "ChoicePrompt",
    "ConfirmPrompt",
    "CopyTable",
    "CountLabel",
    "Dialog",
    "DiscardGuard",
    "FULLSCREEN_BINDING",
    "FilterInput",
    "FilterKeys",
    "FullscreenMixin",
    "HomeScreen",
    "InputPrompt",
    "PickList",
    "SortState",
    "StatusLine",
    "SubmitTextArea",
    "TAB_BINDINGS",
    "TextViewer",
    "call_ui",
    "cancel_button",
    "copy_host_path",
    "filter_terms",
    "host_path",
    "matches",
    "own_container_id",
    "page_header",
    "switch_tab",
    "to_clipboard",
    "write_private",
]
