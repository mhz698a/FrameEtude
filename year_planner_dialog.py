from __future__ import annotations

import os
import tempfile
from pathlib import Path

from PyQt6 import QtCore, QtGui, QtWidgets

try:
    from mutagen.mp4 import MP4
except Exception:
    MP4 = None

from duration_async_lib import DurationFetchJob, DurationFetchThread
from year_planner_inventory import InventoryEntry, scan_year_inventory
from year_planner_storage import (
    load_year_plan,
    load_virtual_files,
    reconcile_virtual_file_records,
    save_virtual_files,
    save_year_plan,
    virtual_plan_path,
)
from year_planner_metadata import (
    VirtualFileMetadataApplyThread,
    YearPlannerMetadataSyncThread,
)


PATH_ROLE = QtCore.Qt.ItemDataRole.UserRole.value
KIND_ROLE = PATH_ROLE + 1
DATE_ROLE = PATH_ROLE + 2
AVAILABLE_FILES_MIME = "application/x-frameetude-planner-available-files"
TEXT_EXPORT_FORMAT_MARKER = "FORMATO: FRAMEETUDE_YEAR_PLAN_V1"
TEXT_EXPORT_RANGES_HEADER = "RANGOS DE TIEMPO (edición manual)"
TEXT_EXPORT_VIDEOS_HEADER = "VIDEOS PROGRAMADOS (generado automáticamente)"


class PlannerTitleFetchThread(QtCore.QThread):
    """Read MP4 TITLE tags without blocking the planner interface."""

    title_ready = QtCore.pyqtSignal(str, str)

    def __init__(self, jobs: list[tuple[str, str]], parent=None):
        super().__init__(parent)
        self.jobs = list(jobs)

    def run(self) -> None:
        if MP4 is None:
            for relative_path, _path in self.jobs:
                if self.isInterruptionRequested():
                    break
                self.title_ready.emit(relative_path, "")
            return

        for relative_path, path in self.jobs:
            if self.isInterruptionRequested():
                break

            title = ""
            try:
                tags = MP4(path)
                value = (tags.tags or {}).get("©nam", "")
                if isinstance(value, (list, tuple)):
                    value = value[0] if value else ""
                if isinstance(value, bytes):
                    title = value.decode("utf-8", "replace").strip()
                else:
                    title = str(value or "").replace("\r", " ").replace("\n", " ").strip()
            except Exception:
                title = ""

            self.title_ready.emit(relative_path, title)


class PlannerAvailableListWidget(QtWidgets.QListWidget):
    """Drag source that exports planner paths without deleting list rows."""

    def startDrag(self, supportedActions) -> None:
        paths = [
            str(item.data(PATH_ROLE))
            for item in self.selectedItems()
            if item.data(PATH_ROLE)
        ]
        if not paths:
            return

        mime_data = QtCore.QMimeData()
        mime_data.setData(
            AVAILABLE_FILES_MIME,
            QtCore.QByteArray("\n".join(paths).encode("utf-8")),
        )
        drag = QtGui.QDrag(self)
        drag.setMimeData(mime_data)
        drag.exec(
            QtCore.Qt.DropAction.MoveAction,
            QtCore.Qt.DropAction.MoveAction,
        )


class _CleanDropDelegate(QtWidgets.QStyledItemDelegate):
    """Evita marcos/indicadores extraños del estilo y mantiene altura uniforme."""

    ROW_HEIGHT = 22

    def sizeHint(
        self,
        option: QtWidgets.QStyleOptionViewItem,
        index: QtCore.QModelIndex,
    ) -> QtCore.QSize:
        size = super().sizeHint(option, index)
        size.setHeight(self.ROW_HEIGHT)
        return size

    def paint(
        self,
        painter: QtGui.QPainter,
        option: QtWidgets.QStyleOptionViewItem,
        index: QtCore.QModelIndex,
    ) -> None:
        opt = QtWidgets.QStyleOptionViewItem(option)
        # Evita que el foco dibuje un contorno superpuesto sobre la selección.
        opt.state &= ~QtWidgets.QStyle.StateFlag.State_HasFocus
        super().paint(painter, opt, index)


