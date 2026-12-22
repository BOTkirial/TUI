"""Tableaux partagés par les TUI."""

from __future__ import annotations

import csv
import io
from dataclasses import dataclass
from typing import Hashable, Iterable

from rich.cells import cell_len
from rich.text import Text
from textual import events
from textual.geometry import Size
from textual.widgets import DataTable

from .clipboard import to_clipboard

# indicateurs de tri ajoutés aux en-têtes par SortState.label
_SORT_MARKS = (" ▲", " ▼")


def _plain(value) -> str:
    return value.plain if hasattr(value, "plain") else str(value)


def table_text(table: DataTable) -> str:
    """Lignes affichées du tableau (ordre, filtre et tri compris), en-têtes en tête,
    au format TSV : se colle tel quel dans un tableur.

    Une cellule contenant tabulation, saut de ligne ou guillemet est mise entre
    guillemets (convention Excel/LibreOffice), sinon elle décalerait les colonnes.
    """
    out = io.StringIO()
    writer = csv.writer(out, dialect="excel-tab", lineterminator="\n")
    header = []
    for column in table.ordered_columns:
        label = _plain(column.label)
        for mark in _SORT_MARKS:
            label = label.removesuffix(mark)
        header.append(label)
    writer.writerow(header)
    for row in table.ordered_rows:
        writer.writerow(_plain(cell) for cell in table.get_row(row.key))
    return out.getvalue()


def displayed_table(screen) -> DataTable | None:
    """Tableau à copier : celui qui a le focus, sinon le premier affiché à l'écran
    (un tableau d'un onglet masqué a une région vide)."""
    focused = screen.focused
    if isinstance(focused, DataTable):
        return focused
    for table in screen.query(DataTable):
        if table.region.area:
            return table
    return None


def copy_table(app, table: DataTable) -> None:
    """Copie tout le tableau (TSV) et l'annonce."""
    if not table.row_count:
        app.notify("Tableau vide", severity="warning", timeout=1.5)
        return
    to_clipboard(app, table_text(table))
    app.notify(f"{table.row_count} ligne(s) copiée(s)", timeout=1.5)


class AutoWidthTable(DataTable):
    """DataTable dont les colonnes automatiques s'affichent à leur vraie largeur,
    et dont la largeur des colonnes est calculée vite sur de gros résultats.

    Contournements Textual (8.x) :
    - la largeur des colonnes automatiques n'est calculée qu'au prochain idle, et
      la largeur ne fait pas partie de la clé du cache des cellules rendues ;
      celles affichées entre-temps (à la largeur de l'en-tête) restaient
      tronquées, typiquement après un filtre : le cache est vidé après le calcul ;
    - ce calcul passe par la mesure générique de Rich, cellule par cellule
      (~1,4 s pour 10 000 lignes de 5 colonnes) : pour des cellules `Text` sur
      une ligne, la largeur est lue directement (~10 fois plus rapide).
    """

    def _update_dimensions(self, new_rows) -> None:
        if self._fast_update_dimensions(new_rows):
            self._update_virtual_size()
        else:
            super()._update_dimensions(new_rows)
        self._clear_caches()

    def _update_virtual_size(self) -> None:
        """Taille défilable, comme en fin de `DataTable._update_dimensions` : sans
        elle, pas de défilement et le curseur placé hors de la vue y reste."""
        width = sum(column.get_render_width(self) for column in self.columns.values())
        header = self.header_height if self.show_header else 0
        self.virtual_size = Size(
            width + self._row_label_column_width, self._total_row_height + header
        )

    def _fast_update_dimensions(self, new_rows) -> bool:
        """Largeurs des colonnes pour des lignes de `Text` simples ; False (rien
        modifié) si une ligne sort de ce cas, le calcul de Textual prend alors le relais."""
        columns = self.ordered_columns
        widths = [column.content_width for column in columns]
        for row_key in new_rows:
            row = self.rows.get(row_key)
            if row is None:
                continue  # retirée avant l'idle
            if row.label is not None or row.auto_height:
                return False
            cells = self._data.get(row_key, {})
            for i, column in enumerate(columns):
                cell = cells.get(column.key)
                if cell is None:
                    continue
                if not isinstance(cell, Text):
                    return False
                plain = cell.plain
                width = (
                    max(cell_len(line) for line in plain.split("\n"))
                    if "\n" in plain else cell.cell_len
                )
                if width > widths[i]:
                    widths[i] = width
        for column, width in zip(columns, widths):
            column.content_width = width
        return True


class CopyTable(AutoWidthTable):
    """Tableau dont la cellule courante se copie (ctrl+shift+c ou double-clic)."""

    def copy_text(self) -> str:
        """Contenu complet de la cellule courante (hook de copie de BaseApp)."""
        if not self.row_count:
            return ""
        cell = self.get_cell_at(self.cursor_coordinate)
        return cell.plain if hasattr(cell, "plain") else str(cell)

    def on_click(self, event: events.Click) -> None:
        # le 1er clic (géré par DataTable) a déjà placé le curseur sur la cellule ;
        # row < 0 = en-tête, dont le clic ne déplace pas le curseur
        if event.chain != 2 or event.style.meta.get("row", -1) < 0:
            return
        text = self.copy_text()
        if text:
            to_clipboard(self.app, text)
            self.app.notify("Cellule copiée", timeout=1.5)


@dataclass
class SortState:
    """Tri par clic sur un en-tête, identique dans toutes les TUI :
    1er clic croissant (▲), 2e décroissant (▼), 3e retour à l'ordre d'origine."""

    column: Hashable | None = None
    descending: bool = False

    @property
    def active(self) -> bool:
        return self.column is not None

    def toggle(self, column: Hashable) -> None:
        if self.column != column:
            self.column, self.descending = column, False
        elif not self.descending:
            self.descending = True
        else:
            self.reset()

    def reset(self) -> None:
        self.column, self.descending = None, False

    def label(self, title: str, column: Hashable) -> Text:
        """En-tête de colonne, avec ▲/▼ si elle porte le tri ; Text : pas de markup."""
        label = Text(title)
        if self.column == column:
            label.append(" ▼" if self.descending else " ▲")
        return label

    def sort(self, items: Iterable, key) -> list:
        """`items` triés selon l'état (inchangés si aucun tri)."""
        items = list(items)
        if self.active:
            items.sort(key=key, reverse=self.descending)
        return items
