from __future__ import annotations

from PyQt6 import QtCore, QtWidgets

from year_planner_inventory import InventoryEntry, scan_year_inventory


class YearPlannerDialog(QtWidgets.QDialog):
    """Session-only annual planner selection and unscheduled-file list."""

    def __init__(self, year: str, parent=None):
        super().__init__(parent)
        self.year = str(year)
        self.master_path = ""
        self._entries: dict[str, InventoryEntry] = {}
        self._pending_paths: list[str] = []

        self.setWindowTitle(f"Planeador anual — {self.year}")
        self.resize(1050, 620)
        self.setMinimumSize(820, 480)
        self.setModal(True)
        self.setStyleSheet("""
            QDialog { background: #202020; color: #e6e6e6; }
            QLabel { color: #e6e6e6; }
            QListWidget {
                background: #171717;
                color: #e6e6e6;
                border: 1px solid #444444;
                border-radius: 4px;
                padding: 4px;
            }
            QListWidget::item { padding: 5px; }
            QListWidget::item:selected {
                background: #245a91;
                color: #ffffff;
            }
            QPushButton {
                background: #383838;
                color: #eeeeee;
                border: 1px solid #505050;
                border-radius: 4px;
                padding: 7px 12px;
                min-width: 90px;
            }
            QPushButton:hover { background: #4a4a4a; }
            QPushButton:disabled { color: #777777; background: #292929; }
        """)

        self._build_ui()
        self._load_inventory()

    def _build_ui(self) -> None:
        root = QtWidgets.QVBoxLayout(self)
        root.setContentsMargins(12, 12, 12, 12)
        root.setSpacing(8)

        self.master_label = QtWidgets.QLabel("Buscando carpeta master…")
        self.master_label.setTextInteractionFlags(
            QtCore.Qt.TextInteractionFlag.TextSelectableByMouse
        )
        root.addWidget(self.master_label)

        lists_layout = QtWidgets.QHBoxLayout()
        lists_layout.setSpacing(10)

        available_column = QtWidgets.QVBoxLayout()
        available_header = QtWidgets.QHBoxLayout()
        available_header.addWidget(QtWidgets.QLabel("Archivos disponibles"))
        available_header.addStretch(1)
        self.available_count = QtWidgets.QLabel("0")
        available_header.addWidget(self.available_count)
        available_column.addLayout(available_header)

        self.available_list = QtWidgets.QListWidget()
        self.available_list.setSelectionMode(
            QtWidgets.QAbstractItemView.SelectionMode.ExtendedSelection
        )
        self.available_list.itemDoubleClicked.connect(
            lambda _item: self.add_selected()
        )
        self.available_list.itemSelectionChanged.connect(self._update_buttons)
        available_column.addWidget(self.available_list, 1)

        middle_column = QtWidgets.QVBoxLayout()
        middle_column.addStretch(1)
        self.add_button = QtWidgets.QPushButton("Añadir  →")
        self.add_button.clicked.connect(self.add_selected)
        middle_column.addWidget(self.add_button)
        self.remove_button = QtWidgets.QPushButton("←  Retirar")
        self.remove_button.clicked.connect(self.remove_selected)
        middle_column.addWidget(self.remove_button)
        middle_column.addStretch(1)

        pending_column = QtWidgets.QVBoxLayout()
        pending_header = QtWidgets.QHBoxLayout()
        pending_header.addWidget(QtWidgets.QLabel("En el plan — pendientes de fecha"))
        pending_header.addStretch(1)
        self.pending_count = QtWidgets.QLabel("0")
        pending_header.addWidget(self.pending_count)
        pending_column.addLayout(pending_header)

        self.pending_list = QtWidgets.QListWidget()
        self.pending_list.setSelectionMode(
            QtWidgets.QAbstractItemView.SelectionMode.ExtendedSelection
        )
        self.pending_list.itemDoubleClicked.connect(
            lambda _item: self.remove_selected()
        )
        self.pending_list.itemSelectionChanged.connect(self._update_buttons)
        pending_column.addWidget(self.pending_list, 1)

        lists_layout.addLayout(available_column, 1)
        lists_layout.addLayout(middle_column)
        lists_layout.addLayout(pending_column, 1)
        root.addLayout(lists_layout, 1)

        self.status_label = QtWidgets.QLabel(
            "La selección es temporal en esta etapa. La asignación por día y "
            "el guardado en The_Year_{year}.md se incorporarán después."
        )
        self.status_label.setWordWrap(True)
        self.status_label.setStyleSheet("color: #aaaaaa;")
        root.addWidget(self.status_label)

        footer = QtWidgets.QHBoxLayout()
        footer.addStretch(1)
        close_button = QtWidgets.QPushButton("Cerrar")
        close_button.clicked.connect(self.accept)
        footer.addWidget(close_button)
        root.addLayout(footer)

        self._update_counts()
        self._update_buttons()

    def _load_inventory(self) -> None:
        try:
            inventory = scan_year_inventory(self.year)
        except Exception as error:
            self.master_label.setText("No se pudo localizar o leer la carpeta master.")
            self.status_label.setText(str(error))
            self.available_list.setEnabled(False)
            self.pending_list.setEnabled(False)
            self._update_buttons()
            return

        self.master_path = inventory["master_path"]
        self.master_label.setText(f"Master: {self.master_path}")
        self._entries = {
            entry["relative_path"]: entry for entry in inventory["files"]
        }

        for relative_path in sorted(
            self._entries,
            key=lambda value: (
                self._entries[value]["source_folder"].casefold(),
                self._entries[value]["filename"].casefold(),
            ),
        ):
            entry = self._entries[relative_path]
            item = QtWidgets.QListWidgetItem(
                f'{entry["filename"]}   [{entry["source_folder"] or "master"}]'
            )
            item.setData(QtCore.Qt.ItemDataRole.UserRole, relative_path)
            item.setToolTip(relative_path)
            self.available_list.addItem(item)

        self.status_label.setText(
            f"Inventario cargado: {len(self._entries)} archivos. "
            "Añade los que quieras incorporar al planeador."
        )
        self._update_counts()
        self._update_buttons()

    def add_selected(self) -> None:
        selected = self.available_list.selectedItems()
        if not selected:
            return

        for item in selected:
            relative_path = item.data(QtCore.Qt.ItemDataRole.UserRole)
            if relative_path and relative_path not in self._pending_paths:
                self._pending_paths.append(relative_path)

        self._rebuild_lists()

    def remove_selected(self) -> None:
        selected = self.pending_list.selectedItems()
        if not selected:
            return

        removing = {
            item.data(QtCore.Qt.ItemDataRole.UserRole) for item in selected
        }
        self._pending_paths = [
            path for path in self._pending_paths if path not in removing
        ]
        self._rebuild_lists()

    def _rebuild_lists(self) -> None:
        self.available_list.clear()
        self.pending_list.clear()

        pending_set = set(self._pending_paths)
        ordered_paths = sorted(
            self._entries,
            key=lambda value: (
                self._entries[value]["source_folder"].casefold(),
                self._entries[value]["filename"].casefold(),
            ),
        )

        for relative_path in ordered_paths:
            entry = self._entries[relative_path]
            item = QtWidgets.QListWidgetItem(
                f'{entry["filename"]}   [{entry["source_folder"] or "master"}]'
            )
            item.setData(QtCore.Qt.ItemDataRole.UserRole, relative_path)
            item.setToolTip(relative_path)

            if relative_path in pending_set:
                self.pending_list.addItem(item)
            else:
                self.available_list.addItem(item)

        self._update_counts()
        self._update_buttons()

    def _update_counts(self) -> None:
        self.available_count.setText(str(self.available_list.count()))
        self.pending_count.setText(str(self.pending_list.count()))

    def _update_buttons(self) -> None:
        self.add_button.setEnabled(bool(self.available_list.selectedItems()))
        self.remove_button.setEnabled(bool(self.pending_list.selectedItems()))

    @property
    def pending_files(self) -> list[InventoryEntry]:
        """Return the current session selection in insertion order."""
        return [
            self._entries[path]
            for path in self._pending_paths
            if path in self._entries
        ]
