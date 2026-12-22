"""TUI client HTTP : éditeur de requêtes, import curl, fuzzing."""

from __future__ import annotations

import asyncio
import json
import os
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from pathlib import Path

import httpx
from rich.text import Text
from textual import events, work
from textual.app import ComposeResult, SystemCommand
from textual.binding import Binding
from textual.containers import Horizontal, Vertical
from textual.screen import Screen
from textual.timer import Timer
from textual.widget import Widget
from textual.widgets import (
    Button,
    DataTable,
    Footer,
    Input,
    Label,
    Select,
    TabbedContent,
    TabPane,
    TextArea,
    Tree,
)
from textual.widgets.tree import TreeNode

from tui_common import (
    COMMON_CSS,
    FULLSCREEN_BINDING,
    TAB_BINDINGS,
    AutoWidthTable,
    BaseApp,
    ChoicePrompt,
    ConfirmPrompt,
    CountLabel,
    Dialog,
    DiscardGuard,
    FilterInput,
    FilterKeys,
    FullscreenMixin,
    HomeScreen,
    InputPrompt,
    SortState,
    StatusLine,
    TextViewer,
    cancel_button,
    copy_host_path,
    matches,
    page_header,
    switch_tab,
    to_clipboard,
)

from .client import HttpResult, make_client, send_request
from .curlimport import parse_curl, request_name
from .envfile import (
    ENV_PREFIX,
    EnvFile,
    env_path,
    list_folder_envs,
    load_envs_dir,
    read_merged_env,
    serialize_env,
    substitute,
    used_variables,
    valid_env_name,
    write_env_text,
)
from .fuzzer import Fuzzer
from .httpfile import (
    METHODS,
    HttpRequest,
    delete_request,
    delete_request_folder,
    folder_files,
    format_headers,
    invalid_header_lines,
    list_request_folders,
    load_requests_dir,
    parse_headers,
    request_path,
    save_request,
    split_request_path,
)
from .postman import parse_postman, to_postman

# colonnes du tableau de fuzzing : (clé de tri, libellé affiché)
FUZZ_COLUMNS = [
    ("idx", "#"),
    ("fuzz", "Fuzz"),
    ("status", "Statut"),
    ("time", "Temps (ms)"),
    ("size", "Taille"),
]

# clés de tri du tableau de fuzzing
_FUZZ_SORT_KEYS: dict[str, Callable] = {
    "idx": lambda r: r.idx,
    "fuzz": lambda r: r.label.lower(),
    "status": lambda r: r.result.status,
    "time": lambda r: r.result.elapsed_ms,
    "size": lambda r: r.result.size,
}

# corps de réponse conservé par requête, borné pour éviter les abus mémoire
_MAX_BODY_KEEP = 200_000

# corps affiché dans l'onglet Réponse : au-delà, TextArea rame (coloration, défilement)
_MAX_BODY_SHOW = 1_000_000

# délai d'attente avant d'appliquer le filtre de recherche (debounce)
_FILTER_DEBOUNCE = 0.25

# nombre de requêtes de fuzzing envoyées en parallèle (borne la charge)
_FUZZ_CONCURRENCY = 16

# avertissement avant d'abandonner des modifications (éditeur de requête, .env)
_UNSAVED = (
    "Modifications non enregistrées : ctrl+s pour enregistrer, "
    "Échap à nouveau pour les abandonner"
)

# même avertissement, avant d'ouvrir une autre requête depuis le panneau latéral
_UNSAVED_SWITCH = (
    "Modifications non enregistrées : ctrl+s pour enregistrer, "
    "rouvrir l'autre requête pour les abandonner"
)

@dataclass
class FuzzRow:
    """Une requête fuzzée et sa réponse (corps tronqué à `_MAX_BODY_KEEP`)."""

    idx: int
    label: str
    url: str
    result: HttpResult
    # corps en minuscules, calculé une fois : sert au filtre de recherche
    body_lower: str = field(init=False)

    def __post_init__(self) -> None:
        self.body_lower = self.result.body.lower()

    def cells(self) -> tuple[Text, ...]:
        """Cellules affichées, dans l'ordre de `FUZZ_COLUMNS`.

        En `Text` : DataTable lirait une `str` comme du markup, et les valeurs
        de fuzz (`[/]`, `user[$ne]`…) feraient planter l'app.
        """
        r = self.result
        status = r.reason if r.error else str(r.status)
        cells = (str(self.idx), self.label, status, f"{r.elapsed_ms:.0f}", str(r.size))
        return tuple(Text(c) for c in cells)


def _request_path(req: HttpRequest) -> str:
    """Chemin `dossier/nom` d'une requête : texte sur lequel porte le filtre."""
    return f"{req.folder}/{req.name}" if req.folder else req.name


def _env_display(env: EnvFile) -> str:
    """Chemin affiché `dossier/.env.nom` d'un environnement."""
    name = f"{ENV_PREFIX}{env.name}"
    return f"{env.folder}/{name}" if env.folder else name


def _leaf_path(item: HttpRequest | EnvFile) -> str:
    return _env_display(item) if isinstance(item, EnvFile) else _request_path(item)


def _leaf_key(item) -> tuple[bool, str, str] | None:
    """Identifie une feuille de l'arbre entre deux relectures du disque."""
    if isinstance(item, (HttpRequest, EnvFile)):
        return isinstance(item, EnvFile), item.folder, item.name
    return None


def _request_label(req: HttpRequest) -> Text:
    # Text plutôt que str : un nom contenant `[` ne doit pas être lu comme du markup
    return Text(f"{req.method}  {req.name}")


def _env_label(env: EnvFile) -> Text:
    return Text.assemble(("ENV", "italic"), f"  {ENV_PREFIX}{env.name}")


class RequestTree(Tree):
    """Arbre des requêtes et environnements : un clic sur une feuille la
    sélectionne sans l'ouvrir, sauf si `open_on_click` (panneau latéral).

    L'ouverture passe par Entrée (`select_cursor` → `NodeSelected`) ;
    un clic sur un dossier le plie/déplie toujours.
    """

    def __init__(self, *args, open_on_click: bool = False, **kwargs):
        super().__init__(*args, **kwargs)
        self._open_on_click = open_on_click

    async def _on_click(self, event: events.Click) -> None:
        if self._open_on_click:
            return  # Tree._on_click : curseur puis NodeSelected
        line = event.style.meta.get("line")
        node = self.get_node_at_line(line) if line is not None else None
        if node is not None and isinstance(node.data, (HttpRequest, EnvFile)):
            self.cursor_line = line
            # empêche Tree._on_click (appelé ensuite via la MRO) d'émettre NodeSelected
            event.prevent_default()


class CurlPrompt(Dialog[tuple[str, str]]):
    """Collage d'une commande curl + chemin (dossier/nom) où l'enregistrer."""

    def __init__(self, target: str = ""):
        super().__init__()
        self._target = target

    def compose(self) -> ComposeResult:
        with Vertical(id="dialog", classes="wide"):
            yield Label(
                "Commande curl (navigateur → « Copier en tant que cURL (bash) »)",
                classes="section",
            )
            yield TextArea(id="curl-command", soft_wrap=True, classes="framed")
            yield Label("Enregistrer sous (dossier/nom — vide = nom auto)", classes="section")
            yield Input(self._target, placeholder="dossier/ma-requête", id="target")
            with Horizontal(id="dialog-buttons"):
                yield Button("Importer", variant="primary", id="ok", action="screen.submit")
                yield cancel_button()

    def on_mount(self) -> None:
        self.query_one("#curl-command", TextArea).focus()

    def action_submit(self) -> None:
        command = self.query_one("#curl-command", TextArea).text
        target = self.query_one("#target", Input).value
        self.dismiss((command, target) if command.strip() else None)

    def on_input_submitted(self, event: Input.Submitted) -> None:
        self.action_submit()


# au-delà, un collage n'est pas inséré dans la TextArea (3,5 s pour 3 Mo, puis saisie poussive)
_BIG_PASTE = 100_000


def _count_requests(items) -> int:
    """Nombre de requêtes d'une liste `item` Postman (dossiers parcourus)."""
    if not isinstance(items, list):
        return 0
    return sum(
        _count_requests(i["item"]) if "item" in i else 1
        for i in items if isinstance(i, dict)
    )


