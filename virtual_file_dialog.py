from __future__ import annotations

from PyQt6 import QtCore, QtWidgets

from year_planner_storage import VirtualFileRecord, new_virtual_file_record


VIRTUAL_METADATA_FIELDS = (
    ("title", "Title"),
    ("duration", "Duración estimada (HH:MM:SS)"),
    ("album", "Album"),
    ("artist", "Artist"),
    ("track", "Track"),
    ("release_date", "Release date"),
    ("disk", "Disk / Season"),
    ("genre", "Genre"),
    ("real_ctime", "Real Created"),
    ("real_mtime", "Real Modified"),
    ("after_of_episode", "After of..."),
    ("overwrite_1_times", "Overwrite 1"),
    ("overwrite_2_times", "Overwrite 2"),
    ("overwrite_anachronic_times", "Anachronic overwrite"),
    ("overwrite_3_times", "Overwrite 3"),
    ("free_listener_times", "Free listener times"),
)


class VirtualFileDialog(QtWidgets.QDialog):
    """Collect the expected filename, destination folder and future metadata."""

    def __init__(
        self,
        year: str,
        relative_folder: str = "",
        last_filename_base: str = "",
        parent=None,
    ):
        super().__init__(parent)
        self.year = str(year)
        self.last_filename_base = str(last_filename_base or "").strip()
        self._record: VirtualFileRecord | None = None
        self._metadata_edits: dict[str, QtWidgets.QLineEdit] = {}

        self.setWindowTitle("Crear archivo ficticio")
        self.setMinimumWidth(760)
        self.resize(820, 590)

        root = QtWidgets.QVBoxLayout(self)
        root.setContentsMargins(14, 14, 14, 14)
        root.setSpacing(10)

        description = QtWidgets.QLabel(
            "Define el nombre exacto que tendrá el video cuando llegue. "
            "Los metadatos se conservarán para aplicarlos al archivo real."
        )
        description.setWordWrap(True)
        root.addWidget(description)

        identity_group = QtWidgets.QGroupBox("Identificación")
        identity_form = QtWidgets.QFormLayout(identity_group)
        identity_form.setLabelAlignment(QtCore.Qt.AlignmentFlag.AlignRight)

        self.filename_edit = QtWidgets.QLineEdit()
        self.filename_edit.setPlaceholderText("Ejemplo: Episode 01.mp4")
        self.filename_edit.setClearButtonEnabled(True)

        filename_row = QtWidgets.QHBoxLayout()
        filename_row.setSpacing(6)
        filename_row.addWidget(self.filename_edit, 1)

        self.use_last_file_button = QtWidgets.QPushButton(
            "Usar último como base"
        )
        self.use_last_file_button.setEnabled(bool(self.last_filename_base))
        self.use_last_file_button.setToolTip(
            "Usar el nombre sin extensión del último video de la carpeta relativa activa."
        )
        self.use_last_file_button.clicked.connect(
            self._use_last_filename_as_base
        )
        filename_row.addWidget(self.use_last_file_button)

        self.add_date_button = QtWidgets.QPushButton("Añadir fecha")
        self.add_date_button.setToolTip(
            "Elegir una fecha en el calendario y añadirla como yyyy-mm-dd."
        )
        self.add_date_button.clicked.connect(
            self._select_date_and_append
        )
        filename_row.addWidget(self.add_date_button)

        identity_form.addRow("Nombre de archivo *:", filename_row)

        self.folder_edit = QtWidgets.QLineEdit(relative_folder)
        self.folder_edit.setPlaceholderText(
            "Vacío = carpeta master; admite rutas relativas"
        )
        self.folder_edit.setClearButtonEnabled(True)
        self.folder_edit.setToolTip(
            "Ruta relativa a la carpeta master donde se espera recibir el video."
        )
        identity_form.addRow("Carpeta relativa:", self.folder_edit)
        root.addWidget(identity_group)

        metadata_group = QtWidgets.QGroupBox("Metadatos previstos")
        metadata_grid = QtWidgets.QGridLayout(metadata_group)
        metadata_grid.setColumnStretch(1, 1)
        metadata_grid.setColumnStretch(3, 1)
        metadata_grid.setHorizontalSpacing(12)
        metadata_grid.setVerticalSpacing(8)

        for index, (key, label) in enumerate(VIRTUAL_METADATA_FIELDS):
            row = index // 2
            pair_column = (index % 2) * 2
            edit = QtWidgets.QLineEdit()
            edit.setClearButtonEnabled(True)
            edit.setPlaceholderText(label)
            if key == "free_listener_times":
                edit.setPlaceholderText("Separar hasta tres valores con /")
            elif key.startswith("overwrite_") or key == "overwrite_anachronic_times":
                edit.setPlaceholderText("Rango horario")
            self._metadata_edits[key] = edit
            metadata_grid.addWidget(
                QtWidgets.QLabel(f"{label}:"),
                row,
                pair_column,
            )
            metadata_grid.addWidget(edit, row, pair_column + 1)

        root.addWidget(metadata_group, 1)

        note = QtWidgets.QLabel(
            "El archivo ficticio no crea ningún video ni modifica archivos existentes."
        )
        note.setWordWrap(True)
        note.setStyleSheet("color: #999999;")
        root.addWidget(note)

        buttons = QtWidgets.QDialogButtonBox(
            QtWidgets.QDialogButtonBox.StandardButton.Save
            | QtWidgets.QDialogButtonBox.StandardButton.Cancel
        )
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        root.addWidget(buttons)

        self.filename_edit.setFocus()

    def _use_last_filename_as_base(self) -> None:
        """Copy the final real video's filename stem from the active folder."""
        if not self.last_filename_base:
            return
        self.filename_edit.setText(self.last_filename_base)
        self.filename_edit.setFocus()
        self.filename_edit.setCursorPosition(len(self.last_filename_base))

    def _select_date_and_append(self) -> None:
        """Open a calendar picker and append its selected date to the filename."""
        if not self.filename_edit.text().strip():
            QtWidgets.QMessageBox.warning(
                self,
                "Añadir fecha",
                "El nombre de archivo es obligatorio. Escribe un nombre antes de añadir la fecha.",
            )
            self.filename_edit.setFocus()
            return

        picker = QtWidgets.QDialog(self)
        picker.setWindowTitle("Seleccionar fecha")
        picker.setModal(True)
        layout = QtWidgets.QVBoxLayout(picker)

        calendar = QtWidgets.QCalendarWidget(picker)
        calendar.setGridVisible(True)
        calendar.setSelectedDate(QtCore.QDate.currentDate())
        calendar.activated.connect(picker.accept)
        layout.addWidget(calendar)

        buttons = QtWidgets.QDialogButtonBox(
            QtWidgets.QDialogButtonBox.StandardButton.Ok
            | QtWidgets.QDialogButtonBox.StandardButton.Cancel
        )
        today_button = buttons.addButton(
            "Hoy",
            QtWidgets.QDialogButtonBox.ButtonRole.ActionRole,
        )
        today_button.clicked.connect(
            lambda: calendar.setSelectedDate(QtCore.QDate.currentDate())
        )
        buttons.accepted.connect(picker.accept)
        buttons.rejected.connect(picker.reject)
        layout.addWidget(buttons)

        if picker.exec() != QtWidgets.QDialog.DialogCode.Accepted:
            return

        self._append_date_to_filename(calendar.selectedDate())

    def _append_date_to_filename(self, selected_date: QtCore.QDate) -> None:
        """Append the selected ISO date and ensure a single .mp4 suffix."""
        if not selected_date.isValid():
            return

        filename = self.filename_edit.text().strip()
        if not filename:
            QtWidgets.QMessageBox.warning(
                self,
                "Añadir fecha",
                "El nombre de archivo es obligatorio.",
            )
            self.filename_edit.setFocus()
            return

        if filename.casefold().endswith(".mp4"):
            stem, extension = filename[:-4].rstrip(), filename[-4:]
        else:
            stem, extension = filename.rstrip(), ".mp4"

        selected_text = selected_date.toString("yyyy-MM-dd")
        if not stem.endswith(selected_text):
            stem = f"{stem} {selected_text}".strip()

        final_name = f"{stem}{extension}"
        self.filename_edit.setText(final_name)
        self.filename_edit.setFocus()
        self.filename_edit.setCursorPosition(len(final_name))

    def virtual_file_record(self) -> VirtualFileRecord:
        if self._record is None:
            raise RuntimeError("El diálogo todavía no tiene un registro válido.")
        return dict(self._record)

    def accept(self) -> None:
        if not self.filename_edit.text().strip():
            QtWidgets.QMessageBox.warning(
                self,
                "Archivo ficticio inválido",
                "El nombre de archivo es obligatorio.",
            )
            self.filename_edit.setFocus()
            return

        metadata = {
            key: edit.text().strip()
            for key, edit in self._metadata_edits.items()
            if edit.text().strip()
        }

        try:
            self._record = new_virtual_file_record(
                self.year,
                self.filename_edit.text(),
                self.folder_edit.text(),
                metadata,
            )
        except (TypeError, ValueError) as error:
            QtWidgets.QMessageBox.warning(
                self,
                "Archivo ficticio inválido",
                str(error),
            )
            return

        super().accept()