class PlannerTreeWidget(QtWidgets.QTreeWidget):
    """Tree widget that delegates planner drops and scrolls while dragging."""

    drop_requested = QtCore.pyqtSignal(object, str, object, int)
    available_drop_requested = QtCore.pyqtSignal(object, str, object, int)

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self._drop_indicator_rect: QtCore.QRect | None = None
        self._drop_indicator_is_line = False
        self._last_drag_pos = QtCore.QPoint()
        self._auto_scroll_direction = 0
        self._auto_scroll_step = 1
        self._auto_scroll_timer = QtCore.QTimer(self)
        self._auto_scroll_timer.setInterval(60)
        self._auto_scroll_timer.timeout.connect(self._auto_scroll_tick)
        self.setDropIndicatorShown(False)
        self.setItemDelegate(_CleanDropDelegate(self))

    def startDrag(self, supportedActions) -> None:
        """Avoid Qt's automatic source removal after the planner moves rows."""
        indexes = self.selectedIndexes()
        if not indexes:
            return

        mime_data = self.model().mimeData(indexes)
        if mime_data is None:
            return

        drag = QtGui.QDrag(self)
        drag.setMimeData(mime_data)
        drag.exec(
            QtCore.Qt.DropAction.MoveAction,
            QtCore.Qt.DropAction.MoveAction,
        )

    def _supports_planner_drag(self, event) -> bool:
        mime_data = event.mimeData()
        return (
            event.source() is self
            or mime_data.hasFormat(AVAILABLE_FILES_MIME)
        )

    def dragEnterEvent(self, event) -> None:
        if not self._supports_planner_drag(event):
            event.ignore()
            return
        event.setDropAction(QtCore.Qt.DropAction.MoveAction)
        event.accept()

    def _update_auto_scroll(self, pos: QtCore.QPoint) -> None:
        viewport_height = self.viewport().height()
        # Activate only near the edges. Speed grows quadratically as the
        # pointer moves closer to the edge, avoiding sudden multi-row jumps.
        edge_margin = min(40, max(24, viewport_height // 12))
        y = pos.y()
        direction = 0
        progress = 0.0

        if y <= edge_margin:
            direction = -1
            progress = min(1.0, max(0.0, (edge_margin - y) / edge_margin))
        elif y >= viewport_height - edge_margin:
            direction = 1
            progress = min(
                1.0,
                max(0.0, (y - (viewport_height - edge_margin)) / edge_margin),
            )

        self._auto_scroll_direction = direction
        self._auto_scroll_step = 1 + round(5 * progress * progress)

        if direction and not self._auto_scroll_timer.isActive():
            self._auto_scroll_timer.start()
        elif not direction:
            self._auto_scroll_timer.stop()

    def _auto_scroll_tick(self) -> None:
        if not self._auto_scroll_direction:
            self._auto_scroll_timer.stop()
            return

        scrollbar = self.verticalScrollBar()
        previous = scrollbar.value()
        scrollbar.setValue(
            previous + self._auto_scroll_direction * self._auto_scroll_step
        )
        if scrollbar.value() == previous:
            self._auto_scroll_timer.stop()
            return

        self._update_drop_indicator(self._last_drag_pos)

    def _update_drop_indicator(self, pos: QtCore.QPoint) -> bool:
        item = self.itemAt(pos)
        if item is None:
            top_count = self.topLevelItemCount()
            if not top_count:
                self._drop_indicator_rect = None
                self.viewport().update()
                return False

            first_group = self.topLevelItem(0)
            last_group = self.topLevelItem(top_count - 1)
            group = (
                first_group
                if pos.y() < self.visualItemRect(first_group).center().y()
                else last_group
            )
            self._drop_indicator_rect = self.visualItemRect(group)
            self._drop_indicator_is_line = False
            self.viewport().update()
            return True

        kind = str(item.data(0, KIND_ROLE) or "")
        rect = self.visualItemRect(item)

        if kind in {"pending_group", "day_group"}:
            self._drop_indicator_rect = rect
            self._drop_indicator_is_line = False
        else:
            parent = item.parent()
            if parent is None:
                self._drop_indicator_rect = None
                self.viewport().update()
                return False
            y = rect.top() if pos.y() < rect.center().y() else rect.bottom()
            self._drop_indicator_rect = QtCore.QRect(
                rect.left(), y, rect.width(), 2
            )
            self._drop_indicator_is_line = True

        self.viewport().update()
        return True

    def dragMoveEvent(self, event) -> None:
        if not self._supports_planner_drag(event):
            event.ignore()
            return

        pos = event.position().toPoint()
        self._last_drag_pos = pos
        self._update_auto_scroll(pos)
        self._update_drop_indicator(pos)
        event.setDropAction(QtCore.Qt.DropAction.MoveAction)
        event.accept()

    def dragLeaveEvent(self, event) -> None:
        self._auto_scroll_timer.stop()
        self._auto_scroll_direction = 0
        self._drop_indicator_rect = None
        self.viewport().update()
        super().dragLeaveEvent(event)

    def paintEvent(self, event) -> None:
        super().paintEvent(event)
        if self._drop_indicator_rect is None:
            return

        painter = QtGui.QPainter(self.viewport())
        painter.setRenderHint(QtGui.QPainter.RenderHint.Antialiasing, False)
        painter.setPen(QtGui.QPen(QtGui.QColor("#4da3ff"), 2))

        if self._drop_indicator_is_line:
            rect = self._drop_indicator_rect
            painter.drawLine(rect.left(), rect.top(), rect.right(), rect.top())
        else:
            painter.drawRect(self._drop_indicator_rect.adjusted(1, 1, -1, -1))
        painter.end()

    def _drop_destination(
        self,
        pos: QtCore.QPoint,
    ) -> tuple[str, str | None, int] | None:
        target_item = self.itemAt(pos)
        if target_item is None:
            count = self.topLevelItemCount()
            if not count:
                return None
            target_group = (
                self.topLevelItem(0)
                if pos.y() < self.visualItemRect(self.topLevelItem(0)).center().y()
                else self.topLevelItem(count - 1)
            )
            insert_index = target_group.childCount()
        else:
            target_kind = str(target_item.data(0, KIND_ROLE) or "")
            if target_kind in {"pending_group", "day_group"}:
                target_group = target_item
                insert_index = target_group.childCount()
            else:
                target_group = target_item.parent()
                if target_group is None:
                    return None
                target_index = target_group.indexOfChild(target_item)
                rect = self.visualItemRect(target_item)
                insert_index = (
                    target_index
                    if pos.y() < rect.center().y()
                    else target_index + 1
                )

        group_kind = str(target_group.data(0, KIND_ROLE) or "")
        if group_kind == "pending_group":
            return "pending", None, insert_index
        if group_kind == "day_group":
            target_day = str(target_group.data(0, DATE_ROLE) or "")
            if target_day:
                return "scheduled", target_day, insert_index
        return None

    def dropEvent(self, event) -> None:
        self._auto_scroll_timer.stop()
        self._auto_scroll_direction = 0
        self._drop_indicator_rect = None
        self.viewport().update()

        if not self._supports_planner_drag(event):
            event.ignore()
            return

        destination = self._drop_destination(event.position().toPoint())
        if destination is None:
            event.ignore()
            return

        target_kind, target_day, insert_index = destination
        mime_data = event.mimeData()
        if mime_data.hasFormat(AVAILABLE_FILES_MIME):
            try:
                payload = bytes(mime_data.data(AVAILABLE_FILES_MIME))
                paths = [
                    line.strip()
                    for line in payload.decode("utf-8").splitlines()
                    if line.strip()
                ]
            except (UnicodeDecodeError, ValueError):
                event.ignore()
                return
            if not paths:
                event.ignore()
                return
            self.available_drop_requested.emit(
                paths,
                target_kind,
                target_day,
                insert_index,
            )
        else:
            selected_paths = []
            for item in self.selectedItems():
                kind = item.data(0, KIND_ROLE)
                relative_path = item.data(0, PATH_ROLE)
                if kind in {"pending", "scheduled"} and relative_path:
                    selected_paths.append(str(relative_path))
            if not selected_paths:
                event.ignore()
                return
            self.drop_requested.emit(
                selected_paths,
                target_kind,
                target_day,
                insert_index,
            )

        event.setDropAction(QtCore.Qt.DropAction.MoveAction)
        event.accept()


class PlannerDateDialog(QtWidgets.QDialog):
    """Calendar dialog with explicit month and year selectors."""

    def __init__(
        self,
        selected_date: QtCore.QDate,
        parent=None,
        accept_on_activate: bool = True,
    ):
        super().__init__(parent)
        self.setWindowTitle("Seleccionar fecha")
        self.setModal(True)
        self.setMinimumWidth(380)

        layout = QtWidgets.QVBoxLayout(self)
        page_row = QtWidgets.QHBoxLayout()
        page_row.addWidget(QtWidgets.QLabel("Mes:"))

        self.month_combo = QtWidgets.QComboBox()
        locale = QtCore.QLocale()
        for month in range(1, 13):
            self.month_combo.addItem(
                locale.monthName(month, QtCore.QLocale.FormatType.LongFormat),
                month,
            )
        page_row.addWidget(self.month_combo, 1)

        page_row.addWidget(QtWidgets.QLabel("Año:"))
        self.year_spin = QtWidgets.QSpinBox()
        self.year_spin.setRange(1, 9999)
        page_row.addWidget(self.year_spin)
        layout.addLayout(page_row)

        self.calendar = QtWidgets.QCalendarWidget()
        self.calendar.setGridVisible(True)
        self.calendar.setSelectedDate(
            selected_date if selected_date.isValid() else QtCore.QDate.currentDate()
        )
        initial = self.calendar.selectedDate()
        self.calendar.setCurrentPage(initial.year(), initial.month())
        self.calendar.currentPageChanged.connect(self._sync_page_selectors)
        if accept_on_activate:
            self.calendar.activated.connect(lambda _date: self.accept())
        layout.addWidget(self.calendar)

        self.month_combo.currentIndexChanged.connect(self._update_calendar_page)
        self.year_spin.valueChanged.connect(self._update_calendar_page)
        self._sync_page_selectors(
            self.calendar.yearShown(),
            self.calendar.monthShown(),
        )

        buttons = QtWidgets.QDialogButtonBox(
            QtWidgets.QDialogButtonBox.StandardButton.Ok
            | QtWidgets.QDialogButtonBox.StandardButton.Cancel
        )
        today_button = buttons.addButton(
            "Hoy",
            QtWidgets.QDialogButtonBox.ButtonRole.ActionRole,
        )
        today_button.clicked.connect(self._select_today)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

    def _sync_page_selectors(self, year: int, month: int) -> None:
        month_blocked = self.month_combo.blockSignals(True)
        year_blocked = self.year_spin.blockSignals(True)
        month_index = self.month_combo.findData(month)
        if month_index >= 0:
            self.month_combo.setCurrentIndex(month_index)
        self.year_spin.setValue(year)
        self.month_combo.blockSignals(month_blocked)
        self.year_spin.blockSignals(year_blocked)

    def _update_calendar_page(self, *_args) -> None:
        month = self.month_combo.currentData()
        if month is not None:
            self.calendar.setCurrentPage(
                self.year_spin.value(),
                int(month),
            )

    def _select_today(self) -> None:
        today = QtCore.QDate.currentDate()
        self.calendar.setSelectedDate(today)
        self.calendar.setCurrentPage(today.year(), today.month())


class PlannerDateRegenerationDialog(PlannerDateDialog):
    """Choose the base date and optional weekday or holiday exclusions."""

    WEEKDAYS = (
        (1, "Lunes"),
        (2, "Martes"),
        (3, "Miércoles"),
        (4, "Jueves"),
        (5, "Viernes"),
        (6, "Sábado"),
        (7, "Domingo"),
    )

    def __init__(self, selected_date: QtCore.QDate, parent=None):
        super().__init__(
            selected_date,
            parent,
            accept_on_activate=False,
        )
        self.setWindowTitle("Regenerar fecha base")
        self.setMinimumWidth(460)

        exclusions = QtWidgets.QGroupBox(
            "Omitir días de la semana y fechas personalizadas"
        )
        exclusions_layout = QtWidgets.QVBoxLayout(exclusions)

        weekdays_group = QtWidgets.QGroupBox(
            "Días de la semana que se omitirán"
        )
        weekdays_layout = QtWidgets.QGridLayout(weekdays_group)
        self.weekday_checks: dict[int, QtWidgets.QCheckBox] = {}
        for index, (weekday, label) in enumerate(self.WEEKDAYS):
            check = QtWidgets.QCheckBox(label)
            self.weekday_checks[weekday] = check
            weekdays_layout.addWidget(check, index // 4, index % 4)
        exclusions_layout.addWidget(weekdays_group)

        custom_dates_group = QtWidgets.QGroupBox(
            "Fechas personales o festivos que se omitirán"
        )
        custom_layout = QtWidgets.QVBoxLayout(custom_dates_group)
        self.custom_dates_list = QtWidgets.QListWidget()
        self.custom_dates_list.setSelectionMode(
            QtWidgets.QAbstractItemView.SelectionMode.ExtendedSelection
        )
        self.custom_dates_list.setMaximumHeight(92)
        custom_layout.addWidget(self.custom_dates_list)

        custom_buttons = QtWidgets.QHBoxLayout()
        add_date_button = QtWidgets.QPushButton("Añadir fecha...")
        add_date_button.clicked.connect(self._add_custom_date)
        custom_buttons.addWidget(add_date_button)
        remove_date_button = QtWidgets.QPushButton("Quitar fecha")
        remove_date_button.clicked.connect(self._remove_custom_dates)
        custom_buttons.addWidget(remove_date_button)
        custom_layout.addLayout(custom_buttons)
        exclusions_layout.addWidget(custom_dates_group)

        self.layout().insertWidget(2, exclusions)

    def _add_custom_date(self) -> None:
        dialog = PlannerDateDialog(self.calendar.selectedDate(), self)
        dialog.setWindowTitle("Seleccionar fecha festiva")
        if dialog.exec() != QtWidgets.QDialog.DialogCode.Accepted:
            return

        date = dialog.calendar.selectedDate()
        if not date.isValid():
            return

        iso_date = date.toString("yyyy-MM-dd")
        for index in range(self.custom_dates_list.count()):
            if self.custom_dates_list.item(index).data(
                QtCore.Qt.ItemDataRole.UserRole
            ) == iso_date:
                return

        item = QtWidgets.QListWidgetItem(
            date.toString("dddd, d MMM yyyy")
        )
        item.setData(QtCore.Qt.ItemDataRole.UserRole, iso_date)
        self.custom_dates_list.addItem(item)

        ordered = sorted(
            (
                self.custom_dates_list.takeItem(0)
                for _ in range(self.custom_dates_list.count())
            ),
            key=lambda entry: str(
                entry.data(QtCore.Qt.ItemDataRole.UserRole)
            ),
        )
        for ordered_item in ordered:
            self.custom_dates_list.addItem(ordered_item)

    def _remove_custom_dates(self) -> None:
        for item in self.custom_dates_list.selectedItems():
            self.custom_dates_list.takeItem(
                self.custom_dates_list.row(item)
            )

    def exclusion_settings(self) -> tuple[set[int], set[str]]:
        """Return both exclusion sets; they are applied simultaneously."""
        weekdays = {
            day
            for day, check in self.weekday_checks.items()
            if check.isChecked()
        }
        custom_dates = {
            str(
                self.custom_dates_list.item(index).data(
                    QtCore.Qt.ItemDataRole.UserRole
                )
            )
            for index in range(self.custom_dates_list.count())
        }
        return weekdays, custom_dates


class YearPlannerDialog(QtWidgets.QDialog):
    """Annual planner with Markdown persistence, date assignment and ordering."""

    def __init__(self, year: str, parent=None):
        super().__init__(parent)
        self.year = str(year)
        self.master_path = ""
        self._entries: dict[str, InventoryEntry] = {}
        self._title_cache: dict[str, str] = {}
        self._title_requested: set[str] = set()
        self._title_fetch_thread: PlannerTitleFetchThread | None = None
        self._available_items: dict[str, QtWidgets.QListWidgetItem] = {}
        self._plan_items: dict[str, QtWidgets.QTreeWidgetItem] = {}
        self._virtual_records: dict[str, dict[str, object]] = {}
        self._virtual_plan_paths: set[str] = set()
        self._pending_paths: list[str] = []
        self._scheduled_paths: dict[str, list[str]] = {}
        self._metadata_sync_pending = False
        self._metadata_sync_progress_dialog = None
        self._metadata_sync_loop = None
        self._metadata_sync_result = None
        self._virtual_metadata_apply_thread: VirtualFileMetadataApplyThread | None = None
        self._virtual_metadata_progress_dialog = None
        self._missing_paths: set[str] = set()
        self._plan_load_error = ""
        self._markdown_path = ""
        self._text_plan_path: Path | None = None
        self._dirty = False
        numeric_year = int(self.year)
        today = QtCore.QDate.currentDate()
        self._selected_date = (
            today
            if today.year() == numeric_year
            else QtCore.QDate(numeric_year, 1, 1)
        )
        self._duration_cache: dict[str, str] = {}
        self._duration_requested: set[str] = set()
        self._duration_path_to_relative: dict[str, str] = {}
        self._duration_threads: list[DurationFetchThread] = []

        self.setWindowTitle(f"Planeador anual — {self.year}")
        self.resize(1180, 700)
        self.setMinimumSize(920, 560)
        self.setModal(True)
        self.setStyleSheet("""
            QDialog { background: #202020; color: #e6e6e6; }
            QLabel { color: #e6e6e6; }
            QListWidget, QTreeWidget {
                background: #171717;
                color: #e6e6e6;
                border: 1px solid #444444;
                border-radius: 4px;
                padding: 4px;
            }
            QListWidget::item {
                padding: 5px 6px;
            }
            QTreeWidget::item {
                padding: 0px 6px;
            }
            QListWidget::item:selected, QTreeWidget::item:selected {
                background: #245a91;
                color: #ffffff;
            }
            QTreeWidget::branch { background: #171717; }
            QPushButton, QDateEdit {
                background: #383838;
                color: #eeeeee;
                border: 1px solid #505050;
                border-radius: 4px;
                padding: 7px 10px;
                min-height: 18px;
            }
            QDateEdit { min-width: 120px; }
            QPushButton:hover { background: #4a4a4a; }
            QPushButton:disabled { color: #777777; background: #292929; }
            QCalendarWidget QWidget {
                background: #242424;
                color: #eeeeee;
            }
            QCalendarWidget QToolButton {
                color: #eeeeee;
                background: #383838;
            }
            QCalendarWidget QSpinBox {
                color: #eeeeee;
                background: #383838;
            }
            QListWidget::item:selected, QTreeWidget::item:selected {
                background: #245a91;
                color: #ffffff;
            }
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

        columns = QtWidgets.QHBoxLayout()
        columns.setSpacing(10)

        available_column = QtWidgets.QVBoxLayout()
        available_header = QtWidgets.QHBoxLayout()
        available_header.addWidget(QtWidgets.QLabel("Archivos disponibles"))
        available_header.addStretch(1)
        self.available_count = QtWidgets.QLabel("0")
        available_header.addWidget(self.available_count)
        self.copy_available_button = QtWidgets.QPushButton("Copiar lista")
        self.copy_available_button.clicked.connect(self.copy_available_list)
        available_header.addWidget(self.copy_available_button)
        available_column.addLayout(available_header)

        self.available_list = PlannerAvailableListWidget()
        self.available_list.setDragEnabled(True)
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
        middle_column.addStretch(1)

        plan_column = QtWidgets.QVBoxLayout()
        plan_header = QtWidgets.QHBoxLayout()
        plan_header.addWidget(QtWidgets.QLabel("Plan de visualización"))
        plan_header.addStretch(1)
        self.plan_summary_label = QtWidgets.QLabel("0 programados · 0 pendientes")
        plan_header.addWidget(self.plan_summary_label)
        self.copy_plan_button = QtWidgets.QPushButton("Copiar plan")
        self.copy_plan_button.clicked.connect(self.copy_plan_view)
        plan_header.addWidget(self.copy_plan_button)

        self.export_plan_button = QtWidgets.QPushButton("Exportar TXT")
        self.export_plan_menu = QtWidgets.QMenu(self.export_plan_button)
        copy_export_action = self.export_plan_menu.addAction(
            "Copiar texto plano"
        )
        copy_export_action.triggered.connect(self.copy_text_plan)
        save_export_action = self.export_plan_menu.addAction(
            "Guardar archivo TXT..."
        )
        save_export_action.triggered.connect(self.save_text_plan)
        self.export_plan_button.setMenu(self.export_plan_menu)
        plan_header.addWidget(self.export_plan_button)

        self.reapply_virtual_metadata_button = QtWidgets.QPushButton(
            "Restaurar metadatos"
        )
        self.reapply_virtual_metadata_button.setToolTip(
            "Volver a aplicar al video real los metadatos no vacíos guardados "
            "en su ficha ficticia de The_Year, sin modificar fechas ni orden."
        )
        self.reapply_virtual_metadata_button.clicked.connect(
            self.reapply_reserved_metadata
        )
        self.reapply_virtual_metadata_button.setEnabled(False)
        plan_header.addWidget(self.reapply_virtual_metadata_button)
        plan_column.addLayout(plan_header)

        self.plan_tree = PlannerTreeWidget()
        self.plan_tree.setHeaderHidden(True)
        self.plan_tree.setSelectionMode(
            QtWidgets.QAbstractItemView.SelectionMode.ExtendedSelection
        )
        self.plan_tree.setSelectionBehavior(
            QtWidgets.QAbstractItemView.SelectionBehavior.SelectRows
        )
        self.plan_tree.setUniformRowHeights(True)
        self.plan_tree.setVerticalScrollMode(
            QtWidgets.QAbstractItemView.ScrollMode.ScrollPerPixel
        )
        self.plan_tree.setDragEnabled(True)
        self.plan_tree.setAcceptDrops(True)
        self.plan_tree.viewport().setAcceptDrops(True)
        # self.plan_tree.setDropIndicatorShown(True)
        self.plan_tree.setDragDropMode(
            QtWidgets.QAbstractItemView.DragDropMode.DragDrop
        )
        self.plan_tree.setDefaultDropAction(
            QtCore.Qt.DropAction.MoveAction
        )
        self.plan_tree.setDragDropOverwriteMode(False)
        self.plan_tree.setAutoExpandDelay(700)
        self.plan_tree.drop_requested.connect(self._handle_plan_drop)
        self.plan_tree.available_drop_requested.connect(
            self._handle_available_drop
        )
        self.plan_tree.itemSelectionChanged.connect(self._update_buttons)
        plan_column.addWidget(self.plan_tree, 1)

        date_row = QtWidgets.QHBoxLayout()
        date_row.addWidget(QtWidgets.QLabel("Asignar al día:"))
        self.selected_date_label = QtWidgets.QLabel(
            self._selected_date.toString("dd MMM yyyy")
        )
        self.selected_date_label.setMinimumWidth(110)
        date_row.addWidget(self.selected_date_label)
        self.assignment_date_status = QtWidgets.QLabel()
        self.assignment_date_status.setMinimumWidth(170)
        self.assignment_date_status.setStyleSheet("color: #aaaaaa;")
        date_row.addWidget(self.assignment_date_status)
        self.previous_day_button = QtWidgets.QPushButton("◀")
        self.previous_day_button.setFixedWidth(32)
        self.previous_day_button.setToolTip("Retroceder un día")
        self.previous_day_button.clicked.connect(
            lambda: self._shift_assignment_date(-1)
        )
        date_row.addWidget(self.previous_day_button)
        self.date_picker_button = QtWidgets.QPushButton("Elegir fecha...")
        self.date_picker_button.clicked.connect(self._select_assignment_date)
        date_row.addWidget(self.date_picker_button)
        self.next_day_button = QtWidgets.QPushButton("▶")
        self.next_day_button.setFixedWidth(32)
        self.next_day_button.setToolTip("Avanzar un día")
        self.next_day_button.clicked.connect(
            lambda: self._shift_assignment_date(1)
        )
        date_row.addWidget(self.next_day_button)
        date_row.addStretch(1)
        plan_column.addLayout(date_row)

        self.assign_button = QtWidgets.QPushButton("Asignar seleccionados →")
        self.assign_button.clicked.connect(self.assign_selected_to_date)
        plan_column.addWidget(self.assign_button)

        self.regenerate_base_date_button = QtWidgets.QPushButton(
            "Regenerar fecha base"
        )
        self.regenerate_base_date_button.clicked.connect(
            self.regenerate_base_date
        )
        plan_column.addWidget(self.regenerate_base_date_button)

        order_row = QtWidgets.QHBoxLayout()
        self.move_up_button = QtWidgets.QPushButton("↑ Subir")
        self.move_up_button.clicked.connect(lambda: self.move_selected(-1))
        order_row.addWidget(self.move_up_button)
        self.move_down_button = QtWidgets.QPushButton("↓ Bajar")
        self.move_down_button.clicked.connect(lambda: self.move_selected(1))
        order_row.addWidget(self.move_down_button)
        self.unassign_button = QtWidgets.QPushButton("Volver a pendientes")
        self.unassign_button.clicked.connect(self.unassign_selected)
        order_row.addWidget(self.unassign_button)
        plan_column.addLayout(order_row)

        self.remove_button = QtWidgets.QPushButton("Retirar del plan")
        self.remove_button.clicked.connect(self.remove_selected_from_plan)
        plan_column.addWidget(self.remove_button)

        columns.addLayout(available_column, 100)
        columns.addLayout(middle_column)
        columns.addLayout(plan_column, 135)
        root.addLayout(columns, 1)

        self.status_label = QtWidgets.QLabel(
            "El plan se guarda en The_Year_{year}.md dentro de la carpeta wroad."
        )
        self.status_label.setWordWrap(True)
        self.status_label.setStyleSheet("color: #aaaaaa;")
        root.addWidget(self.status_label)

        footer = QtWidgets.QHBoxLayout()
        footer.addStretch(1)
        self.save_button = QtWidgets.QPushButton("Guardar plan")
        self.save_button.clicked.connect(self.save_plan)
        footer.addWidget(self.save_button)
        close_button = QtWidgets.QPushButton("Cerrar")
        close_button.clicked.connect(self.close)
        footer.addWidget(close_button)
        root.addLayout(footer)

        self._update_counts()
        self._update_buttons()
        self._update_assignment_date_status()

    def _load_inventory(self) -> None:
        try:
            inventory = scan_year_inventory(self.year)
        except Exception as error:
            self.master_label.setText(
                "No se pudo localizar o leer la carpeta master."
            )
            self.status_label.setText(str(error))
            self.available_list.setEnabled(False)
            self.save_button.setEnabled(False)
            self.export_plan_button.setEnabled(False)
            self._update_buttons()
            return

        self.master_path = inventory["master_path"]
        self.master_label.setText(f"Master: {self.master_path}")
        self._entries = {
            entry["relative_path"]: entry for entry in inventory["files"]
        }

        try:
            reconciliation = reconcile_virtual_file_records(
                self.year,
                inventory["files"],
                master_path=self.master_path,
            )
            plan = load_year_plan(self.year, master_path=self.master_path)
            virtual_data = load_virtual_files(
                self.year,
                master_path=self.master_path,
            )
            self.reapply_virtual_metadata_button.setEnabled(
                any(
                    record.get("status") == "matched"
                    and isinstance(record.get("metadata"), dict)
                    and any(
                        str(value).strip()
                        for value in record["metadata"].values()
                    )
                    for record in virtual_data["virtual_files"]
                )
            )
            self._markdown_path = plan["markdown_path"]
            self._pending_paths = list(plan["pending_paths"])
            self._scheduled_paths = {
                day: list(paths)
                for day, paths in plan["scheduled_paths"].items()
            }

            for record in virtual_data["virtual_files"]:
                if record["status"] not in {"pending", "conflict"}:
                    continue

                relative_path = virtual_plan_path(record["id"])
                self._virtual_records[relative_path] = dict(record)
                self._virtual_plan_paths.add(relative_path)
                self._entries[relative_path] = {
                    "path": "",
                    "relative_path": relative_path,
                    "source_folder": str(record["relative_folder"]),
                    "filename": str(record["filename"]),
                    "extension": Path(str(record["filename"])).suffix.lower(),
                }

            planned_paths = set(self._pending_paths)
            for paths in self._scheduled_paths.values():
                planned_paths.update(paths)
            for relative_path in planned_paths - set(self._entries):
                parts = relative_path.rsplit("/", 1)
                filename = parts[-1]
                source_folder = "/".join(parts[:-1]) if len(parts) > 1 else ""
                self._entries[relative_path] = {
                    "path": str(Path(self.master_path) / relative_path),
                    "relative_path": relative_path,
                    "source_folder": source_folder,
                    "filename": filename,
                    "extension": Path(filename).suffix.lower(),
                }
                self._missing_paths.add(relative_path)
        except Exception as error:
            self._plan_load_error = str(error)
            for control in (
                self.available_list,
                self.plan_tree,
                self.date_picker_button,
                self.add_button,
                self.assign_button,
                self.regenerate_base_date_button,
                self.move_up_button,
                self.move_down_button,
                self.unassign_button,
                self.remove_button,
                self.save_button,
                self.export_plan_button,
            ):
                control.setEnabled(False)
            self.status_label.setText(
                "No se pudo interpretar el plan guardado. La escritura está "
                f"desactivada para evitar sobrescribirlo.\n{error}"
            )

        self._rebuild_views()
        if self._plan_load_error:
            return

        self._start_title_fetches()

        missing_note = (
            f" Hay {len(self._missing_paths)} referencias guardadas cuyos "
            "archivos ya no aparecen en el inventario; se conservarán al guardar."
            if self._missing_paths else ""
        )
        reconcile_note = ""
        matched_count = len(reconciliation.get("matched", []))
        conflict_count = len(reconciliation.get("conflicts", []))
        detached_count = len(reconciliation.get("detached", []))
        if matched_count or conflict_count or detached_count:
            reconcile_note = (
                f" Asociación automática: {matched_count} vinculados, "
                f"{conflict_count} en conflicto, "
                f"{detached_count} recuperados como ficticios."
            )
        self.status_label.setText(
            f"Inventario cargado: {len(inventory['files'])} archivos y "
            f"{len(self._virtual_records)} ficticios. "
            f"Documento: {self._markdown_path}. "
            "La programación se carga desde el Markdown y puede modificarse aquí."
            f"{reconcile_note}{missing_note}"
        )
        self._start_virtual_metadata_application(
            virtual_data["virtual_files"]
        )

    @staticmethod
    def _configure_planner_progress_dialog(
        progress: QtWidgets.QProgressDialog,
    ) -> None:
        """Keep long filenames from expanding progress dialogs horizontally."""
        progress.setFixedWidth(540)
        progress.setSizeGripEnabled(False)
        label = progress.findChild(QtWidgets.QLabel)
        if label is not None:
            label.setWordWrap(True)
            label.setMaximumWidth(500)

    def reapply_reserved_metadata(self) -> None:
        """
        Restore real-video fields from the metadata retained in matched records.

        Only the application ledger is reset. The plan, virtual metadata,
        matching paths, dates and ordering remain unchanged.
        """
        if self._plan_load_error:
            QtWidgets.QMessageBox.warning(
                self,
                "Restaurar metadatos",
                "The_Year no se pudo interpretar con seguridad. No se modificó.",
            )
            return

        worker = self._virtual_metadata_apply_thread
        if worker is not None and worker.isRunning():
            QtWidgets.QMessageBox.information(
                self,
                "Restaurar metadatos",
                "Ya hay una aplicación de metadatos en curso.",
            )
            return

        try:
            stored = load_virtual_files(
                self.year,
                master_path=self.master_path,
            )
            records = [dict(item) for item in stored["virtual_files"]]
            matched = [
                item for item in records
                if item.get("status") == "matched"
                and isinstance(item.get("metadata"), dict)
                and any(
                    str(value).strip()
                    for value in item["metadata"].values()
                )
            ]
            if not matched:
                QtWidgets.QMessageBox.information(
                    self,
                    "Restaurar metadatos",
                    "No hay fichas asociadas con metadatos reservados para restaurar.",
                )
                return

            filenames = [str(item.get("filename", "")) for item in matched[:12]]
            details = "\n".join(f"• {name}" for name in filenames)
            if len(matched) > len(filenames):
                details += f"\n… y {len(matched) - len(filenames)} más"

            answer = QtWidgets.QMessageBox.warning(
                self,
                "Restaurar metadatos reservados",
                (
                    f"Se volverán a aplicar los metadatos no vacíos de "
                    f"{len(matched)} ficha(s) ficticia(s) asociada(s):\n\n"
                    f"{details}\n\n"
                    "Los valores reservados reemplazarán los campos "
                    "correspondientes del video real. Los campos vacíos no "
                    "se modificarán. Se conservarán las fichas, las fechas "
                    "y el orden del plan.\n\n¿Continuar?"
                ),
                QtWidgets.QMessageBox.StandardButton.Yes
                | QtWidgets.QMessageBox.StandardButton.No,
                QtWidgets.QMessageBox.StandardButton.No,
            )
            if answer != QtWidgets.QMessageBox.StandardButton.Yes:
                return

            matched_ids = {str(item.get("id", "")) for item in matched}
            for record in records:
                if str(record.get("id", "")) in matched_ids:
                    record["metadata_status"] = "pending"
                    record["metadata_applied_fields"] = []
                    record["metadata_error"] = ""

            markdown_path = save_virtual_files(
                self.year,
                records,
                master_path=self.master_path,
            )
            self._markdown_path = str(markdown_path)
            self.status_label.setText(
                f"Restaurando metadatos reservados desde {markdown_path}..."
            )
            self._start_virtual_metadata_application(records)
        except Exception as error:
            QtWidgets.QMessageBox.critical(
                self,
                "No se pudieron restaurar los metadatos",
                str(error),
            )

    def _start_virtual_metadata_application(
        self,
        records: list[dict[str, object]],
    ) -> None:
        """Apply stored metadata to newly associated videos without blocking the dialog."""
        active = [
            dict(record)
            for record in records
            if record.get("status") == "matched"
            and record.get("metadata_status", "pending")
            not in {"applied", "unsupported"}
        ]
        if not active or (
            self._virtual_metadata_apply_thread is not None
            and self._virtual_metadata_apply_thread.isRunning()
        ):
            return

        self.reapply_virtual_metadata_button.setEnabled(False)
        worker = VirtualFileMetadataApplyThread(
            self.year,
            self.master_path,
            active,
            self,
        )
        progress = QtWidgets.QProgressDialog(
            "Aplicando metadatos reservados a videos asociados...",
            "",
            0,
            max(1, len(active)),
            self,
        )
        progress.setWindowTitle("Archivos ficticios")
        progress.setWindowModality(QtCore.Qt.WindowModality.WindowModal)
        progress.setCancelButton(None)
        progress.setMinimumDuration(0)
        progress.setAutoClose(False)
        progress.setAutoReset(False)
        self._configure_planner_progress_dialog(progress)

        worker.progress.connect(self._on_virtual_metadata_apply_progress)
        worker.completed.connect(self._on_virtual_metadata_apply_completed)
        worker.finished.connect(
            lambda current=worker: setattr(
                self,
                "_virtual_metadata_apply_thread",
                None,
            )
            if self._virtual_metadata_apply_thread is current
            else None
        )
        worker.finished.connect(worker.deleteLater)
        self._virtual_metadata_apply_thread = worker
        self._virtual_metadata_progress_dialog = progress
        worker.start()
        progress.show()

    @QtCore.pyqtSlot(int, int, str)
    def _on_virtual_metadata_apply_progress(
        self,
        index: int,
        total: int,
        filename: str,
    ) -> None:
        progress = self._virtual_metadata_progress_dialog
        if progress is None:
            return
        progress.setRange(0, max(1, total))
        progress.setValue(index)
        progress.setLabelText(
            f"Aplicando metadatos ({index}/{total})\n{filename}"
        )

    @QtCore.pyqtSlot(object)
    def _on_virtual_metadata_apply_completed(self, report: object) -> None:
        progress = self._virtual_metadata_progress_dialog
        if progress is not None:
            progress.close()
            progress.deleteLater()
            self._virtual_metadata_progress_dialog = None

        if not isinstance(report, dict):
            self.reapply_virtual_metadata_button.setEnabled(True)
            self.status_label.setText(
                f"{self.status_label.text()}\n"
                "La aplicación de metadatos no devolvió un resultado."
            )
            return


        counts = {
            key: len(report.get(key, []))
            for key in (
                "applied", "partial", "blocked", "unsupported", "failed"
            )
        }
        try:
            latest = load_virtual_files(
                self.year,
                master_path=self.master_path,
            )
            has_recoverable_records = any(
                record.get("status") == "matched"
                and isinstance(record.get("metadata"), dict)
                and any(
                    str(value).strip()
                    for value in record["metadata"].values()
                )
                for record in latest["virtual_files"]
            )
        except Exception:
            has_recoverable_records = False
        self.reapply_virtual_metadata_button.setEnabled(has_recoverable_records)

        refreshed = report.get("applied", []) + report.get("partial", [])
        table = getattr(self.parent(), "file_table", None)
        if table is not None:
            for item in refreshed:
                relative_path = str(item.get("path", "")).replace("\\", "/")
                if relative_path:
                    table.invalidate_folder(
                        str((Path(self.master_path) / relative_path).parent)
                    )
            current_folder = table.current_folder_path()
            if current_folder:
                table.load_folder(current_folder)

        summary = (
            f"Metadatos de fichas ficticias: {counts['applied']} aplicados, "
            f"{counts['partial']} parciales, {counts['blocked']} bloqueados, "
            f"{counts['unsupported']} no compatibles, "
            f"{counts['failed']} errores."
        )
        self.status_label.setText(f"{self.status_label.text()}\n{summary}")

        issues = []
        for category in ("partial", "blocked", "unsupported", "failed"):
            for item in report.get(category, [])[:6]:
                filename = str(item.get("filename", ""))
                reason = str(item.get("reason", ""))
                if reason:
                    issues.append(f"{filename}: {reason}")
                if category == "failed":
                    error_traceback = str(item.get("traceback", "")).strip()
                    if error_traceback:
                        issues.append(error_traceback)
        if issues:
            QtWidgets.QMessageBox.warning(
                self,
                "Aplicación parcial de metadatos",
                summary + "\n\n" + "\n".join(issues),
            )

    def _entry_label(self, relative_path: str) -> str:
        entry = self._entries[relative_path]
        label = (
            f'{entry["filename"]}   '
            f'[{entry["source_folder"] or "master"}]'
        )

        if relative_path in self._virtual_plan_paths:
            record = self._virtual_records[relative_path]
            marker = (
                "[FICTICIO · CONFLICTO]"
                if record.get("status") == "conflict"
                else "[FICTICIO]"
            )
            metadata = record.get("metadata", {})
            title = (
                str(metadata.get("title", "") or "").replace("\r", " ").replace("\n", " ").strip()
                if isinstance(metadata, dict)
                else ""
            )
            label = f"{marker} {label}"
            title_text = title or "(sin valor)"
        elif relative_path in self._missing_paths:
            label = f"[Fuera del inventario] {label}"
            title_text = "(no disponible)"
        elif relative_path in self._title_cache:
            title_text = self._title_cache[relative_path] or "(sin valor)"
        elif relative_path in self._title_requested:
            title_text = "(leyendo...)"
        else:
            title_text = "(no disponible)"

        return f"{label}   ·   TITLE: {title_text}"

    def _entry_tooltip(
        self,
        relative_path: str,
        scheduled_day: str = "",
    ) -> str:
        entry = self._entries.get(relative_path, {})
        filename = str(
            entry.get("filename", Path(relative_path).name)
            or Path(relative_path).name
        )
        source_folder = str(entry.get("source_folder", "") or "master")

        if relative_path in self._virtual_plan_paths:
            record = self._virtual_records.get(relative_path, {})
            metadata = record.get("metadata", {})
            title = (
                str(metadata.get("title", "") or "")
                .replace("\r", " ")
                .replace("\n", " ")
                .strip()
                if isinstance(metadata, dict)
                else ""
            )
            lines = [
                "ARCHIVO FICTICIO",
                f"Nombre esperado: {record.get('filename') or filename}",
                f"Carpeta prevista: {record.get('relative_folder') or 'master'}",
                f"TITLE: {title or '(sin valor)'}",
                f"Estado: {record.get('status') or 'pending'}",
            ]
            conflict_reason = str(
                record.get("conflict_reason", "") or ""
            ).strip()
            if conflict_reason:
                lines.append(f"Motivo del conflicto: {conflict_reason}")
            else:
                lines.append(
                    "Todavía no existe un archivo físico asociado."
                )
        else:
            if relative_path in self._missing_paths:
                title_text = "(no disponible)"
            elif relative_path in self._title_cache:
                title_text = (
                    self._title_cache[relative_path] or "(sin valor)"
                )
            elif relative_path in self._title_requested:
                title_text = "(leyendo...)"
            else:
                title_text = "(no disponible)"

            lines = [
                f"Archivo: {filename}",
                f"Carpeta: {source_folder}",
                f"Ruta relativa: {relative_path}",
                f"TITLE: {title_text}",
            ]

        if scheduled_day:
            lines.insert(0, f"Fecha: {scheduled_day}")
        return "\n".join(lines)

    def _refresh_entry_label(self, relative_path: str) -> None:
        label = self._entry_label(relative_path)
        available_item = self._available_items.get(relative_path)
        if available_item is not None:
            available_item.setText(label)
            available_item.setToolTip(
                self._entry_tooltip(relative_path)
            )

        plan_item = self._plan_items.get(relative_path)
        if plan_item is not None:
            plan_item.setText(0, label)
            kind = str(plan_item.data(0, KIND_ROLE) or "")
            scheduled_day = (
                str(plan_item.data(0, DATE_ROLE) or "")
                if kind == "scheduled"
                else ""
            )
            plan_item.setToolTip(
                0,
                self._entry_tooltip(relative_path, scheduled_day),
            )

    @QtCore.pyqtSlot(str, str)
    def _on_title_ready(self, relative_path: str, title: str) -> None:
        self._title_cache[relative_path] = str(title or "").replace("\r", " ").replace("\n", " ").strip()
        self._refresh_entry_label(relative_path)

    def _on_title_fetch_finished(self, worker: PlannerTitleFetchThread) -> None:
        if self._title_fetch_thread is worker:
            self._title_fetch_thread = None

    def _start_title_fetches(self) -> None:
        if (
            self._title_fetch_thread is not None
            and self._title_fetch_thread.isRunning()
        ):
            return

        jobs: list[tuple[str, str]] = []
        for relative_path, entry in self._entries.items():
            if (
                relative_path in self._virtual_plan_paths
                or relative_path in self._missing_paths
                or relative_path in self._title_requested
            ):
                continue

            self._title_requested.add(relative_path)
            extension = str(entry.get("extension", "")).lower()
            if MP4 is None or extension not in {".mp4", ".m4v"}:
                self._title_cache[relative_path] = ""
                continue

            candidate = str(entry.get("path", "") or "")
            if not candidate:
                candidate = str(Path(self.master_path) / relative_path)
            if Path(candidate).is_file():
                jobs.append((relative_path, candidate))
            else:
                self._title_cache[relative_path] = ""

        # Show either "leyendo..." or the known empty value immediately.
        for relative_path in self._title_requested:
            self._refresh_entry_label(relative_path)

        if not jobs:
            return

        worker = PlannerTitleFetchThread(jobs, self)
        worker.title_ready.connect(self._on_title_ready)
        worker.finished.connect(
            lambda current=worker: self._on_title_fetch_finished(current)
        )
        worker.finished.connect(worker.deleteLater)
        self._title_fetch_thread = worker
        worker.start()
        
    def _is_vocals_entry(self, relative_path: str) -> bool:
        entry = self._entries.get(relative_path, {})
        source_folder = str(entry.get("source_folder", "") or "").strip().casefold()
        return source_folder == "vocals" or source_folder.endswith(". vocals") or "/vocals" in source_folder.replace("\\", "/")
    
    def _style_vocals_item(self, item, relative_path: str) -> None:
        if relative_path in self._virtual_plan_paths:
            return  # Prioridad visual al estilo de archivo ficticio
        if not self._is_vocals_entry(relative_path):
            return

        # Tono oscuro que contrasta bien con tu fondo #171717 y texto #e6e6e6
        background = QtGui.QColor("#2b1e3d")
        foreground = QtGui.QColor("#e8d6ff")

        if isinstance(item, QtWidgets.QListWidgetItem):
            item.setBackground(background)
            item.setForeground(foreground)
        else:
            # QTreeWidgetItem requiere índice de columna
            item.setBackground(0, background)
            item.setForeground(0, foreground)

    def _style_virtual_item(self, item, relative_path: str) -> None:
        if relative_path not in self._virtual_plan_paths:
            self._style_vocals_item(item, relative_path)
            return

        background = QtGui.QColor("#765A00")
        foreground = QtGui.QColor("#FFF1B8")
        record = self._virtual_records[relative_path]
        scheduled_day = (
            str(item.data(0, DATE_ROLE) or "")
            if not isinstance(item, QtWidgets.QListWidgetItem)
            else ""
        )
        tooltip = self._entry_tooltip(
            relative_path,
            scheduled_day,
        )

        if isinstance(item, QtWidgets.QListWidgetItem):
            item.setBackground(background)
            item.setForeground(foreground)
            item.setToolTip(tooltip)
        else:
            # QTreeWidgetItem requires the column index for visual properties.
            item.setBackground(0, background)
            item.setForeground(0, foreground)
            item.setToolTip(0, tooltip)

    def add_selected(self) -> None:
        selected_paths = [
            item.data(PATH_ROLE)
            for item in self.available_list.selectedItems()
        ]
        if not selected_paths:
            return

        for relative_path in selected_paths:
            if relative_path in self._entries:
                self._pending_paths.append(relative_path)

        self._dirty = True
        self._rebuild_views(selected_paths)

    def _refresh_assignment_date_display(self) -> None:
        self.selected_date_label.setText(
            self._selected_date.toString("dd MMM yyyy")
        )
        self._update_assignment_date_status()
        self._update_buttons()

    def _shift_assignment_date(self, offset: int) -> None:
        shifted_date = self._selected_date.addDays(int(offset))
        if not shifted_date.isValid():
            return
        self._selected_date = shifted_date
        self._refresh_assignment_date_display()

    def _select_assignment_date(self) -> None:
        dialog = PlannerDateDialog(self._selected_date, self)
        if dialog.exec() != QtWidgets.QDialog.DialogCode.Accepted:
            return

        selected_date = dialog.calendar.selectedDate()
        if not selected_date.isValid():
            return
        self._selected_date = selected_date
        self._refresh_assignment_date_display()

    def regenerate_base_date(self) -> None:
        """Reassign scheduled groups from a base date with optional skipped days."""
        existing_days = sorted(self._scheduled_paths)
        if not existing_days:
            return

        dialog = PlannerDateRegenerationDialog(self._selected_date, self)
        if dialog.exec() != QtWidgets.QDialog.DialogCode.Accepted:
            return

        start_date = dialog.calendar.selectedDate()
        if not start_date.isValid():
            return

        skipped_weekdays, skipped_custom_dates = (
            dialog.exclusion_settings()
        )

        if skipped_weekdays == set(range(1, 8)):
            QtWidgets.QMessageBox.warning(
                self,
                "Regenerar fecha base",
                "No se puede saltar todos los días de la semana. "
                "Deja al menos un día disponible.",
            )
            return

        new_schedule: dict[str, list[str]] = {}
        generated_dates: list[QtCore.QDate] = []
        candidate_date = start_date

        for old_day in existing_days:
            while candidate_date.isValid():
                iso_date = candidate_date.toString("yyyy-MM-dd")
                is_skipped_weekday = (
                    candidate_date.dayOfWeek() in skipped_weekdays
                )
                is_skipped_custom_date = iso_date in skipped_custom_dates
                if not is_skipped_weekday and not is_skipped_custom_date:
                    break
                candidate_date = candidate_date.addDays(1)

            if not candidate_date.isValid():
                QtWidgets.QMessageBox.warning(
                    self,
                    "Fecha fuera de rango",
                    "No hay suficientes fechas disponibles a partir de la "
                    "fecha inicial elegida para regenerar todos los grupos.",
                )
                return

            generated_dates.append(candidate_date)
            new_schedule[candidate_date.toString("yyyy-MM-dd")] = list(
                self._scheduled_paths[old_day]
            )
            candidate_date = candidate_date.addDays(1)

        total_items = sum(
            len(paths) for paths in self._scheduled_paths.values()
        )
        first_day = generated_dates[0].toString("dd MMM yyyy")
        last_day = generated_dates[-1].toString("dd MMM yyyy")

        exclusion_details: list[str] = []
        if skipped_weekdays:
            weekday_labels = [
                label
                for day, label in PlannerDateRegenerationDialog.WEEKDAYS
                if day in skipped_weekdays
            ]
            exclusion_details.append(
                "Días que se saltarán: " + ", ".join(weekday_labels) + "."
            )
        if skipped_custom_dates:
            exclusion_details.append(
                "Fechas personalizadas que se saltarán: "
                f"{len(skipped_custom_dates)}."
            )
        exclusion_summary = (
            " ".join(exclusion_details)
            if exclusion_details
            else "Sin saltos adicionales."
        )

        answer = QtWidgets.QMessageBox.question(
            self,
            "Regenerar fecha base",
            (
                f"Se reasignarán las fechas de {len(existing_days)} grupos "
                f"({total_items} elementos), respetando el orden actual. "
                f"El primer grupo será {first_day} y el último {last_day}.\n\n"
                f"{exclusion_summary}\n\n"
                "Cada grupo conservará sus elementos y su orden. Los elementos "
                "pendientes no cambiarán.\n\n"
                "¿Continuar?"
            ),
            QtWidgets.QMessageBox.StandardButton.Yes
            | QtWidgets.QMessageBox.StandardButton.No,
            QtWidgets.QMessageBox.StandardButton.No,
        )
        if answer != QtWidgets.QMessageBox.StandardButton.Yes:
            return

        selected_paths = [
            relative_path
            for relative_path, _kind, _day in self._selected_plan_files()
        ]
        self._selected_date = start_date
        self._refresh_assignment_date_display()

        if new_schedule == self._scheduled_paths:
            self.status_label.setText(
                "Las fechas ya coincidían con la secuencia generada."
            )
            return

        self._scheduled_paths = new_schedule
        self._dirty = True
        self._rebuild_views(selected_paths)
        self.status_label.setText(
            f"Fechas regeneradas desde {first_day}: "
            f"{len(existing_days)} grupos y {total_items} elementos. "
            f"{exclusion_summary} Guarda el plan para conservar los cambios."
        )

    def _selected_paths_for_assignment(self) -> list[str]:
        """Return selected plan entries that should move to the chosen date."""
        selected = self._selected_plan_files()
        if not selected or any(
            path in self._missing_paths
            or kind not in {"pending", "scheduled"}
            for path, kind, _day in selected
        ):
            return []

        target_day = self._selected_date.toString("yyyy-MM-dd")
        return [
            path
            for path, kind, assigned_day in selected
            if kind == "pending" or assigned_day != target_day
        ]

    def assign_selected_to_date(self) -> None:
        moving = self._selected_paths_for_assignment()
        if not moving:
            return

        day = self._selected_date.toString("yyyy-MM-dd")
        target_index = len(self._scheduled_paths.get(day, []))
        self._move_paths_to_group(
            moving,
            "scheduled",
            day,
            target_index,
        )

    def unassign_selected(self) -> None:
        selected = self._selected_plan_files()
        scheduled = {
            relative_path
            for relative_path, kind, _day in selected
            if kind == "scheduled" and relative_path not in self._missing_paths
        }
        if not scheduled or len(scheduled) != len(selected):
            return

        for day in sorted(self._scheduled_paths):
            self._scheduled_paths[day] = [
                path
                for path in self._scheduled_paths[day]
                if path not in scheduled
            ]
        self._scheduled_paths = {
            day: paths
            for day, paths in self._scheduled_paths.items()
            if paths
        }

        restored = [
            relative_path
            for relative_path, kind, day in selected
            if kind == "scheduled"
        ]
        self._pending_paths.extend(restored)
        self._dirty = True
        self._rebuild_views(restored)

    def _plan_group_sequence(self) -> list[tuple[str, str | None]]:
        return [("pending", None)] + [
            ("scheduled", day) for day in sorted(self._scheduled_paths)
        ]

    def _paths_for_group(
        self,
        kind: str,
        day: str | None,
    ) -> list[str]:
        if kind == "pending":
            return self._pending_paths
        if kind == "scheduled" and day:
            return self._scheduled_paths.get(day, [])
        return []

    def _move_target_for_item(
        self,
        selected_item: tuple[str, str, str | None],
        offset: int,
    ) -> tuple[str, str | None, int] | None:
        relative_path, kind, day = selected_item
        if relative_path in self._missing_paths or offset not in {-1, 1}:
            return None

        groups = self._plan_group_sequence()
        try:
            group_index = groups.index((kind, day))
        except ValueError:
            return None

        current_paths = self._paths_for_group(kind, day)
        if relative_path not in current_paths:
            return None

        item_index = current_paths.index(relative_path)
        target_index = item_index + offset
        if 0 <= target_index < len(current_paths):
            # _move_paths_to_group receives an index in the original list and
            # subtracts items removed before that index. For a downward move,
            # insert after the next row, so account for that row here.
            insert_index = item_index - 1 if offset < 0 else item_index + 2
            return kind, day, insert_index

        target_group_index = group_index + offset
        if not 0 <= target_group_index < len(groups):
            return None

        target_kind, target_day = groups[target_group_index]
        target_paths = self._paths_for_group(target_kind, target_day)
        insert_index = len(target_paths) if offset < 0 else 0
        return target_kind, target_day, insert_index

    def _move_paths_to_group(
        self,
        relative_paths: list[str],
        target_kind: str,
        target_day: str | None,
        target_index: int,
    ) -> None:
        moving = list(dict.fromkeys(
            path
            for path in relative_paths
            if path not in self._missing_paths
            and (
                path in self._pending_paths
                or any(path in paths for paths in self._scheduled_paths.values())
            )
        ))
        if not moving or target_kind not in {"pending", "scheduled"}:
            return
        if target_kind == "scheduled" and not target_day:
            return

        target_original = self._paths_for_group(target_kind, target_day)
        target_index = max(0, min(int(target_index), len(target_original)))
        moving_set = set(moving)
        removed_before_target = 0

        for path in moving:
            if target_kind == "pending":
                if path in self._pending_paths:
                    source_index = self._pending_paths.index(path)
                    if source_index < target_index:
                        removed_before_target += 1
            elif target_day in self._scheduled_paths:
                source_paths = self._scheduled_paths[target_day]
                if path in source_paths:
                    source_index = source_paths.index(path)
                    if source_index < target_index:
                        removed_before_target += 1

        old_pending = list(self._pending_paths)
        old_scheduled = {
            day: list(paths) for day, paths in self._scheduled_paths.items()
        }

        self._pending_paths = [
            path for path in self._pending_paths if path not in moving_set
        ]
        for day in list(self._scheduled_paths):
            self._scheduled_paths[day] = [
                path
                for path in self._scheduled_paths[day]
                if path not in moving_set
            ]
            if not self._scheduled_paths[day] and not (
                target_kind == "scheduled" and day == target_day
            ):
                del self._scheduled_paths[day]

        if target_kind == "pending":
            destination = self._pending_paths
        else:
            destination = self._scheduled_paths.setdefault(target_day, [])

        adjusted_index = max(0, min(
            target_index - removed_before_target,
            len(destination),
        ))
        destination[adjusted_index:adjusted_index] = moving

        if (
            self._pending_paths == old_pending
            and self._scheduled_paths == old_scheduled
        ):
            return

        self._dirty = True
        self._rebuild_views(moving)

    def _handle_plan_drop(
        self,
        relative_paths: list[str],
        target_kind: str,
        target_day: str | None,
        target_index: int,
    ) -> None:
        self._move_paths_to_group(
            list(relative_paths),
            target_kind,
            target_day,
            target_index,
        )

    def _handle_available_drop(
        self,
        relative_paths: list[str],
        target_kind: str,
        target_day: str | None,
        target_index: int,
    ) -> None:
        """Add available entries to the plan at the dragged destination."""
        planned = set(self._pending_paths)
        for paths in self._scheduled_paths.values():
            planned.update(paths)

        moving = list(dict.fromkeys(
            path
            for path in relative_paths
            if path in self._entries
            and path not in planned
            and path not in self._missing_paths
        ))
        if not moving or target_kind not in {"pending", "scheduled"}:
            return
        if target_kind == "scheduled" and not target_day:
            return

        if target_kind == "pending":
            insert_index = max(
                0,
                min(int(target_index), len(self._pending_paths)),
            )
            self._pending_paths[insert_index:insert_index] = moving
            self._dirty = True
            self._rebuild_views(moving)
            return

        # Stage new paths in Pending so the shared move routine can transfer
        # them to the selected date without duplicating its ordering logic.
        self._pending_paths.extend(moving)
        self._move_paths_to_group(
            moving,
            target_kind,
            target_day,
            target_index,
        )

    def move_selected(self, offset: int) -> None:
        selected = self._selected_plan_files()
        if len(selected) != 1:
            return

        relative_path, kind, day = selected[0]
        target = self._move_target_for_item(
            (relative_path, kind, day),
            offset,
        )
        if target is None:
            return

        target_kind, target_day, target_index = target
        self._move_paths_to_group(
            [relative_path],
            target_kind,
            target_day,
            target_index,
        )

    def remove_selected_from_plan(self) -> None:
        selected = self._selected_plan_files()
        removing = {relative_path for relative_path, _kind, _day in selected}
        if not removing:
            return

        self._pending_paths = [
            path for path in self._pending_paths if path not in removing
        ]
        for day in list(self._scheduled_paths):
            self._scheduled_paths[day] = [
                path
                for path in self._scheduled_paths[day]
                if path not in removing
            ]
            if not self._scheduled_paths[day]:
                del self._scheduled_paths[day]

        for relative_path in removing & self._missing_paths:
            self._missing_paths.discard(relative_path)
            self._entries.pop(relative_path, None)

        self._dirty = True
        self._rebuild_views()

    def _selected_plan_files(self) -> list[tuple[str, str, str | None]]:
        selected_files: list[tuple[str, str, str | None]] = []
        for item in self.plan_tree.selectedItems():
            kind = item.data(0, KIND_ROLE)
            if kind not in {"pending", "scheduled"}:
                continue

            relative_path = item.data(0, PATH_ROLE)
            if not relative_path:
                continue

            day = item.data(0, DATE_ROLE) if kind == "scheduled" else None
            selected_files.append((relative_path, kind, day))
        return selected_files

    def _rebuild_views(
        self,
        selected_paths: list[str] | None = None,
    ) -> None:
        selected_paths = set(selected_paths or [])
        planned_paths = set(self._pending_paths)
        for paths in self._scheduled_paths.values():
            planned_paths.update(paths)

        self.available_list.clear()
        self._available_items.clear()
        self._plan_items.clear()
        ordered_paths = sorted(
            self._entries,
            key=lambda value: (
                self._entries[value]["source_folder"].casefold(),
                self._entries[value]["filename"].casefold(),
                value.casefold(),
            ),
        )
        for relative_path in ordered_paths:
            if relative_path in planned_paths:
                continue

            item = QtWidgets.QListWidgetItem(
                self._entry_label(relative_path)
            )
            item.setData(PATH_ROLE, relative_path)
            item.setToolTip(self._entry_tooltip(relative_path))
            self._style_virtual_item(item, relative_path)
            self.available_list.addItem(item)
            self._available_items[relative_path] = item

        self.plan_tree.clear()

        pending_group = QtWidgets.QTreeWidgetItem(
            [f"Pendientes de fecha ({len(self._pending_paths)})"]
        )
        pending_group.setData(0, KIND_ROLE, "pending_group")
        pending_group.setFlags(
            (pending_group.flags() | QtCore.Qt.ItemFlag.ItemIsDropEnabled)
            & ~QtCore.Qt.ItemFlag.ItemIsSelectable
            & ~QtCore.Qt.ItemFlag.ItemIsDragEnabled
        )
        self.plan_tree.addTopLevelItem(pending_group)

        for relative_path in self._pending_paths:
            item = QtWidgets.QTreeWidgetItem(
                [self._entry_label(relative_path)]
            )
            item.setData(0, PATH_ROLE, relative_path)
            item.setData(0, KIND_ROLE, "pending")
            # Keep rows as drag sources, not drop targets. Qt then draws
            # the insertion marker above/below the row, not through its text.
            item.setFlags(
                (item.flags() | QtCore.Qt.ItemFlag.ItemIsDragEnabled)
                & ~QtCore.Qt.ItemFlag.ItemIsDropEnabled
            )
            item.setToolTip(
                0,
                self._entry_tooltip(relative_path),
            )
            self._style_virtual_item(item, relative_path)
            pending_group.addChild(item)
            self._plan_items[relative_path] = item

        for day in sorted(self._scheduled_paths):
            paths = self._scheduled_paths[day]
            date_value = QtCore.QDate.fromString(day, "yyyy-MM-dd")
            display_day = (
                date_value.toString("dddd, d MMM yyyy")
                if date_value.isValid()
                else day
            )
            day_group = QtWidgets.QTreeWidgetItem(
                [self._day_group_label(display_day, day, paths)]
            )
            day_group.setData(0, KIND_ROLE, "day_group")
            day_group.setData(0, DATE_ROLE, day)
            day_group.setFlags(
                (day_group.flags() | QtCore.Qt.ItemFlag.ItemIsDropEnabled)
                & ~QtCore.Qt.ItemFlag.ItemIsSelectable
                & ~QtCore.Qt.ItemFlag.ItemIsDragEnabled
            )
            self.plan_tree.addTopLevelItem(day_group)

            for relative_path in paths:
                item = QtWidgets.QTreeWidgetItem(
                    [self._entry_label(relative_path)]
                )
                item.setData(0, PATH_ROLE, relative_path)
                item.setData(0, KIND_ROLE, "scheduled")
                # Keep rows as drag sources, not drop targets. Qt then draws
                # the insertion marker above/below the row, not through its text.
                item.setFlags(
                    (item.flags() | QtCore.Qt.ItemFlag.ItemIsDragEnabled)
                    & ~QtCore.Qt.ItemFlag.ItemIsDropEnabled
                )
                item.setData(0, DATE_ROLE, day)
                item.setToolTip(
                    0,
                    self._entry_tooltip(relative_path, day),
                )
                self._style_virtual_item(item, relative_path)
                day_group.addChild(item)
                self._plan_items[relative_path] = item

        self.plan_tree.expandAll()

        if selected_paths:
            for group_index in range(self.plan_tree.topLevelItemCount()):
                group = self.plan_tree.topLevelItem(group_index)
                for child_index in range(group.childCount()):
                    child = group.child(child_index)
                    if child.data(0, PATH_ROLE) in selected_paths:
                        child.setSelected(True)

        self._update_counts()
        self._update_buttons()
        self._update_assignment_date_status()
        self._start_scheduled_duration_fetches()

    @staticmethod
    def _duration_to_seconds(value: str) -> int | None:
        text = str(value or "").strip()
        if not text:
            return None

        parts = text.split(":")
        if len(parts) not in (2, 3):
            return None

        try:
            if len(parts) == 3:
                hours = int(parts[0])
                minutes = int(parts[1])
                seconds = float(parts[2])
            else:
                hours = 0
                minutes = int(parts[0])
                seconds = float(parts[1])
        except (TypeError, ValueError):
            return None

        if (
            hours < 0
            or minutes < 0
            or seconds < 0
            or (len(parts) == 3 and minutes >= 60)
            or seconds >= 60
        ):
            return None
        return hours * 3600 + minutes * 60 + int(round(seconds))

    @staticmethod
    def _format_duration_seconds(total_seconds: int) -> str:
        hours, remainder = divmod(max(0, int(total_seconds)), 3600)
        minutes, seconds = divmod(remainder, 60)
        return f"{hours:02d}:{minutes:02d}:{seconds:02d}"

    def _day_group_label(
        self,
        display_day: str,
        day: str,
        paths: list[str],
    ) -> str:
        total_seconds = 0
        known_count = 0
        pending_count = 0
        unavailable_count = 0

        for relative_path in paths:
            if relative_path not in self._duration_cache:
                if relative_path in self._duration_requested:
                    pending_count += 1
                else:
                    unavailable_count += 1
                continue

            seconds = self._duration_to_seconds(
                self._duration_cache.get(relative_path, "")
            )
            if seconds is None:
                unavailable_count += 1
                continue

            total_seconds += seconds
            known_count += 1

        if known_count:
            duration_label = (
                f"Duración {self._format_duration_seconds(total_seconds)}"
            )
            suffix = []
            if pending_count:
                suffix.append(f"{pending_count} calculándose")
            if unavailable_count:
                suffix.append(f"{unavailable_count} sin duración")
            if suffix:
                duration_label += f" · {', '.join(suffix)}"
        elif pending_count:
            duration_label = f"Duración calculándose ({pending_count})"
            if unavailable_count:
                duration_label += f" · {unavailable_count} sin duración"
        else:
            duration_label = "Duración no disponible"

        return f"{display_day} ({len(paths)}) · {duration_label}"

    def _start_scheduled_duration_fetches(self) -> None:
        jobs: list[DurationFetchJob] = []
        path_to_relative: dict[str, str] = {}

        for paths in self._scheduled_paths.values():
            for relative_path in paths:
                if relative_path in self._virtual_plan_paths:
                    record = self._virtual_records.get(relative_path, {})
                    metadata = record.get("metadata", {})
                    estimate = (
                        str(metadata.get("duration", "") or "").strip()
                        if isinstance(metadata, dict)
                        else ""
                    )
                    self._duration_cache[relative_path] = estimate
                    self._duration_requested.add(relative_path)
                    continue

                if (
                    relative_path in self._duration_cache
                    or relative_path in self._duration_requested
                ):
                    continue

                entry = self._entries.get(relative_path, {})
                candidate = str(entry.get("path", "") or "")
                if not candidate:
                    candidate = str(Path(self.master_path) / relative_path)
                physical_path = Path(candidate)
                self._duration_requested.add(relative_path)

                if not physical_path.is_file():
                    self._duration_cache[relative_path] = ""
                    continue

                path_text = str(physical_path)
                path_to_relative[path_text] = relative_path
                jobs.append(DurationFetchJob(path=path_text))

        self._refresh_scheduled_group_labels()
        if not jobs:
            return

        self._duration_path_to_relative.update(path_to_relative)
        worker = DurationFetchThread(jobs, self)
        worker.duration_ready.connect(self._on_duration_probe_ready)
        worker.finished.connect(
            lambda current=worker: self._duration_threads.remove(current)
            if current in self._duration_threads
            else None
        )
        worker.finished.connect(worker.deleteLater)
        self._duration_threads.append(worker)
        worker.start()

    @QtCore.pyqtSlot(str, str)
    def _on_duration_probe_ready(
        self,
        physical_path: str,
        duration_text: str,
    ) -> None:
        relative_path = self._duration_path_to_relative.pop(
            physical_path,
            "",
        )
        if relative_path:
            self._on_duration_ready(relative_path, duration_text)

    @QtCore.pyqtSlot(str, str)
    def _on_duration_ready(
        self,
        relative_path: str,
        duration_text: str,
    ) -> None:
        if not relative_path:
            return
        self._duration_cache[relative_path] = str(duration_text or "").strip()
        self._refresh_scheduled_group_labels()

    def _refresh_scheduled_group_labels(self) -> None:
        for index in range(self.plan_tree.topLevelItemCount()):
            group = self.plan_tree.topLevelItem(index)
            if str(group.data(0, KIND_ROLE) or "") != "day_group":
                continue

            day = str(group.data(0, DATE_ROLE) or "")
            paths = self._scheduled_paths.get(day, [])
            date_value = QtCore.QDate.fromString(day, "yyyy-MM-dd")
            display_day = (
                date_value.toString("dddd, d MMM yyyy")
                if date_value.isValid()
                else day
            )
            group.setText(0, self._day_group_label(display_day, day, paths))

    def copy_available_list(self) -> None:
        """Copy every currently available entry using its displayed label."""
        lines = [
            self.available_list.item(index).text()
            for index in range(self.available_list.count())
        ]
        if not lines:
            self.status_label.setText(
                "No hay archivos disponibles para copiar."
            )
            return

        QtWidgets.QApplication.clipboard().setText("\n".join(lines))
        self.status_label.setText(
            f"Lista de archivos disponibles copiada ({len(lines)} elementos)."
        )

    def copy_plan_view(self) -> None:
        """Copy the complete plan grouped exactly as shown in the tree."""
        lines = [f"Plan de visualización — {self.year}"]
        item_count = 0

        for group_index in range(self.plan_tree.topLevelItemCount()):
            group = self.plan_tree.topLevelItem(group_index)
            lines.append(group.text(0))
            for child_index in range(group.childCount()):
                child = group.child(child_index)
                lines.append(f"  {child.text(0)}")
                item_count += 1

        if not item_count:
            self.status_label.setText(
                "No hay elementos en el plan para copiar."
            )
            return

        QtWidgets.QApplication.clipboard().setText("\n".join(lines))
        self.status_label.setText(
            f"Plan de visualización copiado ({item_count} elementos)."
        )

    @staticmethod
    def _parse_export_day_header(line: str) -> str:
        """Return the ISO date from a generated Spanish weekday heading."""
        weekday, separator, date_text = str(line or "").strip().partition(" | ")
        if not separator or not date_text:
            return ""

        weekdays = {
            "LUNES",
            "MARTES",
            "MIÉRCOLES",
            "JUEVES",
            "VIERNES",
            "SÁBADO",
            "DOMINGO",
        }
        if weekday not in weekdays:
            return ""

        date_value = QtCore.QDate.fromString(date_text, "yyyy-MM-dd")
        if not date_value.isValid() or date_value.toString("yyyy-MM-dd") != date_text:
            return ""
        return date_text

    def _default_text_plan_path(self) -> Path:
        """Return the current export path or its default beside The_Year.md."""
        if self._text_plan_path is not None:
            return self._text_plan_path
        if self._markdown_path:
            markdown_path = Path(self._markdown_path)
            return markdown_path.with_name(
                f"The_Year_{self.year}_plan.txt"
            )
        return Path(self.master_path) / f"The_Year_{self.year}_plan.txt"

    def _load_manual_time_ranges(self, path: Path) -> dict[str, str]:
        """
        Read manual range sections from a previous FrameEtude text export.

        Refuse to replace unrelated or malformed text files so user notes are
        never silently discarded.
        """
        if not path.is_file():
            return {}

        existing_text = path.read_text(encoding="utf-8-sig")
        if not existing_text.strip():
            return {}
        if TEXT_EXPORT_FORMAT_MARKER not in existing_text.splitlines():
            raise ValueError(
                "El archivo de destino ya contiene texto, pero no parece una "
                "exportación de FrameEtude. No se sobrescribió para proteger "
                "sus anotaciones."
            )

        lines = existing_text.splitlines()
        preserved: dict[str, str] = {}
        for index, line in enumerate(lines):
            day = self._parse_export_day_header(line)
            if not day:
                continue

            range_index = -1
            video_index = -1
            for cursor in range(index + 1, len(lines)):
                if self._parse_export_day_header(lines[cursor]):
                    break
                if lines[cursor] == TEXT_EXPORT_RANGES_HEADER:
                    range_index = cursor
                elif (
                    lines[cursor] == TEXT_EXPORT_VIDEOS_HEADER
                    and range_index >= 0
                ):
                    video_index = cursor
                    break

            if range_index < 0 or video_index < 0:
                raise ValueError(
                    "No se pudo reconocer la sección de rangos de tiempo "
                    f"del día {day}. No se sobrescribió el archivo."
                )

            manual_lines = [
                value
                for value in lines[range_index + 1:video_index]
                if value != "    (Añade aquí tus rangos de tiempo)"
            ]
            manual_text = "\n".join(manual_lines).rstrip()
            preserved[day] = manual_text

        return preserved

    @staticmethod
    def _clean_export_value(value: object) -> str:
        return str(value or "").replace("\r", " ").replace("\n", " ").strip()

    def _export_file_lines(
        self,
        relative_path: str,
        index: int,
    ) -> list[str]:
        """Build the plain-text lines for one planned or pending file."""
        entry = self._entries.get(relative_path, {})
        filename = self._clean_export_value(
            entry.get("filename", Path(relative_path).name)
        ) or Path(relative_path).name
        source_folder = self._clean_export_value(
            entry.get("source_folder", "")
        )
        marker = ""
        title = ""

        if relative_path in self._virtual_plan_paths:
            record = self._virtual_records.get(relative_path, {})
            marker = (
                "[FICTICIO · CONFLICTO] "
                if record.get("status") == "conflict"
                else "[FICTICIO] "
            )
            metadata = record.get("metadata", {})
            if isinstance(metadata, dict):
                title = self._clean_export_value(metadata.get("title", ""))
        elif relative_path in self._missing_paths:
            marker = "[FUERA DEL INVENTARIO] "
            title = "(no disponible)"
        else:
            title = self._clean_export_value(
                self._title_cache.get(relative_path, "")
            )
            if not title:
                title = (
                    "(lectura pendiente)"
                    if relative_path in self._title_requested
                    else "(sin valor)"
                )

        result = [
            f"    {index:02d}. {marker}{filename}",
            f"        TITLE: {title or '(sin valor)'}",
        ]
        if source_folder and source_folder not in {".", "master"}:
            result.append(f"        CARPETA: {source_folder}")
        return result

    def _build_text_plan(self, manual_ranges: dict[str, str]) -> str:
        """Render the current planner as a readable TXT working document."""
        weekday_names = {
            1: "LUNES",
            2: "MARTES",
            3: "MIÉRCOLES",
            4: "JUEVES",
            5: "VIERNES",
            6: "SÁBADO",
            7: "DOMINGO",
        }
        days = set(self._scheduled_paths)
        days.update(
            day
            for day, manual_text in manual_ranges.items()
            if manual_text.strip()
        )

        lines = [
            "=" * 68,
            f"THE YEAR {self.year}",
            "PLAN ANUAL DE VIDEOS",
            TEXT_EXPORT_FORMAT_MARKER,
            "=" * 68,
            "",
            "Los rangos de tiempo son anotaciones manuales.",
            "Los videos programados se regeneran desde FrameEtude.",
            "Al volver a exportar, los rangos manuales se conservan por fecha.",
            "",
        ]

        for day in sorted(days):
            date_value = QtCore.QDate.fromString(day, "yyyy-MM-dd")
            weekday = (
                weekday_names.get(date_value.dayOfWeek(), "DÍA")
                if date_value.isValid()
                else "DÍA"
            )
            lines.extend([
                "-" * 68,
                f"{weekday} | {day}",
                "-" * 68,
                TEXT_EXPORT_RANGES_HEADER,
            ])

            saved_ranges = manual_ranges.get(day, "").rstrip()
            if saved_ranges:
                lines.extend(saved_ranges.splitlines())
            else:
                lines.append("    (Añade aquí tus rangos de tiempo)")

            lines.extend([
                "",
                TEXT_EXPORT_VIDEOS_HEADER,
            ])
            paths = self._scheduled_paths.get(day, [])
            if paths:
                for order, relative_path in enumerate(paths, start=1):
                    lines.extend(
                        self._export_file_lines(relative_path, order)
                    )
                    if order < len(paths):
                        lines.append("")
            else:
                lines.append("    (Sin videos programados)")
            lines.append("")

        lines.extend([
            "-" * 68,
            "ARCHIVOS PENDIENTES DE FECHA",
            "-" * 68,
        ])
        if self._pending_paths:
            for order, relative_path in enumerate(
                self._pending_paths,
                start=1,
            ):
                lines.extend(
                    self._export_file_lines(relative_path, order)
                )
                if order < len(self._pending_paths):
                    lines.append("")
        else:
            lines.append("    (Ninguno)")

        lines.extend([
            "",
            "=" * 68,
            "FIN DEL PLAN",
            "=" * 68,
            "",
        ])
        return "\n".join(lines)

    def _write_text_plan(self, path: Path, content: str) -> None:
        """Atomically write the exported text without risking a partial file."""
        path = path.expanduser().resolve()
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary_path: Path | None = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="w",
                encoding="utf-8",
                newline="\n",
                prefix=f".{path.name}.",
                suffix=".tmp",
                dir=path.parent,
                delete=False,
            ) as stream:
                temporary_path = Path(stream.name)
                stream.write(content)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary_path, path)
            temporary_path = None
        finally:
            if temporary_path is not None:
                try:
                    temporary_path.unlink(missing_ok=True)
                except OSError:
                    pass

    def _wait_for_title_fetches(self) -> None:
        """Finish pending TITLE reads before producing the exported document."""
        worker = self._title_fetch_thread
        if worker is None or not worker.isRunning():
            QtWidgets.QApplication.processEvents()
            return

        progress = QtWidgets.QProgressDialog(
            "Leyendo los títulos de los videos para completar la exportación...",
            "",
            0,
            0,
            self,
        )
        progress.setWindowTitle("Exportar plan")
        progress.setWindowModality(QtCore.Qt.WindowModality.WindowModal)
        progress.setCancelButton(None)
        progress.setMinimumDuration(0)
        progress.setAutoClose(False)
        progress.setAutoReset(False)
        progress.show()

        try:
            while worker.isRunning():
                QtWidgets.QApplication.processEvents()
                worker.wait(25)
            QtWidgets.QApplication.processEvents()
        finally:
            progress.close()
            progress.deleteLater()

    def copy_text_plan(self) -> None:
        """Copy the export while retaining manual ranges from its companion TXT."""
        target_path = self._default_text_plan_path()
        try:
            manual_ranges = self._load_manual_time_ranges(target_path)
            self._wait_for_title_fetches()
            content = self._build_text_plan(manual_ranges)
        except (OSError, UnicodeError, ValueError) as error:
            QtWidgets.QMessageBox.warning(
                self,
                "Exportar plan",
                str(error),
            )
            return

        QtWidgets.QApplication.clipboard().setText(content)
        self.status_label.setText(
            f"Plan de {self.year} copiado como texto plano."
        )

    def save_text_plan(self) -> None:
        """Save the export and merge previously entered manual time ranges."""
        target_path, _selected_filter = QtWidgets.QFileDialog.getSaveFileName(
            self,
            "Guardar plan anual como texto",
            str(self._default_text_plan_path()),
            "Archivos de texto (*.txt);;Todos los archivos (*.*)",
        )
        if not target_path:
            return

        path = Path(target_path)
        if not path.suffix:
            path = path.with_suffix(".txt")
        try:
            manual_ranges = self._load_manual_time_ranges(path)
            self._wait_for_title_fetches()
            content = self._build_text_plan(manual_ranges)
            self._write_text_plan(path, content)
            self._text_plan_path = path.expanduser().resolve()
        except (OSError, UnicodeError, ValueError) as error:
            QtWidgets.QMessageBox.warning(
                self,
                "No se pudo exportar el plan",
                str(error),
            )
            return

        self.status_label.setText(
            f"Plan de {self.year} exportado: {path}"
        )

    def _update_assignment_date_status(self) -> None:
        """Show whether the selected assignment date already has a plan group."""
        day = self._selected_date.toString("yyyy-MM-dd")
        paths = self._scheduled_paths.get(day, [])
        if day in self._scheduled_paths:
            self.assignment_date_status.setText(
                f"Ya está en el plan ({len(paths)} archivos)"
            )
            self.assignment_date_status.setStyleSheet(
                "color: #8fd18f; font-weight: bold;"
            )
        else:
            self.assignment_date_status.setText(
                "Aún no está en el plan"
            )
            self.assignment_date_status.setStyleSheet(
                "color: #aaaaaa;"
            )

    def _update_counts(self) -> None:
        available_count = self.available_list.count()
        self.available_count.setText(str(available_count))
        pending_count = len(self._pending_paths)
        scheduled_count = sum(
            len(paths) for paths in self._scheduled_paths.values()
        )
        self.plan_summary_label.setText(
            f"{scheduled_count} programados · {pending_count} pendientes"
        )
        self.copy_available_button.setEnabled(available_count > 0)
        self.copy_plan_button.setEnabled(
            pending_count + scheduled_count > 0
        )

    def _update_buttons(self) -> None:
        selected = self._selected_plan_files() if hasattr(
            self, "plan_tree"
        ) else []
        can_assign = bool(
            self._selected_paths_for_assignment() if selected else []
        )
        can_unassign = bool(selected) and all(
            kind == "scheduled" and path not in self._missing_paths
            for path, kind, _day in selected
        )

        self.add_button.setEnabled(
            bool(self.available_list.selectedItems())
        )
        self.assign_button.setEnabled(can_assign)
        self.unassign_button.setEnabled(can_unassign)
        self.remove_button.setEnabled(bool(selected))
        self.regenerate_base_date_button.setEnabled(
            bool(self._scheduled_paths)
        )

        can_reorder = (
            len(selected) == 1
            and selected[0][0] not in self._missing_paths
        )
        self.move_up_button.setEnabled(
            can_reorder and self._move_target_for_item(selected[0], -1) is not None
        )
        self.move_down_button.setEnabled(
            can_reorder and self._move_target_for_item(selected[0], 1) is not None
        )

    @QtCore.pyqtSlot(int, int, str)
    def _on_metadata_sync_progress(
        self,
        index: int,
        total: int,
        relative_path: str,
    ) -> None:
        """Update the progress dialog on the GUI thread."""
        progress = self._metadata_sync_progress_dialog
        if progress is None:
            return
        progress.setRange(0, max(1, total))
        progress.setValue(index)
        progress.setLabelText(
            f"Sincronizando After of... ({index}/{total})\n{relative_path}"
        )

    @QtCore.pyqtSlot(object)
    def _on_metadata_sync_completed(self, report: object) -> None:
        """Receive worker completion on the GUI thread and release the wait loop."""
        self._metadata_sync_result = report
        loop = self._metadata_sync_loop
        if loop is not None:
            loop.quit()

    def _run_metadata_sync(self) -> dict[str, list[dict[str, str]]]:
        """Run MP4 metadata synchronization while keeping the dialog responsive."""
        worker = YearPlannerMetadataSyncThread(
            self.master_path,
            self._scheduled_paths,
            self,
        )
        estimated_total = max(
            1,
            sum(len(paths) for paths in self._scheduled_paths.values()),
        )
        progress = QtWidgets.QProgressDialog(
            "Preparando sincronización de After of...",
            "",
            0,
            estimated_total,
            self,
        )
        progress.setWindowTitle("Planeador anual")
        progress.setWindowModality(QtCore.Qt.WindowModality.WindowModal)
        progress.setCancelButton(None)
        progress.setMinimumDuration(0)
        progress.setAutoClose(False)
        progress.setAutoReset(False)
        self._configure_planner_progress_dialog(progress)

        loop = QtCore.QEventLoop(self)
        self._metadata_sync_progress_dialog = progress
        self._metadata_sync_loop = loop
        self._metadata_sync_result = None

        worker.progress.connect(self._on_metadata_sync_progress)
        worker.completed.connect(self._on_metadata_sync_completed)
        worker.start()
        progress.show()
        loop.exec()
        worker.wait()

        progress.close()
        progress.deleteLater()
        worker.deleteLater()
        self._metadata_sync_progress_dialog = None
        self._metadata_sync_loop = None

        report = self._metadata_sync_result
        self._metadata_sync_result = None
        if not isinstance(report, dict):
            return {
                "updated": [],
                "unchanged": [],
                "unsupported": [],
                "missing": [],
                "blocked": [],
                "failed": [
                    {
                        "path": "",
                        "reason": "La sincronización no devolvió un resultado.",
                    }
                ],
            }
        return report

    def _refresh_metadata_rows(
        self,
        report: dict[str, list[dict[str, str]]],
    ) -> None:
        updated = report.get("updated", [])
        if not updated:
            return

        table = getattr(self.parent(), "file_table", None)
        if table is not None:
            for item in updated:
                relative_path = item.get("path", "")
                if relative_path:
                    absolute_path = Path(self.master_path) / relative_path
                    table.invalidate_folder(str(absolute_path.parent))

        parent = self.parent()
        refresh = getattr(parent, "refresh_active_year", None)
        if callable(refresh):
            refresh()

    def save_plan(self) -> bool:
        """Persist the Markdown plan and synchronize its MP4 predecessor links."""
        if self._plan_load_error:
            QtWidgets.QMessageBox.warning(
                self,
                "Planeador anual",
                "No se guardó el plan porque el documento existente no pudo "
                "interpretarse. Corrige primero sus marcadores.\n\n"
                f"{self._plan_load_error}",
            )
            return False

        answer = QtWidgets.QMessageBox.question(
            self,
            "Sincronizar After of...",
            (
                "Se guardará el plan en Markdown y se reconciliarán los enlaces "
                "After of... administrados por el planeador en toda la carpeta "
                "master.\n\n"
                "Los valores de After of... de archivos fuera del plan se "
                "conservarán sin modificarse; en los archivos programados "
                "manda el orden del plan. "
                "Los no MP4/M4V no recibirán cambios y los comentarios ajenos a "
                "FrameEtude no se sobrescribirán.\n\n"
                "¿Continuar?"
            ),
            QtWidgets.QMessageBox.StandardButton.Yes
            | QtWidgets.QMessageBox.StandardButton.No,
            QtWidgets.QMessageBox.StandardButton.Yes,
        )
        if answer != QtWidgets.QMessageBox.StandardButton.Yes:
            return False

        try:
            markdown_path = save_year_plan(
                self.year,
                self._pending_paths,
                self._scheduled_paths,
                master_path=self.master_path,
            )
        except Exception as error:
            QtWidgets.QMessageBox.critical(
                self,
                "Error al guardar el planeador",
                str(error),
            )
            return False

        self._markdown_path = str(markdown_path)
        self._dirty = False

        report = self._run_metadata_sync()
        updated_count = len(report.get("updated", []))
        unchanged_count = len(report.get("unchanged", []))
        unsupported_count = len(report.get("unsupported", []))
        missing_count = len(report.get("missing", []))
        blocked_count = len(report.get("blocked", []))
        failed_count = len(report.get("failed", []))

        incomplete = bool(missing_count or blocked_count or failed_count)
        self._metadata_sync_pending = incomplete

        self._refresh_metadata_rows(report)

        summary = [
            f"Plan guardado: {self._markdown_path}",
            f"Metadatos actualizados: {updated_count}",
            f"Sin cambios: {unchanged_count}",
            f"Sin soporte MP4/M4V: {unsupported_count}",
            f"Archivos ausentes: {missing_count}",
            f"Comentarios protegidos: {blocked_count}",
            f"Errores: {failed_count}",
        ]
        details: list[str] = []
        for category in ("missing", "blocked", "failed"):
            for item in report.get(category, [])[:8]:
                path = item.get("path", "")
                reason = item.get("reason", "")
                details.append(f"{path}: {reason}" if path else reason)
        message = "\n".join(summary)
        if details:
            message += "\n\nDetalles:\n" + "\n".join(details)

        self.status_label.setText(
            f"Plan guardado. {updated_count} metadatos actualizados; "
            f"{missing_count + blocked_count + failed_count} pendientes de sincronizar."
        )
        if incomplete:
            QtWidgets.QMessageBox.warning(
                self,
                "Plan guardado con sincronización parcial",
                message,
            )
        else:
            QtWidgets.QMessageBox.information(
                self,
                "Planeador anual",
                message,
            )
        return True

    def closeEvent(self, event) -> None:
        title_thread = self._title_fetch_thread
        if title_thread is not None and title_thread.isRunning():
            title_thread.requestInterruption()
            title_thread.wait()
        self._title_fetch_thread = None

        duration_threads = tuple(self._duration_threads)
        for duration_thread in duration_threads:
            if duration_thread.isRunning():
                duration_thread.requestInterruption()
        for duration_thread in duration_threads:
            if duration_thread.isRunning():
                duration_thread.wait()

        virtual_metadata_thread = self._virtual_metadata_apply_thread
        if virtual_metadata_thread is not None and virtual_metadata_thread.isRunning():
            virtual_metadata_thread.requestInterruption()
            virtual_metadata_thread.wait()
        progress = self._virtual_metadata_progress_dialog
        if progress is not None:
            progress.close()
            progress.deleteLater()
            self._virtual_metadata_progress_dialog = None

        if not self._dirty and not self._metadata_sync_pending:
            event.accept()
            return

        if self._metadata_sync_pending and not self._dirty:
            prompt = (
                "El plan ya está guardado, pero algunos metadatos no se "
                "sincronizaron. Puedes reintentar antes de cerrar."
            )
        else:
            prompt = (
                "Hay cambios en el planeador o sincronizaciones pendientes "
                "que todavía necesitan guardarse."
            )

        answer = QtWidgets.QMessageBox.question(
            self,
            "Cambios pendientes",
            prompt,
            QtWidgets.QMessageBox.StandardButton.Save
            | QtWidgets.QMessageBox.StandardButton.Discard
            | QtWidgets.QMessageBox.StandardButton.Cancel,
            QtWidgets.QMessageBox.StandardButton.Save,
        )
        if answer == QtWidgets.QMessageBox.StandardButton.Save:
            event.accept() if self.save_plan() else event.ignore()
        elif answer == QtWidgets.QMessageBox.StandardButton.Discard:
            event.accept()
        else:
            event.ignore()

    @property
    def pending_files(self) -> list[InventoryEntry]:
        """Return files in the plan that have not been assigned a date."""
        return [
            self._entries[path]
            for path in self._pending_paths
            if path in self._entries
        ]

    @property
    def scheduled_days(self) -> dict[str, list[InventoryEntry]]:
        """Return scheduled files grouped by ISO date, preserving each day's order."""
        return {
            day: [
                self._entries[path]
                for path in paths
                if path in self._entries
            ]
            for day, paths in sorted(self._scheduled_paths.items())
        }

    @property
    def schedule_records(self) -> list[dict[str, object]]:
        """Return flat date/order/file records ready for Markdown persistence."""
        records: list[dict[str, object]] = []
        for day, paths in sorted(self._scheduled_paths.items()):
            for order, relative_path in enumerate(paths, start=1):
                if relative_path not in self._entries:
                    continue
                records.append(
                    {
                        "date": day,
                        "order": order,
                        "file": self._entries[relative_path],
                    }
                )
        return records