class BigPasteArea(TextArea):
    """TextArea qui garde un gros collage en mémoire et n'en affiche qu'un résumé.

    `value` = texte collé s'il est gros, sinon le contenu de la zone ;
    toute modification du résumé abandonne le collage.
    """

    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self._big_text: str | None = None
        self._summary = ""

    @property
    def value(self) -> str:
        return self._big_text if self._big_text is not None else self.text

    def _on_paste(self, event: events.Paste) -> None:
        # Textual appelle ensuite TextArea._on_paste (insertion), sauf prevent_default
        if len(event.text) <= _BIG_PASTE:
            return
        event.prevent_default()
        self._big_text = event.text
        self._summary = f"⟨ JSON collé : {len(event.text) / 1e6:.1f} Mo{self._describe(event.text)} ⟩\n" \
            "(modifier ce texte annule le collage)"
        self.load_text(self._summary)

    @staticmethod
    def _describe(text: str) -> str:
        try:
            data = json.loads(text)
        except (ValueError, RecursionError) as exc:  # RecursionError : JSON trop imbriqué
            return f" — JSON invalide : {exc}"
        if not isinstance(data, dict):
            return ""
        if isinstance(data.get("info"), dict):
            try:
                count = _count_requests(data.get("item"))
            except RecursionError:
                count = "?"
            return f" — collection « {data['info'].get('name', '?')} », {count} requête(s)"
        if "values" in data:
            return f" — environnement « {data.get('name', '?')} »"
        return ""

    def on_text_area_changed(self, event: TextArea.Changed) -> None:
        if self._big_text is not None and self.text != self._summary:
            self._big_text = None


class PostmanPrompt(Dialog[tuple[str, str]]):
    """Collage d'un export Postman (collection ou environnement) + dossier cible."""

    def __init__(self, target: str = ""):
        super().__init__()
        self._target = target

    def compose(self) -> ComposeResult:
        with Vertical(id="dialog", classes="wide"):
            yield Label(
                Text(
                    "JSON exporté de Postman (collection v2.x ou environnement) "
                    f"— ou chemin du fichier, relatif à {self.app.root}"
                ),
                classes="section",
            )
            yield BigPasteArea(id="postman-json", soft_wrap=True, classes="framed")
            yield Label("Importer dans le dossier (vide = racine)", classes="section")
            yield Input(self._target, placeholder="dossier/", id="target")
            with Horizontal(id="dialog-buttons"):
                yield Button("Importer", variant="primary", id="ok", action="screen.submit")
                yield cancel_button()

    def on_mount(self) -> None:
        self.query_one("#postman-json", BigPasteArea).focus()

    def action_submit(self) -> None:
        source = self.query_one("#postman-json", BigPasteArea).value.strip()
        target = self.query_one("#target", Input).value
        self.dismiss((source, target) if source else None)

    def on_input_submitted(self, event: Input.Submitted) -> None:
        self.action_submit()


# choix « sans environnement » à l'envoi (un nom d'env ne peut pas être vide)
_NO_ENV = ""


def _env_prompt(folder: str, envs: list[str], default: str | None) -> ChoicePrompt[str]:
    """Choix de l'environnement d'envoi : nom, `_NO_ENV`, ou None si annulé."""
    where = f"« {folder}/ »" if folder else "la racine"
    choices = [(e, Text(f"{ENV_PREFIX}{e}")) for e in envs]
    choices.append((_NO_ENV, Text("(aucun environnement)", style="italic")))
    return ChoicePrompt(f"Environnement d'envoi ({where})", choices, default, "Envoyer")


class EnvScreen(Screen[EnvFile]):
    """Édition brute d'un fichier `.env.*` (format `NOM=valeur`)."""

    BINDINGS = [
        Binding("ctrl+s", "save", "Enregistrer"),
        Binding("escape", "back", "Retour"),
    ]

    def __init__(self, env: EnvFile):
        super().__init__()
        self._env = env
        self._saved = ""
        self._discard = DiscardGuard(self)

    def compose(self) -> ComposeResult:
        with Vertical(classes="page"):
            yield from page_header(
                f"Environnement — {_env_display(self._env)}",
                "Une variable par ligne : NOM=valeur (# = commentaire) — "
                "remplace {{NOM}} dans les requêtes de ce dossier et de ses sous-dossiers",
            )
            yield TextArea(id="env-text", classes="editor-area framed")
            yield StatusLine(hide_empty=True)
        yield Footer()

    @property
    def _path(self) -> Path:
        return env_path(self.app.requests_dir, self._env)

    def on_mount(self) -> None:
        try:
            self._saved = self._path.read_text(encoding="utf-8", errors="replace")
        except OSError as exc:
            self.query_one(StatusLine).set_text(f"✗ Lecture impossible : {exc}")
        area = self.query_one("#env-text", TextArea)
        area.text = self._saved
        area.focus()

    def on_text_area_changed(self, event: TextArea.Changed) -> None:
        self._discard.reset()

    def action_save(self) -> None:
        text = self.query_one("#env-text", TextArea).text
        try:
            # 0600 même si le fichier a été supprimé entre-temps (secrets)
            write_env_text(self._path, text)
        except OSError as exc:
            self.query_one(StatusLine).set_text(f"✗ Enregistrement impossible : {exc}")
            return
        self._saved = text
        self.query_one(StatusLine).set_text(f"✓ Enregistré dans {self._path}")

    def action_back(self) -> None:
        text = self.query_one("#env-text", TextArea).text
        if self._discard.allow(text != self._saved, _UNSAVED):
            self.dismiss(self._env)


