"""TUI client SQL : écran de connexion au lancement, puis écran de requêtes."""

from __future__ import annotations

import json
import os
import threading
from dataclasses import dataclass, replace
from datetime import timedelta
from decimal import Decimal

from rich.text import Text
from textual import work
from textual.app import ComposeResult, SystemCommand
from textual.binding import Binding
from textual.containers import Horizontal, Vertical
from textual.coordinate import Coordinate
from textual.message import Message
from textual.screen import Screen
from textual.widgets import (
    Button,
    Checkbox,
    DataTable,
    Footer,
    Input,
    Label,
    OptionList,
    Select,
)
from textual.worker import get_current_worker

from tui_common import (
    COMMON_CSS,
    FULLSCREEN_BINDING,
    BaseApp,
    ConfirmPrompt,
    CopyTable,
    CountLabel,
    Dialog,
    DiscardGuard,
    FilterInput,
    FilterKeys,
    FullscreenMixin,
    HomeScreen,
    PickList,
    SortState,
    StatusLine,
    SubmitTextArea,
    call_ui,
    cancel_button,
    copy_host_path,
    matches,
    page_header,
    to_clipboard,
)

from . import dbeaver
from .connections import (
    DEFAULT_PORTS,
    Connection,
    ConnectionStore,
)
from .drivers import ColumnSource, Database, QueryResult, RowInsert, RowUpdate, TableRef
from .dumpcmd import dump_command, restore_command
from .history import HistoryEntry, QueryHistory, delete_history, rename_history

DRIVERS = list(DEFAULT_PORTS)
# champs du tunnel SSH, actifs seulement si la case « Tunnel SSH » est cochée
SSH_FIELDS = ("#f-ssh-host", "#f-ssh-port", "#f-ssh-user", "#f-ssh-password", "#f-ssh-key")
# cellule modifiée mais pas encore enregistrée (ctrl+s)
EDITED_STYLE = "bold black on yellow"
NULL_STYLE = "dim italic"
# lignes conservées et affichées au plus par résultat : au-delà, le tableau fige
# l'interface (le pilote, lui, reçoit tout le résultat en mémoire)
MAX_ROWS = 10_000
# opération en cours (enregistrement, suppression, changement de base)
BUSY = "Opération en cours, réessaie dans un instant"


def _to_text(value) -> str:
    """Valeur SQL -> texte affiché et éditable (JSON réel plutôt que repr Python)."""
    # listes : seulement json/jsonb, les tableaux Postgres arrivent déjà en littéral `{…}`
    if isinstance(value, (dict, list)):
        return json.dumps(value, ensure_ascii=False)
    if isinstance(value, timedelta):
        return _duration_text(value)
    return str(value)


def _duration_text(value: timedelta) -> str:
    """TIME MySQL / interval Postgres -> `[-]HH:MM:SS[.ffffff]`, relu tel quel par les deux.

    (str(timedelta) donnerait `-1 day, 23:00:00` pour -01:00:00.)
    """
    sign = "-" if value < timedelta(0) else ""
    micros = abs(value) // timedelta(microseconds=1)
    seconds, micros = divmod(micros, 1_000_000)
    hours, seconds = divmod(seconds, 3600)
    minutes, seconds = divmod(seconds, 60)
    text = f"{sign}{hours:02}:{minutes:02}:{seconds:02}"
    return f"{text}.{micros:06}" if micros else text


def _default_cell() -> Text:
    """Cellule d'une ligne ajoutée, pas encore saisie : valeur par défaut de la colonne."""
    return Text("DEFAULT", style=NULL_STYLE)


def _sort_key(value) -> tuple:
    """Clé de tri d'une valeur non NULL : nombres (saisis compris) avant le texte."""
    number = None
    if isinstance(value, (int, float, Decimal)):
        number = value
    elif isinstance(value, str):
        try:
            number = Decimal(value.strip())
        except ArithmeticError:  # InvalidOperation : pas un nombre
            pass
    # NaN : `<` lève une exception sur Decimal, trié comme du texte
    if number is not None and not (isinstance(number, Decimal) and number.is_nan()):
        return (0, number, "")
    return (1, 0, _to_text(value).casefold())


def _cell(value, edited: bool = False) -> Text:
    """Cellule du tableau ; Text évite que DataTable interprète le contenu comme du markup."""
    if value is None:
        return Text("NULL", style=EDITED_STYLE if edited else NULL_STYLE)
    return Text(_to_text(value), style=EDITED_STYLE if edited else "")


class ConnectionForm(Dialog[Connection]):
    """Formulaire de création ou de modification d'une connexion."""

    def __init__(self, existing: Connection | None = None, duplicate: bool = False):
        super().__init__()
        # valeurs initiales du formulaire (None = formulaire vide)
        self._existing = existing
        # création (nouvelle ou copie de `existing`) plutôt que modification
        self._creating = existing is None or duplicate

    def compose(self) -> ComposeResult:
        conn = self._existing
        with Vertical(id="dialog"):
            if not conn:
                title = "Nouvelle connexion"
            elif self._creating:
                title = "Dupliquer la connexion"
            else:
                title = "Modifier la connexion"
            yield Label(title, classes="section")
            with Horizontal(id="form-columns"):
                with Vertical(classes="form-column"):
                    yield Input(value=conn.name if conn else "", placeholder="nom", id="f-name")
                    yield Select(
                        [(d, d) for d in DRIVERS],
                        value=conn.driver if conn and conn.driver in DRIVERS else "postgres",
                        allow_blank=False, id="f-driver",
                    )
                    yield Input(
                        value=conn.host if conn else "localhost", placeholder="hôte", id="f-host"
                    )
                    yield Input(
                        value=str(conn.port) if conn else "",
                        placeholder="port (défaut selon le driver)", id="f-port",
                    )
                    yield Input(
                        value=conn.database if conn else "",
                        placeholder="base de données", id="f-database",
                    )
                    yield Input(value=conn.user if conn else "", placeholder="utilisateur", id="f-user")
                    yield Input(
                        value=conn.password if conn else "",
                        placeholder="mot de passe", password=True, id="f-password",
                    )
                with Vertical(classes="form-column"):
                    yield Checkbox("Tunnel SSH", value=conn.ssh_enabled if conn else False, id="f-ssh")
                    yield Input(
                        value=conn.ssh_host if conn else "",
                        placeholder="serveur SSH (bastion)", id="f-ssh-host",
                    )
                    yield Input(
                        value=str(conn.ssh_port) if conn and conn.ssh_port != 22 else "",
                        placeholder="port SSH (22)", id="f-ssh-port",
                    )
                    yield Input(
                        value=conn.ssh_user if conn else "",
                        placeholder="utilisateur SSH", id="f-ssh-user",
                    )
                    yield Input(
                        value=conn.ssh_password if conn else "", password=True,
                        placeholder="mot de passe SSH / passphrase de la clé",
                        id="f-ssh-password",
                    )
                    yield Input(
                        value=conn.ssh_key if conn else "",
                        placeholder="clé privée (~/.ssh/…) — vide = agent", id="f-ssh-key",
                    )
                    yield Label(
                        "Hôte/port de la base : vus depuis le bastion",
                        classes="hint",
                    )
            with Horizontal(id="dialog-buttons"):
                yield Button("Enregistrer", variant="primary", id="ok", action="screen.submit")
                yield Button("Tester", id="test", action="screen.test")
                yield cancel_button()
            yield StatusLine(id="form-status")

    def on_mount(self) -> None:
        self._toggle_ssh_fields()
        self.query_one("#f-name", Input).focus()

    def on_checkbox_changed(self, event: Checkbox.Changed) -> None:
        self._toggle_ssh_fields()

    def _toggle_ssh_fields(self) -> None:
        # désactivés mais conservés : décocher ne perd pas la configuration du tunnel
        enabled = self.query_one("#f-ssh", Checkbox).value
        for selector in SSH_FIELDS:
            self.query_one(selector, Input).disabled = not enabled

    def on_input_submitted(self, event: Input.Submitted) -> None:
        # Entrée dans n'importe quel champ = Enregistrer
        self.action_submit()

    def _read_form(self, require_name: bool = True) -> Connection | None:
        """Construit une Connection depuis les champs, None si saisie invalide."""
        name = self.query_one("#f-name", Input).value.strip()
        if require_name and not name:
            self.app.notify("Le nom est obligatoire", severity="error")
            return None
        driver = str(self.query_one("#f-driver", Select).value)
        port = self._read_port("#f-port", DEFAULT_PORTS[driver], "Port invalide")
        if port is None:
            return None
        ssh_enabled = self.query_one("#f-ssh", Checkbox).value
        # tunnel décoché : champ grisé, une valeur invalide ne doit pas bloquer
        if ssh_enabled:
            ssh_port = self._read_port("#f-ssh-port", 22, "Port SSH invalide")
            if ssh_port is None:
                return None
        else:
            ssh_port = self._existing.ssh_port if self._existing else 22
        ssh_host = self.query_one("#f-ssh-host", Input).value.strip()
        if ssh_enabled and not ssh_host:
            self.app.notify("Le serveur SSH est obligatoire avec un tunnel", severity="error")
            return None
        return Connection(
            name=name,
            driver=driver,
            host=self.query_one("#f-host", Input).value.strip() or "localhost",
            port=port,
            database=self.query_one("#f-database", Input).value.strip(),
            user=self.query_one("#f-user", Input).value.strip(),
            password=self.query_one("#f-password", Input).value,
            ssh_enabled=ssh_enabled,
            ssh_host=ssh_host,
            ssh_port=ssh_port,
            ssh_user=self.query_one("#f-ssh-user", Input).value.strip(),
            ssh_password=self.query_one("#f-ssh-password", Input).value,
            ssh_key=self.query_one("#f-ssh-key", Input).value.strip(),
        )

    def _read_port(self, selector: str, default: int, error: str) -> int | None:
        """Port saisi dans `selector` (vide = `default`), None si invalide."""
        raw = self.query_one(selector, Input).value.strip()
        if not raw:
            return default
        try:
            port = int(raw)
        except ValueError:
            port = 0
        if not 1 <= port <= 65535:
            self.app.notify(error, severity="error")
            return None
        return port

    def action_submit(self) -> None:
        conn = self._read_form()
        if conn is None:
            return
        # création ou renommage : ne pas écraser une autre connexion du même nom
        original = None if self._creating else self._existing.name
        if conn.name != original and any(
            c.name == conn.name for c in self.app.store.connections
        ):
            self.app.notify(f"Une connexion « {conn.name} » existe déjà", severity="error")
            return
        self.dismiss(conn)

    def _set_status(self, text: str) -> None:
        self.query_one("#form-status", StatusLine).set_text(text)

    def action_test(self) -> None:
        conn = self._read_form(require_name=False)
        if conn is None:
            return
        self._set_status("⏳ Test en cours…")
        self._test(conn)

    @work(thread=True, exclusive=True)
    def _test(self, conn: Connection) -> None:
        db = Database(conn)
        try:
            db.connect()
        except Exception as exc:
            # formulaire peut-être fermé avant la fin du test : call_ui
            call_ui(self, self._set_status, f"✗ {exc}")
            return
        finally:
            db.close()
        call_ui(self, self._set_status, "✓ Connexion réussie")