class RequestBrowser(FilterKeys, Vertical):
    """Filtre + arbre des requêtes et environnements + compteur.

    Partagé par l'écran d'accueil et le panneau latéral de `RequestScreen`.
    L'écran reçoit `Tree.NodeSelected` (ouverture) ; Suppr en fin de filtre
    appelle son action `delete` s'il en a une.
    """

    def __init__(self, *, open_on_click: bool = False, **kwargs) -> None:
        super().__init__(**kwargs)
        self._open_on_click = open_on_click
        # nœud par dossier ("" = racine) ; dossiers sur disque
        self._folder_nodes: dict[str, TreeNode] = {}
        self.folders: list[str] = []
        # dossiers dépliés hors filtre (le filtre déplie tout, on restaure ensuite)
        self._expanded: set[str] = set()
        self._filtering = False

    def compose(self) -> ComposeResult:
        yield FilterInput("filtrer les requêtes…", id="request-filter")
        yield RequestTree(
            "requests", id="requests", classes="framed list",
            open_on_click=self._open_on_click,
        )
        yield CountLabel()

    @property
    def filter_input(self) -> FilterInput:
        return self.query_one("#request-filter", FilterInput)

    @property
    def list_widget(self) -> RequestTree:
        return self.query_one("#requests", RequestTree)

    def show(self, select: HttpRequest | EnvFile | None, expanded: set[str]) -> None:
        """Reconstruit l'arbre depuis la mémoire (dossiers relus sur disque).

        Contrairement à une relecture du disque, garde les requêtes créées mais
        pas encore enregistrées.
        """
        self.folders = list_request_folders(self.app.requests_dir)
        self._expanded = set(expanded)
        self._build_tree()
        self.focus_leaf(select)

    def _build_tree(self) -> None:
        """(Re)construit l'arbre depuis `app.envs` + `app.requests`, restreint par le filtre.

        Dans chaque dossier : sous-dossiers, puis environnements, puis requêtes.
        """
        tree = self.list_widget
        tree.clear()
        tree.show_root = False
        tree.root.expand()
        self._folder_nodes = {"": tree.root}
        terms = self.filter_input.terms
        items = [*self.app.envs, *self.app.requests]
        if terms:
            # seuls les dossiers menant à un résultat, tous dépliés ;
            # créés avant les requêtes pour garder l'ordre dossiers d'abord
            found = [i for i in items if matches(_leaf_path(i), terms)]
            needed = {i.folder for i in found}
            for folder in self.folders:
                if folder in needed:
                    self._folder_node(folder)
            for item in found:
                self.add_leaf_node(item)
            for node in self._folder_nodes.values():
                node.expand()
        else:
            # dossiers d'abord (y compris vides) : ils précèdent les fichiers
            # de leur parent, comme dans un explorateur
            for folder in self.folders:
                self._folder_node(folder)
            for folder in self._expanded:
                if folder in self._folder_nodes:
                    self._folder_nodes[folder].expand()
            for item in items:
                self.add_leaf_node(item)
        self.update_count()

    def update_count(self) -> None:
        shown = sum(isinstance(n.data, HttpRequest) for n in self.iter_nodes())
        self.query_one(CountLabel).show_count(shown, len(self.app.requests), "requête(s)")

    def rebuild(self, select: HttpRequest | EnvFile | None) -> None:
        """Reconstruit l'arbre depuis la mémoire en gardant les dossiers dépliés à la main."""
        self._expanded = self.expanded_folders()
        self._build_tree()
        self.focus_leaf(select)

    def expanded_folders(self) -> set[str]:
        """Dossiers dépliés hors filtre (pendant un filtre : l'état d'avant)."""
        if self._filtering:
            return set(self._expanded)
        return {f for f, n in self._folder_nodes.items() if f and n.is_expanded}

    def filter_changed(self) -> None:
        filtering = bool(self.filter_input.terms)
        if filtering and not self._filtering:
            # mémorise les dossiers dépliés avant que le filtre ne déplie tout
            self._expanded = self.expanded_folders()
        self._filtering = filtering
        under_cursor = self.cursor_item()
        self._build_tree()
        # filtre : 1er résultat ; filtre vidé : on reste sur la requête choisie
        keep = under_cursor if not filtering and _leaf_key(under_cursor) else None
        self.focus_leaf(keep)

    def filter_submitted(self) -> None:
        # exécuté par l'arbre : appelé ici, NodeSelected aurait ce conteneur pour
        # émetteur, et Textual arrête sa remontée chez l'émetteur (avant l'écran)
        tree = self.list_widget
        tree.call_later(tree.action_select_cursor)

    def filter_delete(self) -> bool:
        delete = getattr(self.screen, "action_delete", None)
        if delete is None:
            return False
        delete()
        return True

    def iter_nodes(self):
        """Nœuds de l'arbre, dans l'ordre d'affichage."""
        pending = [self.list_widget.root]
        while pending:
            node = pending.pop()
            yield node
            pending.extend(reversed(node.children))

    def _node_for(self, item: HttpRequest | EnvFile) -> TreeNode | None:
        """Nœud affichant `item` (par identité), None s'il est masqué par le filtre."""
        return next((n for n in self.iter_nodes() if n.data is item), None)

    def _folder_node(self, folder: str) -> TreeNode:
        """Nœud du dossier `folder`, créé (avec ses parents) au besoin."""
        node = self._folder_nodes.get(folder)
        if node is None:
            parent, _, leaf = folder.rpartition("/")
            node = self._folder_node(parent).add(
                Text(f"{leaf}/", style="bold"), data=folder
            )
            self._folder_nodes[folder] = node
        return node

    def add_leaf_node(self, item: HttpRequest | EnvFile) -> TreeNode:
        label = _env_label(item) if isinstance(item, EnvFile) else _request_label(item)
        return self._folder_node(item.folder).add_leaf(label, data=item)

    def focus_leaf(self, item: HttpRequest | EnvFile | None) -> None:
        """Curseur sur `item` s'il est affiché, sinon sur la 1re feuille visible.

        Recherche par identité puis par `_leaf_key` : après une relecture du
        disque, l'objet est une nouvelle instance.
        """
        node = self._node_for(item) if item is not None else None
        if node is None and item is not None:
            key = _leaf_key(item)
            node = next((n for n in self.iter_nodes() if _leaf_key(n.data) == key), None)
        if node is None:
            node = next((n for n in self.iter_nodes() if _leaf_key(n.data)), None)
        if node is None:
            return
        parent = node.parent
        while parent is not None:
            parent.expand()
            parent = parent.parent
        tree = self.list_widget
        # Tree calcule les lignes paresseusement : lire last_line force ce calcul,
        # sinon node.line vaut encore -1 et le curseur tombe sur la 1re ligne
        tree.last_line
        tree.move_cursor(node)

    def cursor_item(self) -> HttpRequest | EnvFile | str | None:
        """Donnée du nœud sous le curseur (requête, environnement ou dossier)."""
        node = self.list_widget.cursor_node
        return node.data if node is not None else None

    def folder_prefix(self) -> str:
        """`dossier/` sous le curseur (celui de la requête si c'est une requête),
        pour pré-remplir un chemin ("" à la racine)."""
        item = self.cursor_item()
        folder = item.folder if isinstance(item, (HttpRequest, EnvFile)) else item or ""
        return f"{folder}/" if folder else ""