class ConnectionScreen(FilterKeys, HomeScreen):
    """Écran d'accueil : gestion et choix de la connexion."""

    BINDINGS = [
        Binding("ctrl+n", "new", "Nouvelle"),
        Binding("f2", "edit", "Modifier"),
        Binding("f5", "reload", "Actualiser"),
        Binding("delete", "delete", "Supprimer"),
        Binding("escape", "clear_filter", "Effacer filtre"),
    ]

    def __init__(self) -> None:
        super().__init__()
        # connexions affichées (après filtre), dans l'ordre de la liste
        self._visible: list[Connection] = []

    def compose(self) -> ComposeResult:
        with Vertical(classes="home"):
            yield from page_header(
                "SQL TUI — Connexions",
                "Tape pour filtrer · ↑↓ pour choisir · Entrée pour se connecter · Suppr pour supprimer",
            )
            yield FilterInput("filtrer les connexions…", id="filter")
            yield PickList(id="connections", classes="framed list")
            yield CountLabel()
            with Horizontal(classes="button-row"):
                yield Button("Nouvelle", variant="success", action="screen.new")
                yield Button("Connecter", variant="primary", action="screen.connect")
                yield Button("Modifier", action="screen.edit")
                yield Button("Actualiser", action="screen.reload")
                yield Button("Supprimer", variant="error", action="screen.delete")
            with Horizontal(classes="button-row"):
                yield Button("Import DBeaver", action="screen.import_dbeaver")
            yield StatusLine()
        yield Footer()

    @property
    def filter_input(self) -> FilterInput:
        return self.query_one("#filter", FilterInput)

    @property
    def list_widget(self) -> PickList:
        return self.query_one("#connections", PickList)

    def on_mount(self) -> None:
        self._refresh_connections()
        self.filter_input.focus()

    # --- liste -------------------------------------------------------------
    def _refresh_connections(self, keep: str | None = None, index: int = 0) -> None:
        """Reconstruit la liste filtrée ; curseur sur la connexion `keep` si elle est
        affichée, sinon sur la ligne `index`."""
        terms = self.filter_input.terms
        connections = self.app.store.connections
        self._visible = [c for c in connections if matches(c.label(), terms)]
        names = [c.name for c in self._visible]
        if keep in names:
            index = names.index(keep)
        self.list_widget.set_labels((c.label() for c in self._visible), highlight=index)
        self.query_one(CountLabel).show_count(len(self._visible), len(connections), "connexion(s)")

    def filter_changed(self) -> None:
        self._refresh_connections()

    def filter_delete(self) -> bool:
        self.action_delete()
        return True

    def _selected_connection(self) -> Connection | None:
        index = self.list_widget.highlighted
        if index is not None and 0 <= index < len(self._visible):
            return self._visible[index]
        return None

    def _set_status(self, text: str) -> None:
        self.query_one(StatusLine).set_text(text)

    def dump_target(self) -> tuple[Connection, str] | None:
        """Connexion et base visées par les commandes dump/restauration de la palette."""
        conn = self._selected_connection()
        return (conn, conn.database) if conn else None

    def _select_by_name(self, name: str) -> None:
        """Rafraîchit la liste puis y sélectionne `name` (vide le filtre s'il la masque)."""
        self._refresh_connections(keep=name)
        if all(c.name != name for c in self._visible):
            # connexion masquée par le filtre : on le vide sans relancer Changed
            self.filter_input.set_quietly("")
            self._refresh_connections(keep=name)

    def _save_store(self, change, *args) -> bool:
        """Applique `change(*args)` au fichier de connexions ; False (avec alerte) si échec."""
        try:
            change(*args)
        except OSError as exc:
            self.app.notify(f"Enregistrement des connexions impossible : {exc}", severity="error")
            return False
        return True

    # --- évènements ------------------------------------------------------
    def on_option_list_option_selected(self, event: OptionList.OptionSelected) -> None:
        # Entrée / clic sur une connexion = se connecter
        self.action_connect()

    # --- actions ---------------------------------------------------------
    def action_clear_filter(self) -> None:
        self.clear_filter()

    def action_reload(self) -> None:
        """Relit connections.json (modifié à la main ou par une autre instance)."""
        current = self._selected_connection()
        if self.app.load_store():
            self._refresh_connections(keep=current.name if current else None)
            self._set_status(f"✓ {len(self.app.store.connections)} connexion(s) relue(s)")

    def action_new(self) -> None:
        def done(conn: Connection | None) -> None:
            # nom unique : vérifié par le formulaire
            if conn is None or not self._save_store(self.app.store.add, conn):
                return
            self._select_by_name(conn.name)
            self.app.notify(f"Connexion « {conn.name} » enregistrée")

        self.app.push_screen(ConnectionForm(), done)

    def action_edit(self) -> None:
        original = self._selected_connection()
        if original is None:
            self.app.notify("Sélectionne une connexion", severity="warning")
            return

        def done(conn: Connection | None) -> None:
            if conn is None or not self._save_store(self.app.store.replace, original.name, conn):
                return
            try:
                # l'historique des requêtes suit le renommage
                rename_history(original.name, conn.name)
            except OSError as exc:
                self.app.notify(f"Historique non renommé : {exc}", severity="warning")
            self._select_by_name(conn.name)
            self.app.notify(f"Connexion « {conn.name} » modifiée")

        self.app.push_screen(ConnectionForm(original), done)

    def action_duplicate(self) -> None:
        """Ouvre le formulaire de création pré-rempli avec une copie de la sélection."""
        original = self._selected_connection()
        if original is None:
            self.app.notify("Sélectionne une connexion à dupliquer", severity="warning")
            return
        taken = {c.name for c in self.app.store.connections}
        name, n = f"{original.name} (copie)", 1
        while name in taken:
            n += 1
            name = f"{original.name} (copie {n})"
        copy = replace(original, name=name)

        def done(conn: Connection | None) -> None:
            # nom unique : vérifié par le formulaire
            if conn is None or not self._save_store(self.app.store.add, conn):
                return
            self._select_by_name(conn.name)
            self.app.notify(f"Connexion « {conn.name} » enregistrée")

        self.app.push_screen(ConnectionForm(copy, duplicate=True), done)

    def action_delete(self) -> None:
        """Supprime (après confirmation) la connexion sélectionnée."""
        conn = self._selected_connection()
        if conn is None:
            self.app.notify("Sélectionne une connexion à supprimer", severity="warning")
            return

        def done(confirmed: bool | None) -> None:
            if not confirmed or not self._save_store(self.app.store.remove, conn.name):
                return
            try:
                delete_history(conn.name)
            except OSError as exc:
                self.app.notify(f"Historique non supprimé : {exc}", severity="warning")
            # curseur sur la connexion suivante (sinon la précédente), pas en tête de liste
            self._refresh_connections(index=self.list_widget.highlighted or 0)
            self.app.notify(f"Connexion « {conn.name} » supprimée")

        self.app.push_screen(
            ConfirmPrompt(f"Supprimer la connexion « {conn.name} » ?", "Supprimer"), done
        )

    def action_connect(self) -> None:
        conn = self._selected_connection()
        if conn is None:
            self.app.notify("Sélectionne une connexion", severity="warning")
            return
        self._set_status(f"⏳ Connexion à {conn.name}…")
        self._connect(conn)

    @work(thread=True, exclusive=True)
    def _connect(self, conn: Connection) -> None:
        db = Database(conn)
        try:
            db.connect()
            # sans base : on propose la liste des bases (MySQL : « No database
            # selected » sur SHOW TABLES ; Postgres : la base de l'utilisateur,
            # souvent vide)
            if not conn.database:
                tables, databases = None, db.list_databases()
            else:
                tables, databases = db.list_tables(), None
        except Exception as exc:
            # ferme aussi un tunnel SSH déjà ouvert
            db.close()
            call_ui(self, self._set_status, f"✗ {exc}")
            return
        # un thread n'est pas interrompu par l'annulation (connexion relancée) :
        # celle-ci est abandonnée, sinon deux écrans de requêtes seraient ouverts
        if get_current_worker().is_cancelled:
            db.close()
            return
        # succès : bascule vers l'écran de requêtes
        self.app.call_from_thread(self.app.open_query, db, tables, databases)
        call_ui(self, self._set_status, "")

    def action_import_dbeaver(self) -> None:
        workspace = os.environ.get("DBEAVER_WORKSPACE")
        try:
            imported = dbeaver.import_connections(workspace)
        except Exception as exc:  # data-sources.json illisible ou de structure inattendue
            self.app.notify(f"Import DBeaver impossible : {exc}", severity="error")
            return
        if not imported:
            self.app.notify("Aucune connexion DBeaver trouvée", severity="warning")
            return
        # nom déjà présent : la connexion locale (peut-être retouchée depuis un
        # import précédent) est conservée telle quelle, l'import ne l'écrase pas
        existing = {c.name for c in self.app.store.connections}
        new = [c for c in imported if c.name not in existing]
        skipped = len(imported) - len(new)
        if not new:
            self.app.notify(
                f"Aucune nouvelle connexion DBeaver : {skipped} déjà présente(s) (même nom)",
                severity="warning",
            )
            return
        if self._save_store(self.app.store.add, *new):
            self._refresh_connections(keep=new[0].name)
            ignored = f", {skipped} ignorée(s) (nom déjà présent)" if skipped else ""
            self.app.notify(f"{len(new)} connexion(s) importée(s) de DBeaver{ignored}")


@dataclass
class CellValue:
    """Saisie validée dans `CellEditor` (None = NULL)."""

    value: str | None


class CellEditor(Dialog[CellValue]):
    """Édition d'une cellule du résultat ; renvoie None si annulé."""

    def __init__(self, source: ColumnSource, value: str | None, is_default: bool = False):
        super().__init__()
        self._source = source
        self._value = value
        # cellule d'une ligne ajoutée jamais saisie : valeur par défaut de la colonne
        self._is_default = is_default

    def compose(self) -> ComposeResult:
        with Vertical(id="dialog"):
            yield Label(Text(self._source.label), classes="section")
            if self._is_default:
                current = "DEFAULT"
            else:
                current = "NULL" if self._value is None else "valeur"
            yield Label(
                f"Actuellement : {current} · Entrée valider · shift+Entrée saut de ligne",
                classes="hint",
            )
            yield SubmitTextArea(self._value or "", id="cell-value", classes="framed")
            with Horizontal(id="dialog-buttons"):
                yield Button("Valider", variant="primary", id="ok", action="screen.submit")
                yield Button("NULL", id="null", action="screen.set_null")
                yield cancel_button()

    def on_mount(self) -> None:
        editor = self.query_one("#cell-value", SubmitTextArea)
        editor.focus()
        editor.select_all()

    def action_submit(self) -> None:
        text = self.query_one("#cell-value", SubmitTextArea).text
        # NULL / DEFAULT validé sans rien saisir : cellule inchangée, pas une chaîne vide
        self.dismiss(None if not text and self._value is None else CellValue(text))

    def action_set_null(self) -> None:
        self.dismiss(CellValue(None))

    def on_submit_text_area_submitted(self, event: SubmitTextArea.Submitted) -> None:
        self.action_submit()


def _history_label(entry: HistoryEntry) -> Text:
    """Requête sur une ligne (blancs compactés) précédée de sa date."""
    label = Text(f"{entry.at}  ", style="dim")
    label.append(" ".join(entry.sql.split()))
    return label


class HistoryPrompt(FilterKeys, Dialog[str]):
    """Historique des requêtes d'une connexion ; résultat = requête à rappeler."""

    BINDINGS = [Binding("delete", "delete", "Supprimer")]

    def __init__(self, history: QueryHistory, title: str):
        super().__init__()
        self._history = history
        self._title = title
        self._visible: list[HistoryEntry] = []

    def compose(self) -> ComposeResult:
        with Vertical(id="dialog", classes="wide"):
            yield Label(Text(f"Historique — {self._title}"), classes="section")
            yield Label(
                "Tape pour filtrer · Entrée pour reprendre la requête · Suppr pour l'oublier",
                classes="hint",
            )
            yield FilterInput("filtrer l'historique…", id="history-filter")
            yield PickList(id="history", classes="framed list")
            yield CountLabel()
            with Horizontal(id="dialog-buttons"):
                yield Button("Reprendre", variant="primary", action="screen.submit")
                yield Button("Supprimer", variant="error", action="screen.delete")
                yield cancel_button()

    @property
    def filter_input(self) -> FilterInput:
        return self.query_one("#history-filter", FilterInput)

    @property
    def list_widget(self) -> PickList:
        return self.query_one("#history", PickList)

    def on_mount(self) -> None:
        self._refresh()
        self.filter_input.focus()

    def _refresh(self, index: int = 0) -> None:
        terms = self.filter_input.terms
        entries = self._history.entries
        self._visible = [e for e in entries if matches(e.sql, terms)]
        self.list_widget.set_labels((_history_label(e) for e in self._visible), highlight=index)
        self.query_one(CountLabel).show_count(len(self._visible), len(entries), "requête(s)")

    def _selected(self) -> HistoryEntry | None:
        index = self.list_widget.highlighted
        return self._visible[index] if index is not None and index < len(self._visible) else None

    def filter_changed(self) -> None:
        self._refresh()

    def filter_delete(self) -> bool:
        self.action_delete()
        return True

    def on_option_list_option_selected(self, event: OptionList.OptionSelected) -> None:
        self.action_submit()

    def action_submit(self) -> None:
        entry = self._selected()
        if entry is not None:
            self.dismiss(entry.sql)

    def action_delete(self) -> None:
        """Oublie la requête sélectionnée (sans confirmation : simple historique)."""
        entry = self._selected()
        if entry is None:
            return
        try:
            self._history.remove(entry)
        except OSError as exc:
            self.app.notify(f"Historique non enregistré : {exc}", severity="error")
        self._refresh(index=self.list_widget.highlighted or 0)


class ResultsTable(CopyTable):
    """Tableau des résultats : Entrée / F2 édite la cellule courante, double-clic la copie."""

    BINDINGS = [Binding("enter,f2", "edit_cell", "Modifier la cellule")]

    class EditRequested(Message):
        def __init__(self, coordinate: Coordinate):
            super().__init__()
            self.coordinate = coordinate

    def action_edit_cell(self) -> None:
        if self.row_count:
            self.post_message(self.EditRequested(self.cursor_coordinate))