class RequestListScreen(HomeScreen):
    """Écran d'accueil : choix (ou création) de la requête à ouvrir."""

    BINDINGS = [
        Binding("ctrl+n", "new", "Nouvelle"),
        # aussi proposé par la fenêtre « Nouvelle » : masqué du pied de page
        Binding("ctrl+o", "import_curl", "Import curl", show=False),
        # priority : sinon ctrl+e (fin de ligne) est pris par le champ filtre
        Binding("ctrl+e", "export_postman", "Export Postman", priority=True),
        Binding("f5", "reload", "Actualiser"),
        Binding("delete", "delete", "Supprimer"),
        Binding("escape", "clear_filter", "Effacer filtre"),
    ]

    def compose(self) -> ComposeResult:
        with Vertical(classes="home"):
            yield from page_header(
                "HTTP TUI — Requêtes",
                "Tape pour filtrer · ↑↓ pour choisir · Entrée pour ouvrir (requête ou .env.*) "
                "· Suppr pour supprimer",
            )
            yield RequestBrowser()
            with Horizontal(classes="button-row"):
                yield Button("Nouvelle", variant="success", action="screen.new")
                yield Button("Ouvrir", variant="primary", action="screen.open")
                yield Button("Actualiser", action="screen.reload")
                yield Button("Supprimer", variant="error", action="screen.delete")
            yield StatusLine()
        yield Footer()

    @property
    def browser(self) -> RequestBrowser:
        return self.query_one(RequestBrowser)

    def on_mount(self) -> None:
        self._load_requests()
        self.browser.filter_input.focus()

    def _set_status(self, text: str) -> None:
        self.query_one(StatusLine).set_text(text)

    def _load_requests(
        self,
        select: tuple[bool, str, str] | None = None,
        expanded: set[str] = frozenset(),
    ) -> None:
        """(Re)lit le disque et reconstruit l'arbre.

        `select` = `_leaf_key` de la feuille sous le curseur (sinon la 1re requête) ;
        `expanded` = dossiers à garder dépliés.
        """
        self.app.requests = load_requests_dir(self.app.requests_dir)
        self.app.envs = load_envs_dir(self.app.requests_dir)
        target = next(
            (i for i in [*self.app.envs, *self.app.requests] if _leaf_key(i) == select),
            None,
        )
        self.browser.show(target, expanded)

    def _show(self, select: HttpRequest | EnvFile | None, expanded: set[str]) -> None:
        self.browser.show(select, expanded)

    def _expanded_folders(self) -> set[str]:
        return self.browser.expanded_folders()

    def _cursor_item(self) -> HttpRequest | EnvFile | str | None:
        return self.browser.cursor_item()

    def _folder_prefix(self) -> str:
        return self.browser.folder_prefix()

    # --- ouverture / retour ----------------------------------------------
    def _open_request(self, req: HttpRequest) -> None:
        self.app.push_screen(
            RequestScreen(req, self._expanded_folders()), self._request_closed
        )

    def _request_closed(self, req: HttpRequest | None) -> None:
        """Retour de l'éditeur : `req` = dernière version (sauvée ou non) de la
        requête affichée (le panneau latéral a pu en ouvrir une autre)."""
        # reconstruit : le libellé (méthode) a pu changer à la sauvegarde
        self.browser.rebuild(req)
        self.browser.filter_input.focus()

    def _add_and_open(self, req: HttpRequest) -> None:
        """Nouvelle requête : en mémoire (même hors filtre), puis ouverte."""
        self.app.requests.append(req)
        self.browser.add_leaf_node(req)
        self._open_request(req)

    def _open_env(self, env: EnvFile) -> None:
        self.app.push_screen(EnvScreen(env), self._env_closed)

    def _env_closed(self, env: EnvFile | None) -> None:
        self.browser.focus_leaf(env)
        self.browser.filter_input.focus()

    # --- évènements ------------------------------------------------------
    def on_tree_node_selected(self, event: Tree.NodeSelected) -> None:
        # un dossier se déplie tout seul ; requête / environnement : éditeur
        if isinstance(event.node.data, HttpRequest):
            self._open_request(event.node.data)
        elif isinstance(event.node.data, EnvFile):
            self._open_env(event.node.data)

    # --- actions ---------------------------------------------------------
    def action_open(self) -> None:
        self.browser.list_widget.action_select_cursor()

    def action_clear_filter(self) -> None:
        self.browser.clear_filter()

    def _valid_parts(self, raw: str) -> list[str] | None:
        """Segments de `a/b/c`, ou None (avec alerte) si un segment est invalide."""
        try:
            return split_request_path(raw)
        except ValueError as exc:
            self.notify(str(exc), severity="error")
            return None

    def _parse_request_path(self, raw: str) -> tuple[str, str] | None:
        """Valide `dossier/…/nom` (unique) et renvoie (dossier, nom), ou None."""
        # `dossier/` seul (champ pré-rempli validé tel quel) : sans ce test,
        # le dossier deviendrait le nom d'une requête créée à la racine
        if raw.strip().endswith("/"):
            self.notify("Nom de requête manquant après le dossier", severity="error")
            return None
        parts = self._valid_parts(raw)
        if parts is None:
            return None
        folder, name = "/".join(parts[:-1]), parts[-1]
        if any(r.folder == folder and r.name == name for r in self.app.requests):
            shown = f"{folder}/{name}" if folder else name
            self.notify(f"Une requête « {shown} » existe déjà", severity="error")
            return None
        return folder, name

    def _unique_name(self, raw: str, folder: str = "") -> str:
        """Rend un nom de fichier valide et unique dans `folder` (import curl surtout)."""
        # pas de `.` en tête : fichier caché, ou pris pour un environnement `.env.*`
        base = raw.strip().replace("/", "_").replace("\\", "_").lstrip(".") or "requête"
        name, n = base, 2
        existing = {r.name for r in self.app.requests if r.folder == folder}
        while name in existing:
            name = f"{base} ({n})"
            n += 1
        return name

    def action_new(self) -> None:
        def done(result: tuple[str, str] | None) -> None:
            if result is None:
                return
            button, raw = result
            # imports ouverts ici (et non depuis la fenêtre, déjà fermée, qui
            # emporterait le callback de résultat de la suivante avec elle)
            if button == "curl":
                self.action_import_curl(raw)
                return
            if button == "postman":
                # seul le dossier sert de cible (le nom vient de la collection)
                folder = raw.strip().rpartition("/")[0]
                self.action_import_postman(f"{folder}/" if folder else "")
                return
            folder, _, leaf = raw.strip().rpartition("/")
            if leaf.startswith(ENV_PREFIX):
                self._create_env(folder, leaf[len(ENV_PREFIX):])
                return
            parsed = self._parse_request_path(raw)
            if parsed is None:
                return
            folder, name = parsed
            self._add_and_open(HttpRequest(name=name, folder=folder))
            self.notify(f"Requête « {name} » créée — ctrl+s pour l'enregistrer")

        # pré-rempli avec le dossier sélectionné ; `/` crée des sous-dossiers
        self.app.push_screen(
            InputPrompt(
                "Nom de la nouvelle requête (dossier/nom) ou environnement (dossier/.env.nom)",
                placeholder="dossier/ma-requête", ok_label="Créer",
                value=self._folder_prefix(),
                extra_buttons=[("curl", "Import curl"), ("postman", "Import Postman")],
            ),
            done,
        )

    def action_import_curl(self, target: str | None = None) -> None:
        """Import d'une commande curl ; `target` pré-remplit le chemin d'enregistrement."""
        def done(result: tuple[str, str] | None) -> None:
            if not result:
                return
            command, target = result
            try:
                req, warnings = parse_curl(command)
            except ValueError as exc:
                self.notify(f"Commande curl illisible : {exc}", severity="error")
                return
            target = target.strip()
            if not target or target.endswith("/"):
                # dossier seul : nom déduit de l'URL, rendu unique
                parts = self._valid_parts(target) if target.strip("/") else []
                if parts is None:
                    return
                req.folder = "/".join(parts)
                req.name = self._unique_name(request_name(req), req.folder)
            else:
                parsed = self._parse_request_path(target)
                if parsed is None:
                    return
                req.folder, req.name = parsed
            try:
                path = save_request(self.app.requests_dir, req)
            except OSError as exc:
                self.notify(f"Enregistrement impossible : {exc}", severity="error")
                return
            self._add_and_open(req)
            self.notify(f"Requête importée dans {path}")
            for warning in warnings:
                self.notify(warning, severity="warning")

        self.app.push_screen(CurlPrompt(self._folder_prefix() if target is None else target), done)

    def _create_env(self, folder: str, name: str) -> None:
        """Crée le fichier `.env.<name>` (vide) dans `folder`, puis l'ouvre."""
        # dossier normalisé : `/etc` ou ` api ` ne doivent pas sortir du répertoire
        parts = self._valid_parts(folder) if folder.strip("/") else []
        if parts is None:
            return
        folder = "/".join(parts)
        if not valid_env_name(name):
            self.notify("Nom d'environnement invalide", severity="error")
            return
        env = EnvFile(name, folder)
        path = env_path(self.app.requests_dir, env)
        if path.exists():
            self.notify(f"« {_env_display(env)} » existe déjà", severity="error")
            return
        try:
            write_env_text(path, "")
        except OSError as exc:
            self.notify(f"Création impossible : {exc}", severity="error")
            return
        self.app.envs.append(env)
        self._show(env, self._expanded_folders())
        self._open_env(env)

    def _write_env(self, env: EnvFile, variables: dict[str, str]) -> bool:
        """Écrit un environnement importé ; un fichier existant n'est pas écrasé."""
        path = env_path(self.app.requests_dir, env)
        if path.exists():
            self.notify(f"« {_env_display(env)} » existe déjà : non écrasé", severity="warning")
            return False
        write_env_text(path, serialize_env(variables))
        self.app.envs.append(env)
        return True

    def action_import_postman(self, target: str | None = None) -> None:
        """Import d'une collection ou d'un environnement Postman exporté (JSON)."""
        def done(result: tuple[str, str] | None) -> None:
            if not result:
                return
            source, target = result
            parts = self._valid_parts(target) if target.strip().strip("/") else []
            if parts is None:
                return
            base = "/".join(parts)
            try:
                if not source.startswith(("{", "[")):
                    # pas du JSON : chemin de fichier, relatif à HTTP_ROOT (/work/http dans Docker)
                    path = self.app.root / Path(source).expanduser()
                    source = path.read_text(encoding="utf-8")
                imported = parse_postman(json.loads(source))
            except (OSError, ValueError, RecursionError) as exc:
                self.notify(f"Import Postman impossible : {exc}", severity="error")
                return
            try:
                self._save_postman(imported, base)
            except OSError as exc:
                self.notify(f"Enregistrement impossible : {exc}", severity="error")
                # import partiel : l'arbre montre ce qui a déjà été écrit
                self._show(None, self._expanded_folders())
            for warning in imported.warnings:
                self.notify(warning, severity="warning")

        self.app.push_screen(
            PostmanPrompt(self._folder_prefix() if target is None else target), done
        )

    def action_export_postman(self, everything: bool = False) -> None:
        """Exporte en collection v2.1 la requête ou le dossier (récursif) sous le
        curseur, ou toutes les requêtes si `everything`."""
        item = self._cursor_item()
        if everything:
            name, requests, folders, base = (
                self.app.requests_dir.resolve().name or "requêtes",
                self.app.requests, self.browser.folders, "",
            )
            item = ""
        elif isinstance(item, HttpRequest):
            name, requests, folders, base = item.name, [item], [], item.folder
        elif isinstance(item, str) and item:  # nœud de dossier
            name, requests, folders, base = (
                item.rpartition("/")[2], self.app.requests, self.browser.folders, item,
            )
        else:
            self.notify("Sélectionne une requête ou un dossier à exporter", severity="warning")
            return
        collection = to_postman(name, requests, folders, base)

        def write(path: Path) -> None:
            try:
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(
                    json.dumps(collection, indent=2, ensure_ascii=False) + "\n",
                    encoding="utf-8",
                )
            except OSError as exc:
                self.notify(f"Export impossible : {exc}", severity="error")
                return
            self._set_status(f"✓ Collection « {name} » exportée dans {path}")

        def chosen(result: tuple[str, str] | None) -> None:
            if not result:
                return
            path = self.app.root / Path(result[1].strip()).expanduser()
            if not path.exists():
                write(path)
                return
            self.app.push_screen(
                ConfirmPrompt(f"« {path} » existe déjà. L'écraser ?", "Écraser"),
                lambda ok: write(path) if ok else None,
            )

        if everything:
            what = "toutes les requêtes"
        elif isinstance(item, HttpRequest):
            what = f"la requête « {_leaf_path(item)} »"
        else:
            what = f"le dossier « {item} » (récursif)"
        self.app.push_screen(
            InputPrompt(
                f"Exporter {what} vers (fichier JSON, relatif à {self.app.root})",
                ok_label="Exporter",
                value=f"{name}.postman_collection.json",
            ),
            chosen,
        )

    def _save_postman(self, imported, base: str) -> None:
        """Écrit les requêtes / variables importées sous le dossier `base`."""
        if imported.is_environment:
            env = EnvFile(imported.name, base)
            if self._write_env(env, imported.variables):
                self._set_status(f"✓ Environnement importé : {_env_display(env)}")
            self._show(env, self._expanded_folders())
            return
        saved: list[HttpRequest] = []
        for req in imported.requests:
            req.folder = "/".join(p for p in (base, req.folder) if p)
            # jamais d'écrasement : nom rendu unique dans son dossier
            req.name = self._unique_name(req.name, req.folder)
            save_request(self.app.requests_dir, req)
            # ajoutée tout de suite : `_unique_name` doit la voir pour la suivante
            self.app.requests.append(req)
            saved.append(req)
        # variables de collection : un seul .env à la racine de l'import (hérité par les sous-dossiers)
        if imported.variables:
            self._write_env(EnvFile(imported.name, base), imported.variables)
        folders = {r.folder for r in saved}
        # dépliés : les dossiers importés et tous leurs parents
        expanded = {"/".join(f.split("/")[:i]) for f in folders for i in range(1, f.count("/") + 2)}
        self._show(saved[0] if saved else None, self._expanded_folders() | expanded)
        self._set_status(f"✓ {len(saved)} requête(s) importée(s) depuis « {imported.name} »")

    def action_delete(self) -> None:
        """Supprime (après confirmation) la requête, l'environnement ou le dossier
        sous le curseur."""
        browser = self.browser
        node = browser.list_widget.cursor_node
        item = node.data if node is not None else None
        if isinstance(item, str) and item:
            self._delete_folder(item)
            return
        if not _leaf_key(item):
            self.notify(
                "Sélectionne une requête, un environnement ou un dossier à supprimer",
                severity="warning",
            )
            return
        is_env = isinstance(item, EnvFile)
        noun = "l'environnement" if is_env else "la requête"

        def done(confirmed: bool | None) -> None:
            if not confirmed:
                return
            try:
                if is_env:
                    env_path(self.app.requests_dir, item).unlink(missing_ok=True)
                else:
                    delete_request(self.app.requests_dir, item)
            except OSError as exc:
                self.notify(f"Suppression impossible : {exc}", severity="error")
                return
            # curseur ensuite sur la feuille suivante affichée (sinon la précédente)
            shown = [n.data for n in browser.iter_nodes() if _leaf_key(n.data)]
            i = next(k for k, r in enumerate(shown) if r is item)
            if i + 1 < len(shown):
                neighbour = shown[i + 1]
            elif i > 0:
                neighbour = shown[i - 1]
            else:
                neighbour = None
            self.app.requests = [r for r in self.app.requests if r is not item]
            self.app.envs = [e for e in self.app.envs if e is not item]
            node.remove()
            browser.focus_leaf(neighbour)
            browser.update_count()
            done_msg = "Environnement « {} » supprimé" if is_env else "Requête « {} » supprimée"
            self.notify(done_msg.format(_leaf_path(item)))

        self.app.push_screen(
            ConfirmPrompt(f"Supprimer {noun} « {_leaf_path(item)} » ?", "Supprimer"),
            done,
        )

    def _delete_folder(self, folder: str) -> None:
        """Supprime (après confirmation) un dossier, ses sous-dossiers et tout
        leur contenu, y compris les requêtes pas encore enregistrées."""
        directory = self.app.requests_dir

        def inside(f: str) -> bool:
            return f == folder or f.startswith(f"{folder}/")

        requests = [r for r in self.app.requests if inside(r.folder)]
        envs = [e for e in self.app.envs if inside(e.folder)]
        try:
            files = folder_files(directory, folder)
        except (OSError, ValueError) as exc:
            self.notify(f"Suppression impossible : {exc}", severity="error")
            return
        # fichiers que l'arbre n'affiche pas (dossiers cachés, .http illisible…) :
        # annoncés pour ne pas supprimer à l'aveugle
        known = {request_path(directory, r.name, r.folder) for r in requests}
        known |= {env_path(directory, e) for e in envs}
        others = sum(f not in known for f in files)
        parts = [f"{len(requests)} requête(s)"]
        if envs:
            parts.append(f"{len(envs)} environnement(s)")
        if others:
            parts.append(f"{others} autre(s) fichier(s)")

        # curseur ensuite sur la 1re feuille affichée après le dossier (sinon avant)
        leaves = [n.data for n in self.browser.iter_nodes() if _leaf_key(n.data)]
        start = next((k for k, i in enumerate(leaves) if inside(i.folder)), len(leaves))
        following = [i for i in leaves[start:] if not inside(i.folder)]
        neighbour = following[0] if following else (leaves[start - 1] if start else None)

        def done(confirmed: bool | None) -> None:
            if not confirmed:
                return
            expanded = {f for f in self._expanded_folders() if not inside(f)}
            try:
                delete_request_folder(directory, folder)
            except (OSError, ValueError) as exc:
                # suppression partielle possible : l'arbre reflète le disque
                self.notify(f"Suppression impossible : {exc}", severity="error")
                self._load_requests(_leaf_key(neighbour), expanded)
                return
            self.app.requests = [r for r in self.app.requests if not inside(r.folder)]
            self.app.envs = [e for e in self.app.envs if not inside(e.folder)]
            self._show(neighbour, expanded)
            self.notify(f"Dossier « {folder} » supprimé ({', '.join(parts)})")

        self.app.push_screen(
            ConfirmPrompt(
                f"Supprimer le dossier « {folder} » et tout son contenu : "
                f"{', '.join(parts)} ?",
                "Supprimer",
            ),
            done,
        )

    def action_copy_path(self) -> None:
        """Copie le chemin de l'élément sous le curseur (racine si aucun)."""
        item = self._cursor_item()
        directory = self.app.requests_dir
        if isinstance(item, HttpRequest):
            path = request_path(directory, item.name, item.folder)
        elif isinstance(item, EnvFile):
            path = env_path(directory, item)
        else:
            # nœud dossier (data = chemin relatif) ou arbre vide
            path = directory / (item or "")
        copy_host_path(self.app, path)

    def action_reload(self) -> None:
        """Relit les `.http` (modifiés par un éditeur externe) sans perdre la vue."""
        self._load_requests(
            select=_leaf_key(self._cursor_item()), expanded=self._expanded_folders()
        )
        self._set_status(f"✓ {len(self.app.requests)} requête(s) relue(s) depuis le disque")