class QueryScreen(FilterKeys, FullscreenMixin, Screen):
    """Écran de travail : tables, éditeur SQL et résultats."""

    BINDINGS = [
        Binding("ctrl+r", "run", "Exécuter"),
        Binding("ctrl+s", "save", "Enregistrer"),
        Binding("ctrl+n", "new_row", "Nouvelle ligne"),
        Binding("delete", "delete_row", "Supprimer la ligne"),
        # Échap : quitte le plein écran, sinon vide le filtre, sinon retour aux connexions
        Binding("escape", "escape", "Retour"),
        Binding("ctrl+b", "databases", "Bases"),
        Binding("f3", "history", "Historique"),
        Binding("f5", "reload", "Actualiser"),
        FULLSCREEN_BINDING,
    ]

    def __init__(
        self, db: Database, tables: list[str] | None, databases: list[str] | None = None
    ):
        super().__init__()
        # connexion ouverte, fermée quand l'écran est retiré (retour aux connexions)
        self._db = db
        self._tables = tables or []
        # tables=None : pas de base choisie, la barre latérale liste les bases
        self._databases = databases or []
        self._choosing_db = tables is None
        # base courante (change avec ctrl+b), cible des commandes de dump
        self._database = db.database
        # tables (ou bases) affichées après filtre, dans l'ordre de la liste
        self._visible: list[str] = []
        # dernier résultat affiché et modifications en attente :
        # (ligne, colonne) -> nouvelle valeur (None = NULL)
        self._result: QueryResult | None = None
        self._edits: dict[tuple[int, int], str | None] = {}
        # lignes ajoutées (index dans _result.rows), insérées au prochain ctrl+s
        self._new_rows: set[int] = set()
        # tri des résultats (clic sur un en-tête), par index de colonne
        self._sort = SortState()
        # enregistrement ou suppression en cours : les index de lignes doivent rester
        # valides, et la connexion ne doit être ni fermée ni changée de base entre-temps
        self._writing = False
        # changement de base en cours (ctrl+b puis Entrée sur une base)
        self._switching = False
        self._discard = DiscardGuard(self)
        self._history = QueryHistory(db.meta.name)

    def compose(self) -> ComposeResult:
        with Horizontal(id="main"):
            with Vertical(id="sidebar", classes="chrome"):
                # connexion ouverte : rappelée en permanence (le statut est écrasé)
                yield Label(Text(self._db.meta.name), classes="title")
                yield Label("Tables", classes="section", id="sidebar-title")
                yield FilterInput("filtrer les tables…", id="table-filter")
                yield PickList(id="tables", classes="framed list")
                yield CountLabel()
            with Vertical(id="workspace"):
                yield Label(
                    "Requête SQL  —  Entrée pour exécuter · shift+Entrée pour un saut de ligne",
                    classes="section chrome", id="query-title",
                )
                yield SubmitTextArea(
                    "SELECT 1;", id="query", language="sql", classes="editor-area framed chrome"
                )
                yield ResultsTable(id="results", cursor_type="cell", classes="framed")
                with Horizontal(id="status-bar"):
                    yield StatusLine()
                    yield Button(
                        "Plein écran", id="fullscreen", compact=True,
                        action="screen.toggle_fullscreen",
                    )
        yield Footer()

    @property
    def filter_input(self) -> FilterInput:
        return self.query_one("#table-filter", FilterInput)

    @property
    def list_widget(self) -> PickList:
        return self.query_one("#tables", PickList)

    def on_mount(self) -> None:
        if self._choosing_db:
            self._show_databases(self._databases)
        else:
            self._refresh_tables()
            self._set_status(
                f"✓ Connecté à {self._db.meta.name} — {len(self._tables)} table(s)"
            )
        try:
            self._history.load()
        except (OSError, ValueError) as exc:
            self.app.notify(f"Historique illisible : {exc}", severity="warning")
        self.filter_input.focus()

    def on_unmount(self) -> None:
        # hors du thread UI : la fermeture du tunnel SSH peut attendre le réseau
        threading.Thread(target=self._db.close, daemon=True).start()

    # --- évènements ------------------------------------------------------
    def on_submit_text_area_submitted(self, event: SubmitTextArea.Submitted) -> None:
        self.action_run()

    def on_results_table_edit_requested(self, event: ResultsTable.EditRequested) -> None:
        self._edit_cell(self._row_at(event.coordinate), event.coordinate.column)

    def on_option_list_option_selected(self, event: OptionList.OptionSelected) -> None:
        # Entrée / clic sur une table -> SELECT prêt à l'emploi
        if event.option_list.id == "tables":
            self._open_table()

    # --- barre latérale (tables ou bases) -----------------------------------
    def filter_changed(self) -> None:
        self._refresh_tables()

    def _refresh_tables(self, keep: str | None = None) -> None:
        terms = self.filter_input.terms
        items = self._databases if self._choosing_db else self._tables
        self._visible = [t for t in items if matches(t, terms)]
        index = self._visible.index(keep) if keep in self._visible else 0
        self.list_widget.set_labels(self._visible, highlight=index)
        noun = "base(s)" if self._choosing_db else "table(s)"
        self.query_one(CountLabel).show_count(len(self._visible), len(items), noun)

    def _set_sidebar(self, title: str, placeholder: str) -> None:
        """Bascule bases <-> tables : titre, filtre vidé, liste reconstruite."""
        self.query_one("#sidebar-title", Label).update(Text(title))
        self.filter_input.placeholder = placeholder
        # sans relancer Changed : la liste est reconstruite juste après
        self.filter_input.set_quietly("")
        self._refresh_tables()

    def _show_databases(self, databases: list[str]) -> None:
        self._choosing_db = True
        self._databases = databases
        self._set_sidebar("Bases", "filtrer les bases…")
        self._set_status(
            f"✓ Connecté à {self._db.meta.name} — choisis une base ({len(databases)}), Entrée pour l'ouvrir"
        )

    def _show_tables(self, database: str, tables: list[str]) -> None:
        self._switching = False
        self._choosing_db = False
        self._database = database
        self._tables = tables
        self._set_sidebar(f"Tables — {database}", "filtrer les tables…")
        self._set_status(f"✓ Base {database} — {len(tables)} table(s) · ctrl+b : autres bases")

    def _open_table(self) -> None:
        """Lance un SELECT sur la table sélectionnée (ou ouvre la base sélectionnée)."""
        index = self.list_widget.highlighted
        if index is None or not 0 <= index < len(self._visible):
            return
        if self._choosing_db:
            name = self._visible[index]
            if self._writing or self._switching:
                self.app.notify(BUSY, severity="warning")
                return
            if not self._db.table_refs_include_database:
                # Postgres : les clés (schéma, table) du résultat viseraient la
                # nouvelle base ; il est abandonné (avec ses modifications) avant
                # le changement, pour qu'aucun enregistrement ne parte entre-temps
                if not self._confirm_discard():
                    return
                self._show_result(QueryResult(columns=[], rows=[], rowcount=0), [])
            self._switching = True
            self._set_status(f"⏳ Ouverture de la base {name}…")
            self._use_database(name)
            return
        table = self._db.quote_table(self._visible[index])
        self.query_one("#query", SubmitTextArea).text = f"SELECT * FROM {table} LIMIT 100;"
        self.action_run()

    @work(thread=True, group="database")
    def _use_database(self, name: str) -> None:
        try:
            self._db.use_database(name)
            tables = self._db.list_tables()
        except Exception as exc:
            call_ui(self, self._switch_failed, f"✗ {exc}")
            return
        call_ui(self, self._show_tables, name, tables)

    def _switch_failed(self, message: str) -> None:
        # Postgres : l'ancienne connexion reste ouverte, base inchangée
        self._switching = False
        self._set_status(message)

    @work(thread=True, exclusive=True, group="database")
    def _load_databases(self) -> None:
        try:
            databases = self._db.list_databases()
        except Exception as exc:
            call_ui(self, self._set_status, f"✗ {exc}")
            return
        call_ui(self, self._show_databases, databases)

    @work(thread=True, exclusive=True, group="database")
    def _reload_tables(self, database: str) -> None:
        try:
            tables = self._db.list_tables()
        except Exception as exc:
            call_ui(self, self._set_status, f"✗ {exc}")
            return
        call_ui(self, self._tables_reloaded, database, tables)

    def _tables_reloaded(self, database: str, tables: list[str]) -> None:
        # base changée entre-temps : la liste lue n'est plus la bonne
        if self._choosing_db or self._switching or database != self._database:
            return
        index = self.list_widget.highlighted
        current = self._visible[index] if index is not None and index < len(self._visible) else None
        self._tables = tables
        self._refresh_tables(keep=current)
        self._set_status(f"✓ {len(tables)} table(s) relue(s)")

    # --- actions ---------------------------------------------------------
    def check_action(self, action: str, parameters: tuple) -> bool | None:
        # Suppr : seulement sur le tableau de résultats (masqué du pied de page sinon)
        if action == "delete_row":
            return self._result is not None and self.focused is self.query_one("#results")
        return True

    def fullscreen_target(self):
        return self.query_one("#results", ResultsTable)

    def fullscreen_changed(self, full: bool) -> None:
        self.query_one("#fullscreen", Button).label = "Réduire" if full else "Plein écran"

    def action_databases(self) -> None:
        # plein écran : la barre latérale (liste des bases) doit redevenir visible
        self.leave_fullscreen()
        self._set_status("⏳ Lecture des bases…")
        self._load_databases()

    def action_reload(self) -> None:
        """Relit la liste des tables (ou des bases) de la barre latérale."""
        if self._switching:
            self.app.notify(BUSY, severity="warning")
            return
        if self._choosing_db:
            self.action_databases()
            return
        self._set_status("⏳ Lecture des tables…")
        self._reload_tables(self._database)

    def action_history(self) -> None:
        if not self._history.entries:
            self.app.notify("Historique vide pour cette connexion")
            return

        def done(sql: str | None) -> None:
            if sql is None:
                return
            editor = self.query_one("#query", SubmitTextArea)
            editor.text = sql
            self.leave_fullscreen()
            editor.focus()
            editor.move_cursor(editor.document.end)

        self.app.push_screen(HistoryPrompt(self._history, self._db.meta.name), done)

    def action_back(self) -> None:
        # quitter l'écran ferme la connexion : pas au milieu d'un enregistrement
        if self._writing:
            self.app.notify(BUSY, severity="warning")
            return
        if self._confirm_discard():
            self.app.pop_screen()

    def action_escape(self) -> None:
        if not self.leave_fullscreen() and not self.clear_filter():
            self.action_back()

    def action_run(self) -> None:
        editor = self.query_one("#query", SubmitTextArea)
        sql = editor.selected_text or editor.text
        if not sql.strip():
            return
        # le résultat affiché (index de lignes) est utilisé par l'écriture en cours
        if self._writing or self._switching:
            self.app.notify(BUSY, severity="warning")
            return
        if not self._confirm_discard():
            return
        self._set_status("⏳ Exécution…")
        self._run_query(sql)

    # exclusive : marque la requête précédente comme annulée, sans arrêter son
    # thread ; le verrou de Database les exécute l'une après l'autre
    @work(thread=True, exclusive=True, group="query")
    def _run_query(self, sql: str) -> None:
        try:
            result = self._db.execute(sql, max_rows=MAX_ROWS)
        except Exception as exc:
            if not get_current_worker().is_cancelled:
                call_ui(self, self._set_status, f"✗ {exc}")
            return
        # relancée entre-temps : seule la dernière requête est affichée
        if get_current_worker().is_cancelled:
            return
        # conversion en texte dans le worker, pas sur le thread UI
        cells = [[_cell(v) for v in row] for row in result.rows]
        call_ui(self, self._query_done, sql, result, cells)

    def _query_done(self, sql: str, result: QueryResult, cells: list[list[Text]]) -> None:
        # requête exécutée (même si son résultat est écarté ci-dessous)
        try:
            self._history.add(sql)
        except OSError as exc:
            self.app.notify(f"Historique non enregistré : {exc}", severity="warning")
        # base changée pendant l'exécution : résultat (et ses clés) d'une autre base
        if self._switching or result.database != self._database:
            self._set_status("✗ Base changée pendant l'exécution, relance la requête")
            return
        self._show_result(result, cells)

    def _show_result(self, result: QueryResult, cells: list[list[Text]]) -> None:
        table = self.query_one("#results", ResultsTable)
        table.clear(columns=True)
        self._result = result if result.columns else None
        self._edits.clear()
        self._new_rows.clear()
        self._sort.reset()
        self.refresh_bindings()
        if result.columns:
            self._add_columns(result)
            for i, row in enumerate(cells):
                table.add_row(*row, key=str(i))
            editable = "modifiable (Entrée sur une cellule)" if result.keys else "lecture seule"
            count = (
                f"{result.rowcount} premières lignes (résultat tronqué)"
                if result.truncated else f"{result.rowcount} ligne(s)"
            )
            self._set_status(f"✓ {count} — {editable}")
        else:
            self._set_status(f"✓ {result.message}")

    def _add_columns(self, result: QueryResult) -> None:
        table = self.query_one("#results", ResultsTable)
        # clés = index : survivent aux noms de colonnes en double
        for i, name in enumerate(result.columns):
            table.add_column(self._sort.label(name, i), key=str(i))

    def on_data_table_header_selected(self, event: DataTable.HeaderSelected) -> None:
        # clic sur un en-tête -> tri croissant, décroissant, puis ordre d'origine
        if event.data_table.id != "results" or self._result is None:
            return
        self._sort.toggle(int(event.column_key.value))
        self._sort_results()

    def _sort_results(self) -> None:
        """Réordonne le tableau selon `_sort`, sur les valeurs affichées (modifications comprises).

        Les clés de ligne (index dans `_result.rows`) ne changent pas : édition,
        suppression et enregistrement retrouvent leurs lignes après le tri.
        Sans tri : ordre du résultat, lignes ajoutées en fin.
        """
        result = self._result
        table = self.query_one("#results", ResultsTable)
        # cellules déjà rendues (styles NULL / DEFAULT / modifiée) réutilisées telles quelles
        cells = {int(key.value): table.get_row(key) for key in table.rows}
        order = sorted(cells)
        col = self._sort.column
        if col is not None:
            def value(row: int):
                if (row, col) in self._edits:
                    return self._edits[(row, col)]
                if row in self._new_rows:
                    return None  # DEFAULT : rangée avec les NULL
                return result.rows[row][col]

            values = {row: value(row) for row in order}
            # NULL en fin de tableau quel que soit le sens
            order = self._sort.sort(
                (row for row in order if values[row] is not None),
                key=lambda row: _sort_key(values[row]),
            ) + [row for row in order if values[row] is None]
        column = table.cursor_column
        table.clear(columns=True)
        self._add_columns(result)
        for row in order:
            table.add_row(*cells[row], key=str(row))
        table.move_cursor(row=0, column=column if col is None else col)

    # --- édition des résultats ---------------------------------------------
    def _edit_cell(self, row: int, col: int) -> None:
        result = self._result
        if result is None:
            return
        source = result.sources[col]
        if source is None:
            self.app.notify(
                "Colonne non modifiable : elle doit venir d'une table dont "
                "la clé primaire figure dans le résultat",
                severity="warning",
            )
            return
        original = result.rows[row][col]
        if isinstance(original, (bytes, bytearray, memoryview)):
            self.app.notify("Valeur binaire : édition non supportée", severity="warning")
            return
        is_new = row in self._new_rows
        if (row, col) in self._edits:
            current = self._edits[(row, col)]
        else:
            current = None if original is None else _to_text(original)

        def done(edit: CellValue | None) -> None:
            # le résultat a pu être remplacé pendant que la modale était ouverte
            if edit is None or self._result is not result:
                return
            # ligne ajoutée : toute saisie compte (NULL explicite ≠ valeur par défaut)
            unchanged = not is_new and (
                edit.value is None if original is None else edit.value == _to_text(original)
            )
            if unchanged:
                self._edits.pop((row, col), None)
            else:
                self._edits[(row, col)] = edit.value
            self._discard.reset()
            self.query_one("#results", ResultsTable).update_cell(
                str(row), str(col),
                _cell(edit.value if not unchanged else original, edited=not unchanged),
            )
            self._show_pending()

        is_default = is_new and (row, col) not in self._edits
        self.app.push_screen(CellEditor(source, current, is_default), done)

    def _can_insert(self, verb: str) -> bool:
        """Ajout de ligne possible : résultat issu d'une seule table, clé primaire comprise."""
        if self._result is None or len(self._result.keys) != 1:
            self.app.notify(
                f"{verb} impossible : le résultat doit venir d'une seule table "
                "dont la clé primaire figure dans le résultat",
                severity="warning",
            )
            return False
        return True

    def action_new_row(self) -> None:
        """Ajoute une ligne vide en fin de résultat, insérée au prochain ctrl+s."""
        if self._can_insert("Ajout"):
            self._append_row({})

    def action_duplicate_row(self) -> None:
        """Ajoute en fin de résultat une copie de la ligne courante (modifications
        comprises), insérée au prochain ctrl+s.

        La clé primaire reste à DEFAULT (sinon doublon de clé) ; une valeur binaire
        aussi, faute de pouvoir la saisir en texte.
        """
        table = self.query_one("#results", ResultsTable)
        if not self._can_insert("Duplication") or not table.row_count:
            return
        result = self._result
        source_row = self._row_at(table.cursor_coordinate)
        (key_indexes,) = result.keys.values()
        values: dict[int, str | None] = {}
        skipped_binary = False
        for col, source in enumerate(result.sources):
            if source is None or col in key_indexes:
                continue
            if (source_row, col) in self._edits:
                values[col] = self._edits[(source_row, col)]
            elif source_row in self._new_rows:
                continue  # cellule DEFAULT d'une ligne ajoutée : reste DEFAULT
            else:
                original = result.rows[source_row][col]
                if isinstance(original, (bytes, bytearray, memoryview)):
                    skipped_binary = True
                    continue
                # NULL d'origine copié en NULL explicite (≠ valeur par défaut)
                values[col] = None if original is None else _to_text(original)
        self._append_row(values)
        if skipped_binary:
            self.app.notify(
                "Valeurs binaires non copiées (laissées à DEFAULT)", severity="warning"
            )

    def _append_row(self, values: dict[int, str | None]) -> None:
        """Ajoute une ligne en fin de résultat : `values` (colonne -> valeur) saisies,
        les autres colonnes de la table à DEFAULT."""
        result = self._result
        row = len(result.rows)
        result.rows.append((None,) * len(result.columns))
        self._new_rows.add(row)
        for col, value in values.items():
            self._edits[(row, col)] = value
        self._discard.reset()
        table = self.query_one("#results", ResultsTable)

        def cell(col: int, source) -> Text:
            if source is None:
                return Text("")  # colonne calculée (hors table) : vide, non modifiable
            if col in values:
                return _cell(values[col], edited=True)
            return _default_cell()

        table.add_row(
            *(cell(col, source) for col, source in enumerate(result.sources)),
            key=str(row),
        )
        first = next(i for i, source in enumerate(result.sources) if source)
        table.move_cursor(row=table.get_row_index(str(row)), column=first)
        table.focus()
        self._show_pending()

    def _row_at(self, coordinate: Coordinate) -> int:
        """Index dans `_result.rows` de la ligne affichée à `coordinate`.

        Clé de ligne = index : reste juste après le retrait d'une ligne du tableau
        (l'entrée de `_result.rows` est alors simplement inutilisée).
        """
        table = self.query_one("#results", ResultsTable)
        return int(table.coordinate_to_cell_key(coordinate).row_key.value)

    def action_delete_row(self) -> None:
        """Retire une ligne ajoutée, ou supprime en base la ligne courante (après confirmation)."""
        result = self._result
        table = self.query_one("#results", ResultsTable)
        if result is None or not table.row_count:
            return
        if self._writing:
            self.app.notify(BUSY, severity="warning")
            return
        row = self._row_at(table.cursor_coordinate)
        if row in self._new_rows:
            # pas encore en base : retrait local, sans confirmation
            self._new_rows.discard(row)
            self._remove_row(row)
            self._show_pending()
            return
        if len(result.keys) != 1:
            self.app.notify(
                "Suppression impossible : le résultat doit venir d'une seule table "
                "dont la clé primaire figure dans le résultat",
                severity="warning",
            )
            return
        (ref, key_indexes), = result.keys.items()
        # clé = valeurs d'origine, même si la clé primaire est en cours de modification
        key = {result.sources[i].column: result.rows[row][i] for i in key_indexes}
        described = ", ".join(f"{col} = {_to_text(value)}" for col, value in key.items())
        pending = sum(1 for r, _ in self._edits if r == row)
        warning = f"\n{pending} modification(s) non enregistrée(s) perdue(s)." if pending else ""

        def done(confirmed: bool | None) -> None:
            # le résultat a pu être remplacé pendant que la modale était ouverte
            if not confirmed or self._result is not result or self._writing:
                return
            self._writing = True
            self._set_status("⏳ Suppression…")
            self._delete(result, row, ref, key)

        self.app.push_screen(
            ConfirmPrompt(
                f"Supprimer la ligne {ref[0]}.{ref[1]} ({described}) ?{warning}", "Supprimer"
            ),
            done,
        )

    @work(thread=True)
    def _delete(self, result: QueryResult, row: int, ref: TableRef, key: dict) -> None:
        try:
            self._db.delete_row(ref, key)
        except Exception as exc:
            call_ui(self, self._write_failed, f"✗ Rien n'a été supprimé : {exc}")
            return
        call_ui(self, self._deleted, result, row)

    def _deleted(self, result: QueryResult, row: int) -> None:
        self._writing = False
        if self._result is not result:
            return
        self._remove_row(row)
        pending = self._pending_label()
        self._set_status("✓ Ligne supprimée" + (f" — {pending} en attente" if pending else ""))

    def _write_failed(self, message: str) -> None:
        self._writing = False
        self._set_status(message)

    def _remove_row(self, row: int) -> None:
        """Retire la ligne du tableau et ses modifications en attente."""
        for cell in [cell for cell in self._edits if cell[0] == row]:
            del self._edits[cell]
        table = self.query_one("#results", ResultsTable)
        coordinate = table.cursor_coordinate
        table.remove_row(str(row))
        # curseur sur la ligne suivante (ou la précédente en fin de tableau)
        if table.row_count:
            table.move_cursor(row=min(coordinate.row, table.row_count - 1), column=coordinate.column)

    def _pending_label(self) -> str:
        parts = []
        if self._edits:
            parts.append(f"{len(self._edits)} cellule(s) modifiée(s)")
        if self._new_rows:
            parts.append(f"{len(self._new_rows)} ligne(s) ajoutée(s)")
        return ", ".join(parts)

    def _show_pending(self) -> None:
        if self._edits or self._new_rows:
            self._set_status(f"✎ {self._pending_label()} — ctrl+s pour enregistrer")
        else:
            self._set_status("Aucune modification en attente")

    def _confirm_discard(self) -> bool:
        """Faut-il continuer malgré des modifications non enregistrées ? (avertit une fois)"""
        return self._discard.allow(
            bool(self._edits or self._new_rows),
            f"{self._pending_label()} non enregistrée(s) : ctrl+s pour enregistrer, "
            "ou recommence pour les abandonner",
        )

    def _build_inserts(
        self, result: QueryResult, edits: dict, new_rows: list[int]
    ) -> list[RowInsert]:
        """Un INSERT par ligne ajoutée, avec les seules cellules saisies."""
        (table, key_indexes), = result.keys.items()
        returning = [s.column for s in result.sources if s]
        key = [result.sources[i].column for i in key_indexes]
        return [
            RowInsert(
                table=table,
                values={
                    result.sources[col].column: value
                    for (r, col), value in sorted(edits.items()) if r == row
                },
                returning=returning,
                key=key,
            )
            for row in new_rows
        ]

    def _build_updates(self, result: QueryResult, edits: dict) -> list[RowUpdate]:
        """Regroupe les cellules modifiées en un UPDATE par (ligne, table)."""
        grouped: dict[tuple[int, TableRef], dict[str, str | None]] = {}
        for (row, col), value in sorted(edits.items()):
            if row in self._new_rows:  # insérée, pas mise à jour
                continue
            source = result.sources[col]
            grouped.setdefault((row, source.table), {})[source.column] = value
        updates = []
        for (row, table), values in grouped.items():
            # clé = valeurs d'origine, même si la clé primaire elle-même est modifiée
            key = {result.sources[i].column: result.rows[row][i] for i in result.keys[table]}
            updates.append(RowUpdate(table=table, values=values, key=key))
        return updates

    def action_save(self) -> None:
        result = self._result
        if result is None or not (self._edits or self._new_rows):
            self.app.notify("Aucune modification à enregistrer")
            return
        if self._writing:
            self.app.notify(BUSY, severity="warning")
            return
        self._writing = True
        edits = dict(self._edits)
        new_rows = sorted(self._new_rows)
        self._set_status("⏳ Enregistrement…")
        self._save(
            result, edits, new_rows,
            self._build_updates(result, edits),
            self._build_inserts(result, edits, new_rows) if new_rows else [],
        )

    # pas exclusive : `_writing` empêche déjà deux écritures simultanées
    @work(thread=True)
    def _save(
        self, result: QueryResult, edits: dict, new_rows: list[int],
        updates: list[RowUpdate], inserts: list[RowInsert],
    ) -> None:
        try:
            inserted = self._db.apply_updates(updates, inserts)
        except Exception as exc:
            call_ui(self, self._write_failed, f"✗ Rien n'a été enregistré : {exc}")
            return
        call_ui(self, self._saved, result, edits, len(updates), dict(zip(new_rows, inserted)))

    def _saved(
        self, result: QueryResult, edits: dict, count: int, inserted: dict[int, tuple | None]
    ) -> None:
        self._writing = False
        # les valeurs enregistrées deviennent les valeurs d'origine des lignes
        for (row, col), value in edits.items():
            values = list(result.rows[row])
            values[col] = value
            result.rows[row] = tuple(values)
        # lignes insérées : valeurs relues en base (clé générée, valeurs par défaut)
        editable = [i for i, source in enumerate(result.sources) if source]
        lost = 0
        for row, read_back in inserted.items():
            if read_back is None:
                lost += 1
                continue
            values = list(result.rows[row])
            for i, value in zip(editable, read_back):
                values[i] = value
            result.rows[row] = tuple(values)
        if self._result is not result:
            return
        table = self.query_one("#results", ResultsTable)
        self._new_rows -= inserted.keys()
        for row in inserted:
            for col in editable:
                if (row, col) not in edits:
                    table.update_cell(str(row), str(col), _cell(result.rows[row][col]))
        for cell, value in edits.items():
            # une cellule ressaisie pendant l'enregistrement reste en attente
            if cell in self._edits and self._edits[cell] == value:
                del self._edits[cell]
                table.update_cell(str(cell[0]), str(cell[1]), _cell(result.rows[cell[0]][cell[1]]))
        done = [f"{count} ligne(s) mise(s) à jour"] if count or not inserted else []
        if inserted:
            done.append(f"{len(inserted)} ligne(s) ajoutée(s)")
        pending = self._pending_label()
        suffix = f" — {pending} encore en attente" if pending else ""
        self._set_status(f"✓ {', '.join(done)}{suffix}")
        if lost:
            self.app.notify(
                f"{lost} ligne(s) ajoutée(s) non relue(s) : relance la requête avant de les modifier",
                severity="warning",
            )

    def _set_status(self, text: str) -> None:
        self.query_one(StatusLine).set_text(text)

    def dump_target(self) -> tuple[Connection, str] | None:
        """Connexion et base visées par les commandes dump/restauration de la palette."""
        return self._db.meta, self._database


class SqlTui(BaseApp):
    CSS_PATH = [COMMON_CSS, "app.tcss"]
    TITLE = "SQL TUI"

    def __init__(self):
        super().__init__()
        self.store = ConnectionStore()

    def on_mount(self) -> None:
        self.load_store()
        self.push_screen(ConnectionScreen())

    def load_store(self) -> bool:
        """(Re)lit le fichier des connexions ; False (avec alerte) s'il est illisible."""
        try:
            self.store.load()
        except (OSError, ValueError, TypeError, AttributeError) as exc:
            # la prochaine sauvegarde écrasera le fichier : on en garde une copie
            try:
                kept = f"copie conservée dans {self.store.backup()}"
            except OSError:
                kept = "copie impossible"
            self.notify(
                f"{self.store.path} illisible ({exc}) — {kept}", severity="error", timeout=15
            )
            return False
        return True

    def get_system_commands(self, screen):
        yield from super().get_system_commands(screen)
        if isinstance(screen, ConnectionScreen):
            yield SystemCommand(
                "Dupliquer la connexion",
                "Créer une connexion à partir de celle sélectionnée",
                screen.action_duplicate,
            )
            yield SystemCommand(
                "Import DBeaver", "Importer les connexions de DBeaver",
                screen.action_import_dbeaver,
            )
        if isinstance(screen, QueryScreen):
            yield SystemCommand(
                "Connexions", "Revenir à l'écran des connexions", screen.action_back
            )
            yield SystemCommand(
                "Historique", "Requêtes déjà exécutées sur cette connexion (F3)",
                screen.action_history,
            )
            yield SystemCommand(
                "Dupliquer la ligne",
                "Copier la ligne courante du résultat (sauf la clé primaire), insérée au ctrl+s",
                screen.action_duplicate_row,
            )
        if isinstance(screen, (ConnectionScreen, QueryScreen)):
            yield SystemCommand(
                "Copier le chemin des connexions",
                "Chemin (sur l'hôte) du dossier de connections.json",
                lambda: copy_host_path(self, self.store.path.parent),
            )
            yield SystemCommand(
                "Copier la commande de dump",
                "pg_dump / mysqldump de la base vers ~/Téléchargements",
                lambda: self._copy_command(screen, dump_command, "dump"),
            )
            yield SystemCommand(
                "Copier la commande de restauration",
                "psql / mysql depuis un dump de ~/Téléchargements (nom du fichier à compléter)",
                lambda: self._copy_command(screen, restore_command, "restauration"),
            )

    def _copy_command(self, screen, build, kind: str) -> None:
        target = screen.dump_target()
        if target is None:
            self.notify("Aucune connexion sélectionnée", severity="warning")
            return
        conn, database = target
        try:
            command = build(conn, database)
        except ValueError as exc:
            self.notify(str(exc), severity="warning")
            return
        to_clipboard(self, command)
        # pas la commande elle-même : elle contient le mot de passe
        self.notify(f"Commande de {kind} copiée ({database or conn.name})", timeout=3)

    def open_query(
        self, db: Database, tables: list[str] | None, databases: list[str] | None = None
    ) -> None:
        """Connexion réussie : ouvre l'écran requêtes, qui possède la connexion."""
        self.push_screen(QueryScreen(db, tables, databases))


def main() -> None:
    SqlTui().run()


if __name__ == "__main__":
    main()