class RequestScreen(FilterKeys, FullscreenMixin, Screen[HttpRequest]):
    """Écran de travail sur une requête : arbre des requêtes à gauche (pour en
    ouvrir une autre), édition, envoi, fuzzing.

    Renvoie (dismiss) la dernière version de la requête affichée à l'écran de liste.
    Le filtre (FilterKeys) est celui des résultats de fuzzing ; l'arbre a le sien.
    """

    # terminal étroit : panneau latéral masqué (la barre d'actions ne tiendrait plus)
    HORIZONTAL_BREAKPOINTS = [(0, "-narrow"), (100, "-wide")]

    BINDINGS = [
        Binding("ctrl+r", "send", "Envoyer"),
        Binding("ctrl+g", "fuzz", "Fuzzer"),
        Binding("ctrl+s", "save", "Enregistrer"),
        FULLSCREEN_BINDING,
        Binding("escape", "back", "Retour"),
        *TAB_BINDINGS,
    ]

    def __init__(self, request: HttpRequest, expanded: set[str] = frozenset()):
        super().__init__()
        # version de référence (sur disque, ou créée) ; l'éditeur porte les modifications
        self._request = request
        # dossiers dépliés de l'arbre à l'ouverture (ceux de l'écran d'accueil)
        self._expanded = set(expanded)
        # un avertissement par geste : Échap (retour) / ouverture d'une autre requête
        self._discard = DiscardGuard(self)
        self._discard_switch = DiscardGuard(self)
        # résultats de fuzzing + état d'affichage (filtre / tri)
        self.fuzz_rows: list[FuzzRow] = []
        self._fuzz_filter = ""
        self._fuzz_sort = SortState()
        self._filter_timer: Timer | None = None
        # listes proposées par le sélecteur de balise (pour détecter un changement)
        self._fuzz_names = self.app.fuzzer.available()

    def compose(self) -> ComposeResult:
        with Vertical(classes="page"):
            yield from page_header(self._title())
            with Horizontal(id="workspace"):
                # arbre des requêtes : Entrée ou clic ouvre une requête dans l'éditeur
                yield RequestBrowser(open_on_click=True, id="sidebar", classes="chrome")
                with Vertical(id="editor"):
                    with Horizontal(id="request-line", classes="chrome"):
                        yield Select(
                            [(m, m) for m in METHODS], id="method",
                            value="GET", allow_blank=False,
                        )
                        yield Input(placeholder="https://… (supporte {{fuzz:liste}})", id="url")
                    with Horizontal(id="actions", classes="button-bar chrome"):
                        yield Button("Envoyer", variant="primary", action="screen.send")
                        yield Button("Fuzzer", variant="warning", action="screen.fuzz")
                        yield Button("Enregistrer", variant="success", action="screen.save")
                        # choisir une liste copie sa balise {{fuzz:…}}, à coller où l'on veut
                        yield Select(
                            [(n, n) for n in self._fuzz_names],
                            id="fuzzlist", prompt="Balise {{fuzz:…}}", allow_blank=True,
                        )
                    # onglets principaux ; « Requête » contient Headers / Body
                    with TabbedContent(id="main-tabs"):
                        with TabPane("Requête", id="tab-request"):
                            with TabbedContent(id="request-parts"):
                                with TabPane("Headers", id="tab-headers"):
                                    yield TextArea(id="headers", classes="editor-area framed")
                                with TabPane("Body", id="tab-body"):
                                    yield TextArea(
                                        id="body", language="json", classes="editor-area framed"
                                    )
                        with TabPane("Réponse", id="tab-response"):
                            yield TextViewer(id="response", classes="editor-area framed")
                        with TabPane("Fuzzing", id="tab-fuzz"):
                            yield FilterInput(
                                "filtrer par contenu de la réponse…", id="fuzz-search"
                            )
                            yield AutoWidthTable(
                                id="fuzz-results", cursor_type="row", classes="framed"
                            )
                            yield CountLabel(id="fuzz-count")
            yield StatusLine(hide_empty=True)
        yield Footer()

    def _title(self) -> str:
        return f"Requête — {_request_path(self._request)}"

    @property
    def browser(self) -> RequestBrowser:
        return self.query_one("#sidebar", RequestBrowser)

    @property
    def filter_input(self) -> FilterInput:
        return self.query_one("#fuzz-search", FilterInput)

    @property
    def list_widget(self) -> AutoWidthTable:
        return self.query_one("#fuzz-results", AutoWidthTable)

    def on_mount(self) -> None:
        self.browser.show(self._request, self._expanded)
        self._fill_editor()
        self._render_fuzz_table()
        self.query_one("#url", Input).focus()

    def _fill_editor(self) -> None:
        req = self._request
        self.query_one("#method", Select).value = req.method
        self.query_one("#url", Input).value = req.url
        self.query_one("#headers", TextArea).text = req.headers_text()
        self.query_one("#body", TextArea).text = req.body

    def _open(self, req: HttpRequest) -> None:
        """Affiche une autre requête dans l'éditeur.

        Comme un retour à la liste : envoi et fuzzing en cours annulés,
        réponse et résultats de fuzzing abandonnés.
        """
        self.workers.cancel_node(self)
        if self._filter_timer is not None:
            self._filter_timer.stop()
        self._request = req
        self._discard.reset()
        self._discard_switch.reset()
        self.query_one(".title", Label).update(Text(self._title()))
        self._fill_editor()
        self.query_one("#response", TextViewer).text = ""
        self.fuzz_rows = []
        self._fuzz_filter = ""
        self._fuzz_sort = SortState()
        self.filter_input.set_quietly("")
        self.query_one("#main-tabs", TabbedContent).get_tab("tab-fuzz").label = "Fuzzing"
        self._render_fuzz_table()
        self.query_one("#main-tabs", TabbedContent).active = "tab-request"
        self._set_status("")

    def _set_status(self, text: str) -> None:
        self.query_one(StatusLine).set_text(text)

    def _warn_headers(self) -> None:
        """Signale les lignes d'en-tête ignorées (sans `:`) ou en double."""
        lines = self.query_one("#headers", TextArea).text.splitlines()
        invalid = invalid_header_lines(lines)
        if invalid:
            self.notify(
                f"En-tête(s) sans « : » ignoré(s) : {', '.join(invalid)}", severity="warning"
            )
        names = [line.partition(":")[0].strip().lower() for line in lines if ":" in line]
        duplicates = sorted({n for n in names if names.count(n) > 1})
        if duplicates:
            self.notify(
                f"En-tête(s) en double, seule la dernière valeur est gardée : {', '.join(duplicates)}",
                severity="warning",
            )

    def _current_request(self) -> HttpRequest:
        """Requête ouverte (nom, dossier) avec les champs de l'éditeur."""
        return replace(
            self._request,
            method=str(self.query_one("#method", Select).value or "GET"),
            url=self.query_one("#url", Input).value,
            headers=parse_headers(self.query_one("#headers", TextArea).text.splitlines()),
            body=self.query_one("#body", TextArea).text,
        )

    # --- évènements ------------------------------------------------------
    def _edited(self) -> None:
        """Nouvelle modification : les prochains abandons avertiront de nouveau."""
        self._discard.reset()
        self._discard_switch.reset()

    def on_input_changed(self, event: Input.Changed) -> None:
        if event.input.id == "url":
            self._edited()

    def filter_changed(self) -> None:
        # filtre sur le contenu de la réponse, avec debounce : le rendu en attente
        # est annulé et replanifié à chaque frappe, pour ne re-rendre qu'une fois
        # la saisie stabilisée
        self._fuzz_filter = self.filter_input.value
        if self._filter_timer is not None:
            self._filter_timer.stop()
        self._filter_timer = self.set_timer(_FILTER_DEBOUNCE, self._render_fuzz_table)

    def on_text_area_changed(self, event: TextArea.Changed) -> None:
        if event.text_area.id in ("headers", "body"):
            self._edited()

    def on_select_changed(self, event: Select.Changed) -> None:
        if event.select.id == "method":
            self._edited()
        elif event.select.id == "fuzzlist" and not event.select.is_blank():
            tag = f"{{{{fuzz:{event.value}}}}}"
            to_clipboard(self.app, tag)
            self.notify(f"{tag} copié dans le presse-papier", timeout=2)
            # retour au libellé : la même liste peut être recopiée
            event.select.clear()

    def on_tree_node_selected(self, event: Tree.NodeSelected) -> None:
        # panneau latéral : un dossier se déplie tout seul
        item = event.node.data
        if isinstance(item, EnvFile):
            self.app.push_screen(EnvScreen(item))
        elif isinstance(item, HttpRequest) and item is not self._request:
            dirty = self._current_request() != self._request
            if self._discard_switch.allow(dirty, _UNSAVED_SWITCH):
                self._open(item)

    def on_data_table_row_selected(self, event: DataTable.RowSelected) -> None:
        # clic sur une ligne -> détail de la réponse dans l'onglet Réponse
        if event.data_table.id != "fuzz-results":
            return
        # clé de ligne = str(idx), posée par `_render_fuzz_table` / `_append_fuzz_row`
        idx = int(event.row_key.value)
        row = next((r for r in self.fuzz_rows if r.idx == idx), None)
        if row is None:
            return
        response = self.query_one("#response", TextViewer)
        response.text = self._format_fuzz_detail(row)
        self.query_one("#main-tabs", TabbedContent).active = "tab-response"
        # le focus doit quitter le tableau : resté dans l'onglet Fuzzing (Entrée),
        # il y fait revenir TabbedContent (TabPane.Focused)
        response.focus()

    def on_data_table_header_selected(self, event: DataTable.HeaderSelected) -> None:
        # clic sur un en-tête -> tri croissant, décroissant, puis ordre d'envoi
        if event.data_table.id != "fuzz-results":
            return
        self._fuzz_sort.toggle(str(event.column_key.value))
        self._render_fuzz_table()

    # --- actions ---------------------------------------------------------
    def fullscreen_target(self) -> Widget | None:
        """Zone principale de l'onglet affiché."""
        tab = self.query_one("#main-tabs", TabbedContent).active
        if tab == "tab-response":
            return self.query_one("#response")
        if tab == "tab-fuzz":
            return self.list_widget
        part = self.query_one("#request-parts", TabbedContent).active
        return self.query_one("#body" if part == "tab-body" else "#headers")

    def action_next_tab(self, step: int) -> None:
        switch_tab(self.query_one("#main-tabs", TabbedContent), step)

    def action_back(self) -> None:
        if self.leave_fullscreen() or self.browser.clear_filter():
            return
        # modifications non sauvées : on avertit une fois, Échap à nouveau confirme
        if self._discard.allow(self._current_request() != self._request, _UNSAVED):
            self.dismiss(self._request)

    def action_copy_path(self) -> None:
        req = self._request
        path = request_path(self.app.requests_dir, req.name, req.folder)
        if not path.exists():
            self.notify("Requête pas encore enregistrée (ctrl+s)", severity="warning")
        copy_host_path(self.app, path)

    def action_save(self) -> None:
        # le nom et le dossier (= chemin du fichier) restent ceux de la requête ouverte
        old = self._request
        edited = self._current_request()
        self._warn_headers()
        try:
            path = save_request(self.app.requests_dir, edited)
        except OSError as exc:
            self._set_status(f"✗ Enregistrement impossible : {exc}")
            return
        # recherche par identité : deux requêtes peuvent être égales champ à champ
        requests = self.app.requests
        index = next((i for i, r in enumerate(requests) if r is old), None)
        if index is None:
            requests.append(edited)
        else:
            requests[index] = edited
        self._request = edited
        # libellé (méthode) de l'arbre, nouvelle instance de la requête
        self.browser.rebuild(edited)
        self._set_status(f"✓ Enregistrée dans {path}")

    def _reload_fuzz_lists(self) -> None:
        """Met à jour le choix de balise (fichiers de listes ajoutés/retirés à chaud)."""
        names = self.app.fuzzer.available()
        # set_options réinitialise la sélection : seulement si les listes changent
        if names != self._fuzz_names:
            self._fuzz_names = names
            self.query_one("#fuzzlist", Select).set_options([(n, n) for n in names])

    def _check_fuzz_lists(self, request: HttpRequest) -> bool:
        """Faux (avec alerte) si une balise vise une liste absente ou vide."""
        missing = self.app.fuzzer.missing_lists(request)
        if missing:
            self.notify(
                f"Liste(s) introuvable(s) ou vide(s) dans {self.app.fuzz_dir} : {', '.join(missing)}",
                severity="error",
            )
        return not missing

    def _with_env(self, then: Callable[[HttpRequest], None]) -> None:
        """Demande l'environnement (si le dossier ou un ancêtre en a) puis appelle `then`
        avec la requête de l'éditeur, variables `{{NOM}}` substituées."""
        request = self._current_request()
        self._warn_headers()
        folder = request.folder
        envs = list_folder_envs(self.app.requests_dir, folder)

        def chosen(name: str | None) -> None:
            if name is None:
                return  # annulé
            self.app.last_env[folder] = name
            variables: dict[str, str] = {}
            if name != _NO_ENV:
                try:
                    variables = read_merged_env(self.app.requests_dir, name, folder)
                except OSError as exc:
                    self.notify(f"Environnement illisible : {exc}", severity="error")
                    return
            concrete = substitute(request, variables)
            missing = used_variables(concrete)
            if missing:
                self.notify(
                    f"Variable(s) non définie(s), envoyées telles quelles : {', '.join(missing)}",
                    severity="warning",
                )
            then(concrete)

        if not envs:
            chosen(_NO_ENV)
            return
        self.app.push_screen(_env_prompt(folder, envs, self.app.last_env.get(folder)), chosen)

    def _prepare_combos(
        self, request: HttpRequest
    ) -> list[tuple[dict[str, str], HttpRequest]] | None:
        """Requête développée en combinaisons de fuzzing (None si liste absente)."""
        self._reload_fuzz_lists()
        if not self._check_fuzz_lists(request):
            return None
        return self.app.fuzzer.expand(request)

    def action_send(self) -> None:
        self._with_env(self._send)

    def _send(self, request: HttpRequest) -> None:
        combos = self._prepare_combos(request)
        if combos is None:
            return
        if len(combos) > 1:
            self.notify(f"{len(combos)} combinaisons détectées — envoi de la 1re (ctrl+g pour tout fuzzer)")
        _, concrete = combos[0]
        self.query_one("#main-tabs", TabbedContent).active = "tab-response"
        self._do_send(concrete)

    # groupes distincts : un envoi simple n'annule pas un fuzzing en cours (et inversement)
    @work(exclusive=True, group="send")
    async def _do_send(self, request: HttpRequest) -> None:
        response = self.query_one("#response", TextViewer)
        response.text = ""
        self._set_status(f"⏳ {request.method} {request.url}…")
        result = await self.app.send(request)
        response.text = self._format_result(result)
        if result.error:
            self._set_status(f"✗ {result.error}")
        else:
            self._set_status(
                f"✓ {result.status} {result.reason} — {result.elapsed_ms:.0f} ms — {result.size} octets"
            )

    def action_fuzz(self) -> None:
        self._with_env(self._fuzz)

    def _fuzz(self, request: HttpRequest) -> None:
        combos = self._prepare_combos(request)
        if combos is None:
            return
        if len(combos) <= 1:
            self.notify("Aucune balise {{fuzz:…}} dans la requête", severity="warning")
            return
        total = self.app.fuzzer.count(request)
        if total > len(combos):
            self.notify(
                f"{total} combinaisons : seules les {len(combos)} premières sont envoyées",
                severity="warning",
            )
        self.query_one("#main-tabs", TabbedContent).active = "tab-fuzz"
        self.fuzz_rows = []
        self._render_fuzz_table()
        self._run_fuzz(combos)

    def _fuzz_progress(self, text: str) -> None:
        """Avancement affiché dans le titre de l'onglet Fuzzing et la ligne d'état."""
        self.query_one("#main-tabs", TabbedContent).get_tab("tab-fuzz").label = text
        self._set_status(text)

    @work(exclusive=True, group="fuzz")
    async def _run_fuzz(self, combos) -> None:
        total = len(combos)
        self._fuzz_progress(f"Fuzzing ⏳ 0/{total}")
        # envoi concurrent borné, sur le client partagé (keep-alive)
        sem = asyncio.Semaphore(_FUZZ_CONCURRENCY)

        async def run_one(idx, labels, request):
            async with sem:
                result = await self.app.send(request)
            result.body = result.body[:_MAX_BODY_KEEP]
            label = ", ".join(f"{k}={v!r}" for k, v in labels.items())
            return FuzzRow(idx=idx, label=label, url=request.url, result=result)

        tasks = [
            asyncio.create_task(run_one(i, labels, request))
            for i, (labels, request) in enumerate(combos, start=1)
        ]
        try:
            # affichage live : chaque requête alimente le tableau dès qu'elle finit
            for task in asyncio.as_completed(tasks):
                row = await task
                self.fuzz_rows.append(row)
                self._append_fuzz_row(row)  # respecte le filtre, ignore le tri
                self._fuzz_progress(f"Fuzzing ⏳ {len(self.fuzz_rows)}/{total}")
        finally:
            # worker annulé (retour à la liste, nouveau fuzz) : on stoppe les envois restants
            for task in tasks:
                task.cancel()
        self._fuzz_progress(f"Fuzzing ✓ {total}")

        # les réponses arrivent dans le désordre : on remet l'ordre des requêtes
        # avant le rendu final (le tri explicite éventuel reste prioritaire)
        self.fuzz_rows.sort(key=lambda r: r.idx)
        self._render_fuzz_table()  # vue finale propre (tri éventuel réappliqué)

    # --- tableau de fuzzing : colonnes / filtre / tri -------------------
    def _row_visible(self, row: FuzzRow) -> bool:
        return self._fuzz_filter.lower() in row.body_lower

    def _filtered_sorted_rows(self) -> list[FuzzRow]:
        rows = [r for r in self.fuzz_rows if self._row_visible(r)]
        sort = self._fuzz_sort
        if sort.active:
            return sort.sort(rows, key=_FUZZ_SORT_KEYS[sort.column])
        # sans tri : ordre d'envoi (les réponses arrivent dans le désordre)
        return sorted(rows, key=lambda r: r.idx)

    def _show_fuzz_count(self, shown: int) -> None:
        self.query_one("#fuzz-count", CountLabel).show_count(
            shown, len(self.fuzz_rows), "réponse(s)"
        )

    def _render_fuzz_table(self) -> None:
        table = self.list_widget
        table.clear(columns=True)
        for key, label in FUZZ_COLUMNS:
            table.add_column(self._fuzz_sort.label(label, key), key=key)
        rows = self._filtered_sorted_rows()
        for r in rows:
            table.add_row(*r.cells(), key=str(r.idx))
        self._show_fuzz_count(len(rows))

    def _append_fuzz_row(self, row: FuzzRow) -> None:
        # ajout immédiat d'une ligne (respecte le filtre, ignore le tri)
        table = self.list_widget
        if self._row_visible(row):
            table.add_row(*row.cells(), key=str(row.idx))
        self._show_fuzz_count(table.row_count)

    def _format_fuzz_detail(self, row: FuzzRow) -> str:
        meta = f"Requête #{row.idx}  —  {row.label}\n{row.url}"
        return f"{meta}\n{self._format_result(row.result)}"

    # --- rendu -----------------------------------------------------------
    def _format_result(self, result: HttpResult) -> str:
        warning = ""
        if result.tls_unverified:
            warning = "⚠ Certificat TLS non vérifié (palette ctrl+p pour réactiver)\n"
        if result.error:
            hint = ""
            if "CERTIFICATE_VERIFY_FAILED" in result.error:
                hint = "\n\nCertificat refusé : palette ctrl+p « Désactiver la vérification TLS »"
            return f"{warning}✗ Erreur : {result.error}{hint}"
        head = f"{result.status} {result.reason}   {result.elapsed_ms:.0f} ms   {result.size} octets"
        # redirections suivies : le statut affiché est celui de la dernière réponse
        redirects = "".join(f"↪ {r}\n" for r in result.redirects)
        body = result.body
        if len(body) > _MAX_BODY_SHOW:
            body = f"{body[:_MAX_BODY_SHOW]}\n\n… corps tronqué à l'affichage ({len(result.body)} caractères)"
        return f"{warning}{redirects}{head}\n{'─' * len(head)}\n{format_headers(result.headers)}\n\n{body}"


class HttpTui(BaseApp):
    CSS_PATH = [COMMON_CSS, "app.tcss"]
    TITLE = "HTTP TUI"

    def __init__(
        self,
        requests_dir: str = "requests",
        root: str = ".",
        fuzz_dir: str | None = None,
    ):
        super().__init__()
        # un fichier .http par requête, dans ce répertoire
        self.root = Path(root)
        self.requests_dir = Path(requests_dir)
        self.requests: list[HttpRequest] = []
        # fichiers .env.* (environnements) du répertoire des requêtes
        self.envs: list[EnvFile] = []
        # dernier environnement choisi à l'envoi, par dossier (pré-sélectionné)
        self.last_env: dict[str, str] = {}
        # listes de fuzzing : un fichier .txt par liste
        self.fuzz_dir = Path(fuzz_dir) if fuzz_dir else Path(root) / "fuzz"
        self.fuzzer = Fuzzer.from_directory(self.fuzz_dir)
        # bascule de la palette, pour la session : certificats auto-signés…
        self.tls_verify = True
        self._insecure_client: httpx.AsyncClient | None = None

    def on_mount(self) -> None:
        # client partagé par tous les envois (keep-alive entre deux ctrl+r)
        self.client = make_client()
        self.push_screen(RequestListScreen())

    async def on_unmount(self) -> None:
        await self.client.aclose()
        if self._insecure_client is not None:
            await self._insecure_client.aclose()

    async def send(self, request: HttpRequest) -> HttpResult:
        """Envoie sur le client partagé, ou sur celui sans vérification TLS si
        la palette l'a désactivée (état lu à chaque envoi)."""
        if self.tls_verify:
            return await send_request(request, client=self.client)
        if self._insecure_client is None:
            self._insecure_client = make_client(verify=False)
        result = await send_request(request, client=self._insecure_client)
        result.tls_unverified = True
        return result

    def toggle_tls_verify(self) -> None:
        self.tls_verify = not self.tls_verify
        if self.tls_verify:
            self.notify("Vérification des certificats TLS réactivée", timeout=3)
        else:
            self.notify(
                "Vérification des certificats TLS désactivée pour la session : "
                "toute requête (et le fuzzing) accepte n'importe quel certificat",
                severity="warning",
            )

    def get_system_commands(self, screen):
        yield from super().get_system_commands(screen)
        if self.tls_verify:
            yield SystemCommand(
                "Désactiver la vérification TLS",
                "Accepter les certificats auto-signés / invalides (session, toutes les requêtes)",
                self.toggle_tls_verify,
            )
        else:
            yield SystemCommand(
                "Réactiver la vérification TLS",
                "Vérifier de nouveau les certificats des serveurs",
                self.toggle_tls_verify,
            )
        yield SystemCommand(
            "Copier le chemin des requêtes",
            "Chemin (sur l'hôte) du répertoire des requêtes",
            lambda: copy_host_path(self, self.requests_dir),
        )
        if isinstance(screen, RequestListScreen):
            yield SystemCommand(
                "Copier le chemin",
                "Chemin (sur l'hôte) du dossier, de la requête ou de l'environnement sous le curseur",
                screen.action_copy_path,
            )
            yield SystemCommand(
                "Import curl", "Créer une requête depuis une commande curl (ctrl+o)",
                screen.action_import_curl,
            )
            yield SystemCommand(
                "Import Postman", "Importer une collection ou un environnement Postman",
                screen.action_import_postman,
            )
            yield SystemCommand(
                "Export Postman (tout)",
                "Exporter toutes les requêtes en une collection Postman",
                lambda: screen.action_export_postman(everything=True),
            )
        if isinstance(screen, RequestScreen):
            yield SystemCommand(
                "Requêtes", "Revenir à la liste des requêtes", screen.action_back
            )
            yield SystemCommand(
                "Copier le chemin de la requête",
                "Chemin (sur l'hôte) du fichier .http de cette requête",
                screen.action_copy_path,
            )


def main() -> None:
    root = os.environ.get("HTTP_ROOT", ".")
    requests_dir = os.environ.get("HTTP_REQUESTS_DIR") or str(Path(root) / "requests")
    fuzz_dir = os.environ.get("FUZZ_DIR")
    HttpTui(requests_dir=requests_dir, root=root, fuzz_dir=fuzz_dir).run()


if __name__ == "__main__":
    main()
