import os, datetime, re
import functools
from ctypes import wintypes, windll
from pathlib import Path
from typing import Any
from PyQt6 import QtCore, QtGui, QtWidgets
import config
from duration_async_lib import DurationFetchJob, DurationFetchThread
from audio_async_lib import AudioFetchJob, AudioFetchThread
from metadata_async_lib import MetadataSaveJob, MetadataSaveThread
from metadata_edit_lib import (
    COMMENT_KEYS,
    ForeignCommentDialog,
    ForeignCommentSummaryDialog,
    comment_display_value,
    comment_status_from_path,
)
from about_season_dialog import load_seasons_for_year
from year_planner_inventory import find_master_folder
from year_planner_storage import (
    load_virtual_files,
    save_virtual_files,
)
from virtual_file_dialog import VirtualFileDialog
from year_planner_metadata import (
    VirtualFileMetadataApplyThread,
    VirtualFileReconcileThread,
)


VIRTUAL_FILE_ROLE = QtCore.Qt.ItemDataRole.UserRole.value + 1
VIRTUAL_FILE_BACKGROUND = QtGui.QColor("#765A00")
VIRTUAL_FILE_FOREGROUND = QtGui.QColor("#FFF1B8")

try:
    from mutagen.mp4 import MP4
except Exception:
    MP4 = None

def windows_sort_key():
    _StrCmpLogicalW = windll.Shlwapi.StrCmpLogicalW
    _StrCmpLogicalW.argtypes = [wintypes.LPWSTR, wintypes.LPWSTR]
    _StrCmpLogicalW.restype = wintypes.INT

    return functools.cmp_to_key(_StrCmpLogicalW)

class FolderScanThread(QtCore.QThread):
    row_ready = QtCore.pyqtSignal(int, object)
    scan_finished = QtCore.pyqtSignal(int, str, object, bool)

    def __init__(self, generation: int, folder_path: str, row_reader, parent=None):
        super().__init__(parent)
        self.generation = generation
        self.folder_path = folder_path
        self._row_reader = row_reader

    def run(self):
        rows = []
        try:
            entries = []
            with os.scandir(self.folder_path) as scan:
                for entry in scan:
                    if self.isInterruptionRequested():
                        break
                    if entry.is_file():
                        entries.append(entry)

            if not self.isInterruptionRequested():
                sort_key = windows_sort_key()
                entries.sort(key=lambda entry: sort_key(entry.name))

            allowed_extensions = {
                ".mp4", ".m4v", ".mov", ".mkv", ".avi", ".wmv", ".flv"
            }
            for entry in entries:
                if self.isInterruptionRequested():
                    break

                if os.path.splitext(entry.name)[1].lower() not in allowed_extensions:
                    continue

                row = self._row_reader(entry.path)
                if self.isInterruptionRequested():
                    break

                rows.append(row)
                self.row_ready.emit(self.generation, row)
        except Exception:
            # Keep rows already read if a directory entry cannot be inspected.
            pass

        self.scan_finished.emit(
            self.generation,
            self.folder_path,
            rows,
            self.isInterruptionRequested(),
        )


class FileTableWidget(QtWidgets.QTableWidget):
    COLUMNS = [
        ("Audio?", "audio"),
        ("Duration 🔒", "duration"),
        ("Filename", "filename"),
        ("Title", "title"),
        ("Album (Season/Sp)", "album"),
        ("Artista (Root Season)", "artist"),
        ("Track (EpNum)", "track"),
        ("Release Date", "release_date"),
        ("Disk (SeNum)", "disk"),
        ("Genre (Type)", "genre"),
        ("Real Created", "real_ctime"),
        ("Real Modified", "real_mtime"),
        ("After of...", "after_of_episode"),
        ("Sobrescritura 1", "overwrite_1_times"),
        ("Sobrescritura 2", "overwrite_2_times"),
        ("Sobrescritura Anacrónica", "overwrite_anachronic_times"),
        ("Sobrescritura 3", "overwrite_3_times"),
        ("Free listener", "free_listener_times"),
    ]
    row_count_changed = QtCore.pyqtSignal(int)

    def __init__(self, parent=None):
        super().__init__(parent)
        self._folder_cache: dict[str, list[dict[str, Any]]] = {}
        self._virtual_file_records: dict[str, dict[str, Any]] = {}
        self._virtual_file_load_error = ""
        self._virtual_metadata_apply_thread: VirtualFileMetadataApplyThread | None = None
        self._virtual_metadata_apply_year = ""
        self._virtual_metadata_apply_master_path = ""
        self._virtual_metadata_pending_records: dict[str, tuple[str, Path, dict[str, Any]]] = {}
        self._virtual_reconcile_thread: VirtualFileReconcileThread | None = None
        self._virtual_reconcile_attempted_years: set[str] = set()
        self._duration_cache: dict[str, str] = {}
        self._audio_cache: dict[str, str] = {}
        self._audio_threads: list[AudioFetchThread] = []
        self._audio_enabled = bool(config.CHECK_AUDIO)
        self._folder_load_generation = 0
        self._active_folder_scan: FolderScanThread | None = None
        self._pending_folder_scan: tuple[int, str] | None = None
        self._duration_threads: list[DurationFetchThread] = []
        self._current_folder = ""
        self._settings = QtCore.QSettings("FrameEtude", "FileTableWidget")
        self._metadata_thread = None
        self._progress_reset_timer = QtCore.QTimer(self)
        self._progress_reset_timer.setSingleShot(True)
        self._progress_reset_timer.timeout.connect(self._reset_metadata_progress)
        self.progress_bar = None
        self.progress_label = None

        self.setColumnCount(len(self.COLUMNS))
        self.setHorizontalHeaderLabels([label for label, _ in self.COLUMNS])
        self.setColumnHidden(len(self.COLUMNS) - 1, True)
        self.verticalHeader().setVisible(True)
        self.horizontalHeader().setVisible(True)

        self.setEditTriggers(QtWidgets.QAbstractItemView.EditTrigger.NoEditTriggers)
        self._edit_cell_shortcut = QtGui.QShortcut(
            QtGui.QKeySequence(QtCore.Qt.Key.Key_F2),
            self,
        )
        self._edit_cell_shortcut.setContext(
            QtCore.Qt.ShortcutContext.WidgetWithChildrenShortcut
        )
        self._edit_cell_shortcut.activated.connect(self.edit_current_cell)
        self.setSelectionMode(QtWidgets.QAbstractItemView.SelectionMode.SingleSelection)
        self.setSelectionBehavior(QtWidgets.QAbstractItemView.SelectionBehavior.SelectItems)
        self.setAlternatingRowColors(True)
        self.setWordWrap(False)
        self.setSortingEnabled(False)
        self.setSizeAdjustPolicy(QtWidgets.QAbstractScrollArea.SizeAdjustPolicy.AdjustIgnored)
        self.setVerticalScrollBarPolicy(QtCore.Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        self.setHorizontalScrollBarPolicy(QtCore.Qt.ScrollBarPolicy.ScrollBarAsNeeded)

        header = self.horizontalHeader()
        header.setSectionsMovable(True)
        header.setSectionResizeMode(QtWidgets.QHeaderView.ResizeMode.Interactive)
        header.setStretchLastSection(False)
        header.sectionResized.connect(self._save_header_state)
        header.sectionMoved.connect(self._save_header_state)

        self.setContextMenuPolicy(QtCore.Qt.ContextMenuPolicy.DefaultContextMenu)
        self._restore_header_state()
        self.setColumnHidden(self._column_index_by_key("audio"), not self._audio_enabled)

    def _restore_header_state(self):
        state = self._settings.value("header_state")
        if state is not None:
            try:
                self.horizontalHeader().restoreState(state)
            except Exception:
                pass

    def _save_header_state(self, *_):
        try:
            self._settings.setValue("header_state", self.horizontalHeader().saveState())
        except Exception:
            pass

    def _empty_row(self) -> dict[str, Any]:
        row = {key: "" for _, key in self.COLUMNS}
        row["full_path"] = ""
        return row

    def _safe_text(self, value: Any) -> str:
        if value is None:
            return ""
        if isinstance(value, bytes):
            try:
                return value.decode("utf-8", "ignore").strip()
            except Exception:
                return ""
        if isinstance(value, (list, tuple)):
            if not value:
                return ""
            return self._safe_text(value[0])
        return str(value).strip()

    def _pair_text(self, value: Any, digits: int = 2, include_total: bool = False) -> str:
        if value is None:
            return ""
        try:
            if isinstance(value, (list, tuple)) and value:
                item = value[0]
                if isinstance(item, (list, tuple)) and len(item) >= 2:
                    first = int(item[0]) if item[0] not in (None, "") else 0
                    second = int(item[1]) if item[1] not in (None, "") else 0
                    if include_total:
                        return f"{first:0{digits}d}/{second:0{digits}d}"
                    return f"{first:0{digits}d}"
        except Exception:
            return ""
        return ""

    def _comment_field(self, comment_raw: Any, key: str) -> str:
        return comment_display_value(comment_raw, key)

    def _read_file_row(self, path: str) -> dict[str, Any]:
        row = self._empty_row()
        row["audio"] = self._audio_cache.get(path, "")
        row["duration"] = self._duration_cache.get(path, "")
        row["filename"] = os.path.basename(path)
        row["full_path"] = path

        if MP4 is None:
            return row

        try:
            tags = MP4(path)
            mp4_tags = tags.tags or {}
        except Exception:
            return row

        def tag(name: str):
            return mp4_tags.get(name, "")

        row["title"] = self._safe_text(tag("©nam"))
        row["album"] = self._safe_text(tag("©alb"))
        row["artist"] = self._safe_text(tag("©ART"))
        row["track"] = self._pair_text(tag("trkn"), digits=2, include_total=True)
        row["release_date"] = self._safe_text(tag("©day"))
        row["disk"] = self._pair_text(tag("disk"), digits=2, include_total=False)
        row["genre"] = self._safe_text(tag("©gen"))

        comment_raw = tag("©cmt")
        row["real_ctime"] = self._comment_field(comment_raw, "real_ctime")
        row["real_mtime"] = self._comment_field(comment_raw, "real_mtime")
        row["after_of_episode"] = self._comment_field(comment_raw, "after_of_episode")
        row["overwrite_1_times"] = self._comment_field(comment_raw, "overwrite_1_times")
        row["overwrite_2_times"] = self._comment_field(comment_raw, "overwrite_2_times")
        row["overwrite_anachronic_times"] = self._comment_field(
            comment_raw, "overwrite_anachronic_times"
        )
        row["overwrite_3_times"] = self._comment_field(comment_raw, "overwrite_3_times")
        row["free_listener_times"] = self._comment_field(comment_raw, "free_listener_times")
        return row

    def invalidate_folder(self, folder_path: str):
        folder_key = os.path.normcase(os.path.abspath(folder_path))
        for cached_folder in tuple(self._folder_cache):
            cached_key = os.path.normcase(os.path.abspath(cached_folder))
            if cached_key == folder_key:
                self._folder_cache.pop(cached_folder, None)

        for cached_path in tuple(self._audio_cache):
            cached_folder = os.path.normcase(
                os.path.abspath(os.path.dirname(cached_path))
            )
            if cached_folder == folder_key:
                self._audio_cache.pop(cached_path, None)

    def load_folder(self, folder_path: str):
        # Every selection invalidates previous row and completion signals.
        self._folder_load_generation += 1
        generation = self._folder_load_generation
        self._pending_folder_scan = None

        active_thread = self._active_folder_scan
        if active_thread is not None and active_thread.isRunning():
            active_thread.requestInterruption()
        elif active_thread is not None:
            self._active_folder_scan = None

        # Duration jobs from the previous folder are no longer useful.
        for thread in tuple(self._duration_threads):
            if thread.isRunning():
                thread.requestInterruption()
        for thread in tuple(self._audio_threads):
            if thread.isRunning():
                thread.requestInterruption()

        self._current_folder = (
            folder_path if folder_path and os.path.isdir(folder_path) else ""
        )
        self.clearSelection()
        self.setCurrentCell(-1, -1)
        self.setRowCount(0)
        self._virtual_file_records.clear()
        self._virtual_file_load_error = ""
        self.row_count_changed.emit(0)
        self._sync_scrollbars()

        if not self._current_folder:
            return

        if self._current_folder in self._folder_cache:
            rows = list(self._folder_cache[self._current_folder])
            QtCore.QTimer.singleShot(
                0,
                lambda g=generation, p=self._current_folder, r=rows:
                    self._append_cached_folder_rows(g, p, r, 0),
            )
            return

        self._pending_folder_scan = (generation, self._current_folder)
        self._start_pending_folder_scan()

    def _append_cached_folder_rows(
        self,
        generation: int,
        folder_path: str,
        rows: list[dict[str, Any]],
        start_index: int,
    ) -> None:
        if (
            generation != self._folder_load_generation
            or folder_path != self._current_folder
        ):
            return

        batch_size = 100
        end_index = min(start_index + batch_size, len(rows))
        for row_data in rows[start_index:end_index]:
            self._append_row_data(row_data)

        self.row_count_changed.emit(self.rowCount())

        if end_index < len(rows):
            QtCore.QTimer.singleShot(
                0,
                lambda g=generation, p=folder_path, r=rows, i=end_index:
                    self._append_cached_folder_rows(g, p, r, i),
            )
            return

        self._finish_folder_load(generation, folder_path, rows, cache_result=False)

    def _start_pending_folder_scan(self) -> None:
        pending = self._pending_folder_scan
        if pending is None:
            return

        active_thread = self._active_folder_scan
        if active_thread is not None and active_thread.isRunning():
            return
        if active_thread is not None:
            self._active_folder_scan = None

        generation, folder_path = pending
        if (
            generation != self._folder_load_generation
            or folder_path != self._current_folder
        ):
            self._pending_folder_scan = None
            return

        self._pending_folder_scan = None
        thread = FolderScanThread(
            generation,
            folder_path,
            self._read_file_row,
            self,
        )
        self._active_folder_scan = thread
        thread.row_ready.connect(self._on_folder_scan_row)
        thread.scan_finished.connect(self._on_folder_scan_finished)
        thread.finished.connect(self._on_folder_scan_thread_finished)
        thread.finished.connect(thread.deleteLater)
        thread.start()

    def _on_folder_scan_row(self, generation: int, row_data: dict[str, Any]) -> None:
        if generation != self._folder_load_generation:
            return

        row_path = row_data.get("full_path", "")
        if row_path:
            row_folder = os.path.normcase(os.path.normpath(os.path.dirname(row_path)))
            current_folder = os.path.normcase(os.path.normpath(self._current_folder))
            if row_folder != current_folder:
                return

        self._append_row_data(row_data)
        self.row_count_changed.emit(self.rowCount())

    def _on_folder_scan_finished(
        self,
        generation: int,
        folder_path: str,
        rows: list[dict[str, Any]],
        cancelled: bool,
    ) -> None:
        if cancelled:
            return
        self._finish_folder_load(generation, folder_path, rows, cache_result=True)

    def _on_folder_scan_thread_finished(self) -> None:
        thread = self.sender()
        if self._active_folder_scan is thread:
            self._active_folder_scan = None
        self._start_pending_folder_scan()

    def _finish_folder_load(
        self,
        generation: int,
        folder_path: str,
        rows: list[dict[str, Any]],
        *,
        cache_result: bool,
    ) -> None:
        if (
            generation != self._folder_load_generation
            or folder_path != self._current_folder
        ):
            return

        if cache_result:
            self._folder_cache[folder_path] = rows

        self._save_header_state()
        self._start_duration_fetch(rows)
        if self._audio_enabled:
            self._start_audio_fetch(rows)

        self._append_virtual_file_rows(generation, folder_path)
        self._maybe_start_virtual_reconciliation(generation, folder_path)
        self._sync_scrollbars()
        self.row_count_changed.emit(self.rowCount())

    def _virtual_file_folder_key(
        self,
        relative_folder: str,
    ) -> str:
        normalized = str(relative_folder or "").replace("\\", "/").strip("/")
        if normalized == ".":
            normalized = ""
        return os.path.normcase(normalized).casefold()

    def _append_virtual_file_record(
        self,
        record: dict[str, Any],
        master_path: Path,
        current_relative_folder: str,
    ) -> None:
        if record.get("status") not in {"pending", "conflict", "matched"}:
            return

        if self._virtual_file_folder_key(
            record.get("relative_folder", "")
        ) != self._virtual_file_folder_key(current_relative_folder):
            return

        record_id = str(record.get("id", "")).strip()
        if not record_id or record_id in self._virtual_file_records:
            return

        row_data = self._empty_row()
        row_data["filename"] = str(record.get("filename", ""))
        metadata = record.get("metadata", {})
        if isinstance(metadata, dict):
            for key, value in metadata.items():
                if key in {column_key for _label, column_key in self.COLUMNS}:
                    row_data[key] = str(value or "")

        row_index = self._append_row_data(
            row_data,
            virtual_file_id=record_id,
        )
        self._virtual_file_records[record_id] = dict(record)

        filename_item = self.item(row_index, self._filename_column())
        if filename_item is not None:
            expected_path = (
                master_path / str(record.get("relative_folder", ""))
                / str(record.get("filename", ""))
            )
            record_status = str(record.get("status", "pending"))
            if record_status == "conflict":
                status_text = "Conflicto de asociación"
            elif record_status == "matched":
                status_text = "Asociado al video real"
            else:
                status_text = "Pendiente de recibir"
            tooltip = (
                f"ARCHIVO FICTICIO — {status_text}\n"
                f"Ruta prevista: {expected_path}\n"
            )
            matched_path = str(record.get("matched_path", "")).strip()
            if matched_path:
                tooltip += f"Video real: {master_path / matched_path}\n"
            metadata_status = str(record.get("metadata_status", "pending"))
            tooltip += f"Aplicación de metadatos: {metadata_status}\n"
            metadata_error = str(record.get("metadata_error", "")).strip()
            if metadata_error:
                tooltip += f"Último error: {metadata_error.splitlines()[0]}\n"
            conflict_reason = str(record.get("conflict_reason", "")).strip()
            if conflict_reason:
                tooltip += f"Motivo: {conflict_reason}\n"
            tooltip += f"ID: {record_id}"
            for column in range(self.columnCount()):
                item = self.item(row_index, column)
                if item is None:
                    continue
                item.setBackground(VIRTUAL_FILE_BACKGROUND)
                item.setForeground(VIRTUAL_FILE_FOREGROUND)
                item.setToolTip(tooltip)

    def _append_virtual_file_rows(
        self,
        generation: int,
        folder_path: str,
    ) -> None:
        if (
            generation != self._folder_load_generation
            or folder_path != self._current_folder
        ):
            return

        year = self._selected_year_full()
        if not year:
            return

        try:
            master_path = find_master_folder(
                year,
                base_root=config.BASE_INTERNAL_ROOT,
            ).expanduser().resolve()
            current_path = Path(folder_path).expanduser().resolve()
            current_relative_folder = current_path.relative_to(
                master_path
            ).as_posix()
            if current_relative_folder == ".":
                current_relative_folder = ""

            stored = load_virtual_files(
                year,
                master_path=master_path,
            )
            records = stored.get("virtual_files", [])
            self._virtual_file_load_error = ""

            for record in records:
                self._append_virtual_file_record(
                    dict(record),
                    master_path,
                    current_relative_folder,
                )
        except Exception as error:
            self._virtual_file_load_error = str(error)

    def _virtual_file_id_for_row(self, row: int) -> str:
        filename_item = self.item(row, self._filename_column())
        if filename_item is None:
            return ""
        value = filename_item.data(VIRTUAL_FILE_ROLE)
        return str(value or "").strip()

    def _is_virtual_file_row(self, row: int) -> bool:
        return bool(self._virtual_file_id_for_row(row))

    def _save_virtual_file_cell(
        self,
        row: int,
        column: int,
        value: str,
    ) -> bool:
        record_id = self._virtual_file_id_for_row(row)
        record = self._virtual_file_records.get(record_id)
        if not record or column < 0 or column >= self.columnCount():
            return False

        key = self.COLUMNS[column][1]
        if key == "audio":
            return False

        try:
            year = self._selected_year_full()
            if not year:
                raise ValueError("No hay un año válido seleccionado.")

            _year, master_path, _folder = self._virtual_file_context()
            stored = load_virtual_files(year, master_path=master_path)
            records = [dict(item) for item in stored["virtual_files"]]
            target = next(
                (item for item in records if item.get("id") == record_id),
                None,
            )
            if target is None:
                raise ValueError(
                    "El archivo ficticio ya no existe en el documento anual."
                )

            if key == "filename":
                if target.get("status") == "matched":
                    raise ValueError(
                        "Esta ficha ya está asociada a un video real. "
                        "No se puede cambiar su nombre desde la reserva vinculada."
                    )
                new_filename = str(value).strip()
                if any(
                    item.get("id") != record_id
                    and str(item.get("filename", "")).casefold()
                    == new_filename.casefold()
                    for item in records
                ):
                    raise ValueError(
                        "Ya existe otro archivo ficticio con ese nombre en el año."
                    )

                expected_folder = (
                    master_path / str(target.get("relative_folder", ""))
                ).resolve()
                expected_folder.relative_to(master_path)
                if (expected_folder / new_filename).exists():
                    raise FileExistsError(
                        "Ya existe un archivo real con el nombre indicado."
                    )
                target["filename"] = new_filename
            else:
                metadata = dict(target.get("metadata", {}))
                normalized_value = str(value).strip()
                if normalized_value:
                    metadata[key] = normalized_value
                else:
                    metadata.pop(key, None)
                target["metadata"] = metadata
                if target.get("status") == "matched":
                    applied_fields = [
                        str(field)
                        for field in target.get("metadata_applied_fields", [])
                        if str(field) != key
                    ]
                    target["metadata_applied_fields"] = applied_fields
                    target["metadata_status"] = "pending"
                    target["metadata_error"] = ""

            save_virtual_files(
                year,
                records,
                master_path=master_path,
            )
        except Exception as error:
            QtWidgets.QMessageBox.warning(
                self,
                "No se pudo actualizar el archivo ficticio",
                str(error),
            )
            return False

        self._virtual_file_records[record_id] = dict(target)
        item = self.item(row, column)
        if item is not None:
            item.setText(
                str(target.get("filename", ""))
                if key == "filename"
                else str(target.get("metadata", {}).get(key, ""))
            )

        expected_path = (
            master_path / str(target.get("relative_folder", ""))
            / str(target.get("filename", ""))
        )
        status_text = (
            "Conflicto de asociación"
            if target.get("status") == "conflict"
            else "Pendiente de recibir"
        )
        tooltip = (
            f"ARCHIVO FICTICIO — {status_text}\n"
            f"Ruta prevista: {expected_path}\n"
        )
        conflict_reason = str(target.get("conflict_reason", "")).strip()
        if conflict_reason:
            tooltip += f"Motivo: {conflict_reason}\n"
        tooltip += f"ID: {record_id}"
        if target.get("status") == "matched":
            tooltip = (
                f"ARCHIVO FICTICIO — Asociado al video real\\n"
                f"Video real: {master_path / str(target.get('matched_path', ''))}\\n"
                f"Aplicación de metadatos: {target.get('metadata_status', 'pending')}\\n"
                f"ID: {record_id}"
            )
        for current_column in range(self.columnCount()):
            current_item = self.item(row, current_column)
            if current_item is not None:
                current_item.setToolTip(tooltip)

        if target.get("status") == "matched" and key != "filename":
            self._start_virtual_metadata_application(
                year,
                master_path,
                [target],
            )
        elif key == "filename":
            self._virtual_reconcile_attempted_years.discard(year)
            self._maybe_start_virtual_reconciliation(
                self._folder_load_generation,
                self._current_folder,
            )
        return True

    def _edit_virtual_file_cell(
        self,
        row: int,
        column: int,
        item: QtWidgets.QTableWidgetItem,
    ) -> None:
        if column < 0 or column >= self.columnCount():
            return

        key = self.COLUMNS[column][1]
        if key == "audio":
            return

        header_item = self.horizontalHeaderItem(column)
        label = header_item.text() if header_item else "Valor"
        value, accepted = QtWidgets.QInputDialog.getText(
            self,
            "Editar archivo ficticio",
            label,
            text=item.text(),
        )
        if not accepted:
            return

        self._save_virtual_file_cell(row, column, value)

    def stop_folder_loading(self) -> None:
        """Cancel folder and cached-row loading before the table is destroyed."""
        self._folder_load_generation += 1
        self._pending_folder_scan = None

        thread = self._active_folder_scan
        if thread is not None and thread.isRunning():
            thread.requestInterruption()
            thread.wait()

        self._active_folder_scan = None

        virtual_metadata_thread = self._virtual_metadata_apply_thread
        if virtual_metadata_thread is not None and virtual_metadata_thread.isRunning():
            virtual_metadata_thread.requestInterruption()
            virtual_metadata_thread.wait()
        self._virtual_metadata_apply_thread = None

        audio_threads = tuple(self._audio_threads)
        for audio_thread in audio_threads:
            if audio_thread.isRunning():
                audio_thread.requestInterruption()
        for audio_thread in audio_threads:
            if audio_thread.isRunning():
                audio_thread.wait()

    def _append_row_data(
        self,
        row_data: dict[str, Any],
        *,
        virtual_file_id: str = "",
    ) -> int:
        path = self._safe_text(row_data.get("full_path", ""))
        if self._audio_enabled and path in self._audio_cache:
            row_data["audio"] = self._audio_cache[path]

        row_index = self.rowCount()
        self.insertRow(row_index)

        for column, (_, key) in enumerate(self.COLUMNS):
            item = QtWidgets.QTableWidgetItem(row_data.get(key, ""))
            item.setFlags(item.flags() & ~QtCore.Qt.ItemFlag.ItemIsEditable)
            item.setData(
                QtCore.Qt.ItemDataRole.UserRole,
                row_data.get("full_path", "") if key == "filename" else row_data.get(key, ""),
            )
            if virtual_file_id:
                item.setData(VIRTUAL_FILE_ROLE, virtual_file_id)
            self.setItem(row_index, column, item)

        if virtual_file_id:
            for column in range(self.columnCount()):
                item = self.item(row_index, column)
                if item is not None:
                    item.setBackground(VIRTUAL_FILE_BACKGROUND)
                    item.setForeground(VIRTUAL_FILE_FOREGROUND)
        return row_index

    def _sync_scrollbars(self):
        self.setVerticalScrollBarPolicy(
            QtCore.Qt.ScrollBarPolicy.ScrollBarAsNeeded if self.rowCount() > 0
            else QtCore.Qt.ScrollBarPolicy.ScrollBarAlwaysOff
        )
        self.setHorizontalScrollBarPolicy(
            QtCore.Qt.ScrollBarPolicy.ScrollBarAsNeeded if self.columnCount() > 0
            else QtCore.Qt.ScrollBarPolicy.ScrollBarAlwaysOff
        )

    def set_progress_widgets(self, progress_bar, progress_label):
        self.progress_bar = progress_bar
        self.progress_label = progress_label

    def current_file_path(self) -> str:
        row = self.currentRow()
        if row < 0:
            return ""
        item = self.item(row, self._filename_column())
        return self._safe_text(item.data(QtCore.Qt.ItemDataRole.UserRole) if item else "")

    def current_folder_path(self) -> str:
        return self._safe_text(getattr(self, "_current_folder", ""))

    def copy_to_clipboard(self, text: str):
        QtWidgets.QApplication.clipboard().setText(text)

    def _tab_join_rows(self, rows: list[list[str]]) -> str:
        return "\n".join("\t".join(row) for row in rows)

    def copy_current_cell(self):
        item = self.currentItem()
        self.copy_to_clipboard(item.text() if item else "")

    def copy_current_row(self):
        row = self.currentRow()
        if row < 0:
            self.copy_to_clipboard("")
            return
        values = [self.item(row, c).text() if self.item(row, c) else "" for c in range(self.columnCount())]
        self.copy_to_clipboard("\t".join(values))

    def copy_column(self, column: int, include_header: bool = True):
        if column < 0 or column >= self.columnCount():
            return
        values = []
        if include_header:
            values.append([self.horizontalHeaderItem(column).text() if self.horizontalHeaderItem(column) else ""])
        for row in range(self.rowCount()):
            item = self.item(row, column)
            values.append([item.text() if item else ""])
        self.copy_to_clipboard(self._tab_join_rows(values))

    def copy_all(self, include_headers: bool = True):
        rows = []
        if include_headers:
            rows.append([self.horizontalHeaderItem(c).text() if self.horizontalHeaderItem(c) else "" for c in range(self.columnCount())])
        for r in range(self.rowCount()):
            rows.append([self.item(r, c).text() if self.item(r, c) else "" for c in range(self.columnCount())])
        self.copy_to_clipboard(self._tab_join_rows(rows))

    def _path_for_row(self, row: int) -> str:
        item = self.item(row, self._filename_column())
        return self._safe_text(item.data(QtCore.Qt.ItemDataRole.UserRole) if item else "")

    def _track_column_index(self) -> int:
        for index, (_, key) in enumerate(self.COLUMNS):
            if key == "track":
                return index
        return -1

    def _track_number_from_text(self, text: str) -> int | None:
        raw = self._safe_text(text)
        if not raw:
            return None
        head = raw.split("/", 1)[0].strip()
        if not head.isdigit():
            return None
        value = int(head)
        return value if value > 0 else None

    def _track_number_from_row(self, row: int) -> int | None:
        track_col = self._track_column_index()
        if track_col < 0:
            return None
        item = self.item(row, track_col)
        return self._track_number_from_text(item.text() if item else "")

    def _used_track_numbers(self, exclude_row: int | None = None) -> set[int]:
        used: set[int] = set()
        track_col = self._track_column_index()
        if track_col < 0:
            return used

        for row in range(self.rowCount()):
            if exclude_row is not None and row == exclude_row:
                continue
            number = self._track_number_from_row(row)
            if number is not None:
                used.add(number)

        return used
        
    def _set_track_number(self, row: int, number: int, total: int | None = None) -> None:
        total = total if total is not None and total > 0 else self.rowCount()
        track_col = self._track_column_index()
        if track_col < 0 or total <= 0:
            return
        self._save_row_updates(row, {track_col: f"{number:02d}/{total:02d}"})

    def _revoke_track_number(self, row: int) -> None:
        track_col = self._track_column_index()
        if track_col < 0:
            return
        self._save_row_updates(row, {track_col: ""})

    def _assign_remaining_track_numbers(self, total_override: int | None = None) -> None:
        row_total = self.rowCount()
        track_col = self._track_column_index()
        if track_col < 0 or row_total <= 0:
            return

        total = (
            total_override
            if total_override is not None and total_override > 0
            else row_total
        )
        if total < row_total:
            QtWidgets.QMessageBox.warning(
                self,
                "Numeración de pistas",
                (
                    f"El total indicado ({total}) no puede ser menor que "
                    f"la cantidad de filas ({row_total})."
                ),
            )
            return

        updates_by_row = {
            row: {track_col: f"{row + 1:02d}/{total:02d}"}
            for row in range(row_total)
        }
        self._apply_bulk_updates_to_mixed_rows(
            updates_by_row,
            "Numerar toda la columna Track",
            (
                "Se asignará la numeración según el orden actual de la tabla. "
                "Los números distintos se reemplazarán y los que ya coincidan se omitirán."
            ),
        )

    def _assign_remaining_track_numbers_custom_total(self) -> None:
        current_total = self.rowCount() if self.rowCount() > 0 else 1
        total, ok = QtWidgets.QInputDialog.getInt(
            self,
            "Diferent Total Tracks",
            "Total Tracks:",
            current_total,
            max(1, self.rowCount()),
            99999,
            1,
        )
        if not ok:
            return

        self._assign_remaining_track_numbers(total)

    def _foreign_comment_summary_text(self, entries: list[tuple[str, str]]) -> str:
        blocks = []
        for path, text in entries:
            name = os.path.basename(path) if path else ""
            blocks.append(f"Archivo: {name}\nRuta: {path}\n\n{text}")
        return ("\n" + ("-" * 72) + "\n").join(blocks)

    def _show_foreign_comment_summary(self, entries: list[tuple[str, str]]) -> bool:
        if not entries:
            return True
        dlg = ForeignCommentSummaryDialog(self, self._foreign_comment_summary_text(entries))
        return dlg.exec() == QtWidgets.QDialog.DialogCode.Accepted

    def _foreign_comment_resolution(
        self,
        path: str,
        foreign_entries: list[tuple[str, str]],
        collecting_all: bool,
        *,
        batch_mode: bool = False,
    ) -> tuple[bool, bool, bool]:
        status, existing_text = comment_status_from_path(path)
        if status != "foreign":
            return True, collecting_all, False

        if batch_mode and collecting_all:
            foreign_entries.append((path, existing_text))
            return True, collecting_all, True

        dlg = ForeignCommentDialog(self, existing_text)
        if dlg.exec() != QtWidgets.QDialog.DialogCode.Accepted:
            return False, collecting_all, False

        choice = getattr(dlg, "choice", "yes")
        if choice == "no_all":
            return False, collecting_all, False

        if batch_mode and choice == "yes_all":
            foreign_entries.append((path, existing_text))
            return True, True, True

        return True, collecting_all, True

    def _confirm_bulk_operation(
        self,
        title: str,
        description: str,
        affected_count: int,
    ) -> bool:
        """Ask for confirmation only when an operation will modify multiple files."""
        if affected_count <= 1:
            return True

        reply = QtWidgets.QMessageBox.question(
            self,
            title,
            f"{description}\n\nSe modificarán {affected_count} archivos. ¿Deseas continuar?",
            QtWidgets.QMessageBox.StandardButton.Yes
            | QtWidgets.QMessageBox.StandardButton.No,
            QtWidgets.QMessageBox.StandardButton.No,
        )
        return reply == QtWidgets.QMessageBox.StandardButton.Yes

    def _add_track_context_menu(self, menu: QtWidgets.QMenu, row: int) -> None:
        total = self.rowCount()
        if total <= 0:
            return

        track_menu = menu.addMenu("Track (EpNum)")
        set_menu = track_menu.addMenu("Establecer numero de pista")
        used_numbers = self._used_track_numbers()

        for start in range(1, total + 1, 10):
            end = min(start + 9, total)
            block_menu = set_menu.addMenu(f"{start:02d}-{end:02d}")

            for number in range(start, end + 1):
                action = block_menu.addAction(f"{number:02d}/{total:02d}")
                if number in used_numbers:
                    action.setEnabled(False)
                    action.setToolTip("Este número ya está asignado a otra pista")
                    continue
                action.triggered.connect(
                    lambda _checked=False, n=number, r=row: self._set_track_number(r, n)
                )

        track_menu.addAction(
            "Aplicar numeración a toda la columna",
            self._assign_remaining_track_numbers,
        )
        track_menu.addAction(
            "Revocar numero de pista",
            lambda _checked=False, r=row: self._revoke_track_number(r),
        )
        track_menu.addAction(
            "Aplicar numeración a toda la columna con total diferente",
            lambda _checked=False: self._assign_remaining_track_numbers_custom_total(),
        )

    def _parse_clipboard_matrix(self) -> list[list[str]]:
        text = QtWidgets.QApplication.clipboard().text()
        if not text:
            return []

        normalized = text.replace("\r\n", "\n").replace("\r", "\n")
        lines = normalized.split("\n")
        if lines and lines[-1] == "":
            lines.pop()

        if not lines:
            return []

        return [line.split("\t") for line in lines]

    def _filesystem_timestamp_text(self, path: str, kind: str) -> str:
        try:
            st = os.stat(path)
            ts = st.st_ctime if kind == "ctime" else st.st_mtime
            return datetime.datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M:%S")
        except Exception:
            return ""

    def _run_metadata_jobs(self, jobs: list[MetadataSaveJob]) -> None:
        if not jobs:
            return
        
        slow_jobs = [job for job in jobs if job.path]
        if slow_jobs and self.progress_label is not None:
            self.progress_label.setText(
                f"Preparando... {len(slow_jobs)} archivo(s)"
            )
        
        thread = MetadataSaveThread(jobs, self)
        thread.job_started.connect(self._on_metadata_job_started)
        thread.progress.connect(self._on_metadata_progress)
        updates_by_row = {job.row: job.updates for job in jobs}
        thread.row_saved.connect(
            lambda r, p, ok, u=updates_by_row: (
                self._apply_saved_updates_to_row(r, p, u.get(r, {}))
                if ok else None
            )
        )
        self._on_metadata_job_started(
            1,
            len(jobs),
            jobs[0].path,
            False,
        )        
        thread.finished.connect(thread.deleteLater)

        if not hasattr(self, "_metadata_threads"):
            self._metadata_threads = []

        self._metadata_threads.append(thread)
        thread.finished.connect(
            lambda t=thread: self._metadata_threads.remove(t)
            if t in self._metadata_threads
            else None
        )
        thread.start()

    def _save_filesystem_times_from_column(self, target_key: str) -> None:
        if self.rowCount() <= 0:
            return

        ts_kind = "ctime" if target_key == "real_ctime" else "mtime"

        jobs: list[MetadataSaveJob] = []
        for row in range(self.rowCount()):
            path = self._path_for_row(row)
            if not path or not os.path.exists(path):
                continue

            value = self._filesystem_timestamp_text(path, ts_kind)
            if not value:
                continue

            jobs.append(
                MetadataSaveJob(
                    row=row,
                    path=path,
                    updates={target_key: value},
                    replace_foreign_comments=False,
                )
            )

        if not jobs or not self._confirm_bulk_operation(
            "Obtener y pegar ctime" if target_key == "real_ctime" else "Obtener y pegar mtime",
            "Se copiará la fecha del sistema de archivos a la columna correspondiente.",
            len(jobs),
        ):
            return

        foreign_entries: list[tuple[str, str]] = []
        collecting_all = False
        for job in jobs:
            can_continue, collecting_all, replace_foreign = self._foreign_comment_resolution(
                job.path,
                foreign_entries,
                collecting_all,
                batch_mode=True,
            )
            if not can_continue:
                return
            job.replace_foreign_comments = replace_foreign

        if not self._show_foreign_comment_summary(foreign_entries):
            return

        self._run_metadata_jobs(jobs)

    def _reset_metadata_progress(self) -> None:
        if self.progress_bar is not None:
            self.progress_bar.setRange(0, 100)
            self.progress_bar.setValue(0)
        if self.progress_label is not None:
            self.progress_label.setText("0/0")

    def _refresh_row_from_disk(self, row: int, path: str):
        folder = os.path.dirname(path)
        row_data = self._read_file_row(path)

        if folder in self._folder_cache:
            cached_rows = self._folder_cache[folder]
            for i, cached in enumerate(cached_rows):
                if cached.get("full_path") == path:
                    cached_rows[i] = row_data
                    break

        for column, (_, key) in enumerate(self.COLUMNS):
            item = self.item(row, column)
            if item is None:
                item = QtWidgets.QTableWidgetItem()
                item.setFlags(item.flags() & ~QtCore.Qt.ItemFlag.ItemIsEditable)
                self.setItem(row, column, item)

            value = str(row_data.get(key, ""))
            if key == "duration" and not value and item.text():
                value = item.text()

            item.setText(value)

            if key == "filename":
                item.setData(
                    QtCore.Qt.ItemDataRole.UserRole,
                    row_data.get("full_path", ""),
                )

    def _apply_saved_updates_to_row(self, row: int, path: str, updates_by_key: dict[str, str]) -> None:
        folder = os.path.dirname(path)

        if folder in self._folder_cache:
            cached_rows = self._folder_cache[folder]
            for cached in cached_rows:
                if cached.get("full_path") == path:
                    cached.update(updates_by_key)
                    cached["filename"] = os.path.basename(path)
                    cached["full_path"] = path
                    break

        for column, (_, key) in enumerate(self.COLUMNS):
            item = self.item(row, column)
            if item is None:
                item = QtWidgets.QTableWidgetItem()
                item.setFlags(item.flags() & ~QtCore.Qt.ItemFlag.ItemIsEditable)
                self.setItem(row, column, item)

            if key == "filename":
                item.setText(os.path.basename(path))
                item.setData(QtCore.Qt.ItemDataRole.UserRole, path)
                continue

            if key in updates_by_key:
                item.setText(str(updates_by_key[key]))

    def _save_row_updates(self, row: int, updates_by_column: dict[int, str]) -> bool:
        if self._is_virtual_file_row(row):
            saved = False
            for column, value in updates_by_column.items():
                if 0 <= column < self.columnCount():
                    key = self.COLUMNS[column][1]
                    if key in ("audio", "duration"):
                        continue
                    saved = self._save_virtual_file_cell(
                        row,
                        column,
                        str(value),
                    ) or saved
            return saved

        path = self._path_for_row(row)
        if not path or not os.path.exists(path):
            return False

        updates_by_key: dict[str, str] = {}
        for column, value in updates_by_column.items():
            if 0 <= column < self.columnCount():
                key = self.COLUMNS[column][1]
                if key in ("audio", "duration"):
                    continue
                updates_by_key[key] = value

        if not updates_by_key:
            return False

        replace_foreign = False

        if any(key in COMMENT_KEYS for key in updates_by_key):
            status, existing_text = comment_status_from_path(path)

            if status == "foreign":
                dlg = ForeignCommentDialog(self, existing_text)

                if dlg.exec() != QtWidgets.QDialog.DialogCode.Accepted:
                    return False

                replace_foreign = True

        job = MetadataSaveJob(
            row=row,
            path=path,
            updates=updates_by_key,
            replace_foreign_comments=replace_foreign,
        )

        thread = MetadataSaveThread([job], self)
        thread.job_started.connect(self._on_metadata_job_started)
        thread.progress.connect(self._on_metadata_progress)
        thread.row_saved.connect(
            lambda r, p, ok, u=updates_by_key: (
                self._apply_saved_updates_to_row(r, p, u)
                if ok else None
            )
        )
        self._on_metadata_job_started(
            1,
            1,
            path,
            False,
        )
        thread.finished.connect(thread.deleteLater)

        if not hasattr(self, "_metadata_threads"):
            self._metadata_threads = []

        self._metadata_threads.append(thread)

        thread.finished.connect(
            lambda t=thread: self._metadata_threads.remove(t)
            if t in self._metadata_threads
            else None
        )

        thread.start()

        return True

    def _on_metadata_job_started(self, current: int,total: int,
                                path: str, moov_front: bool,):
        self._moov_front_cache = getattr(self, "_moov_front_cache", {})
        self._moov_front_cache[path] = moov_front
        
        if self.progress_bar is not None:
            self.progress_bar.setMaximum(total)
            self.progress_bar.setValue(max(0, current - 1))

        if self.progress_label is not None:
            filename = os.path.basename(path)
            if moov_front:
                self.progress_label.setText(f"Procesando {current}/{total} - {filename}")
            else:
                self.progress_label.setText(
                    f"Procesando (no moov) {current}/{total} - {filename}"
                )

        if self._progress_reset_timer.isActive():
            self._progress_reset_timer.stop()

    def edit_current_cell(self):
        item = self.currentItem()
        row = self.currentRow()
        column = self.currentColumn()
        if item is None or row < 0 or column < 0 or column >= self.columnCount():
            return

        key = self.COLUMNS[column][1]
        is_virtual = self._is_virtual_file_row(row)
        if key == "audio" or (key == "duration" and not is_virtual):
            return

        if is_virtual:
            self._edit_virtual_file_cell(row, column, item)
            return

        path = self._path_for_row(row)
        if not path:
            return

        key = self.COLUMNS[column][1]
        if key in COMMENT_KEYS:
            status, existing_text = comment_status_from_path(path)
            if status == "foreign":
                dlg = ForeignCommentDialog(self, existing_text)
                if dlg.exec() != QtWidgets.QDialog.DialogCode.Accepted:
                    return

        header_item = self.horizontalHeaderItem(column)
        label = header_item.text() if header_item else "Valor"
        value, ok = QtWidgets.QInputDialog.getText(
            self,
            "Editar esta celda",
            label,
            text=item.text(),
        )
        if not ok:
            return

        self._save_row_updates(row, {column: value})

    def paste_from_current_cell(self):
        row = self.currentRow()
        column = self.currentColumn()
        if row < 0 or column < 0 or self._is_virtual_file_row(row):
            return
        self._paste_from_start(row, column)


    def _paste_from_start(self, start_row: int, start_col: int):
        matrix = self._parse_clipboard_matrix()
        if not matrix:
            return

        jobs = []
        for r_off, src_row in enumerate(matrix):
            target_row = start_row + r_off
            if target_row >= self.rowCount():
                break

            path = self._path_for_row(target_row)
            if not path:
                continue

            updates_by_key = {}
            for c_off, value in enumerate(src_row):
                target_col = start_col + c_off
                if target_col >= self.columnCount():
                    break
                key = self.COLUMNS[target_col][1]
                if key not in ("audio", "duration"):
                    updates_by_key[key] = value

            if updates_by_key:
                jobs.append(
                    MetadataSaveJob(
                        row=target_row,
                        path=path,
                        updates=updates_by_key,
                        replace_foreign_comments=False,
                    )
                )

        if not jobs or not self._confirm_bulk_operation(
            "Pegar datos desde esta celda",
            "Se aplicarán los datos del portapapeles a las filas correspondientes.",
            len(jobs),
        ):
            return

        foreign_entries: list[tuple[str, str]] = []
        collecting_all = False
        comment_columns = {
            "real_ctime",
            "real_mtime",
            "after_of_episode",
            "overwrite_1_times",
            "overwrite_2_times",
            "overwrite_3_times",
            "free_listener_times",
        }
        for job in jobs:
            if not any(key in comment_columns for key in job.updates):
                continue
            can_continue, collecting_all, replace_foreign = self._foreign_comment_resolution(
                job.path,
                foreign_entries,
                collecting_all,
                batch_mode=True,
            )
            if not can_continue:
                return
            job.replace_foreign_comments = replace_foreign

        if not self._show_foreign_comment_summary(foreign_entries):
            return

        thread = MetadataSaveThread(jobs, self)
        thread.job_started.connect(self._on_metadata_job_started)
        thread.progress.connect(self._on_metadata_progress)

        thread.row_saved.connect(
            lambda r, p, ok: (
                self._refresh_row_from_disk(r, p)
                if ok else None
            )
        )
        
        self._on_metadata_job_started(
            1,
            len(jobs),
            jobs[0].path,
            False,
        )

        thread.finished.connect(thread.deleteLater)

        if not hasattr(self, "_metadata_threads"):
            self._metadata_threads = []

        self._metadata_threads.append(thread)

        thread.finished.connect(
            lambda t=thread: self._metadata_threads.remove(t)
            if t in self._metadata_threads
            else None
        )

        thread.start()

    def _on_metadata_progress(self, current: int, total: int, path: str):
        if self.progress_bar is not None:
            self.progress_bar.setMaximum(total)
            self.progress_bar.setValue(current)

        if self.progress_label is not None:
            filename = os.path.basename(path)
            moov_front = getattr(self, "_moov_front_cache", {}).get(path, True)
            note = "" if moov_front else "no moov;" 
            self.progress_label.setText(f"{note} {current}/{total} - {filename}")

        if current >= total and total > 0:
            self._progress_reset_timer.start(10000)
        elif self._progress_reset_timer.isActive():
            self._progress_reset_timer.stop()

    def resize_column_to_content(self, column: int):
        if 0 <= column < self.columnCount():
            self.resizeColumnToContents(column)

    def resize_all_columns_to_content(self):
        for column in range(self.columnCount()):
            self.resizeColumnToContents(column)

    def _virtual_file_context(self) -> tuple[str, Path, str]:
        """Resolve the active year, master directory and expected file folder."""
        year = self._selected_year_full()
        if not year:
            raise ValueError("No hay un año válido seleccionado.")

        master_path = find_master_folder(
            year,
            base_root=config.BASE_INTERNAL_ROOT,
        ).expanduser().resolve()
        current_folder = Path(self._current_folder).expanduser().resolve()

        if not current_folder.is_dir():
            raise FileNotFoundError(
                "La carpeta mostrada en la tabla ya no existe."
            )

        try:
            relative_folder = current_folder.relative_to(master_path).as_posix()
        except ValueError as error:
            raise ValueError(
                "La carpeta mostrada en la tabla no pertenece al master "
                "del año activo."
            ) from error

        if relative_folder == ".":
            relative_folder = ""

        return year, master_path, relative_folder

    def _last_video_filename_base(
        self,
        folder_path: str,
        relative_folder: str = "",
        virtual_records: list[dict[str, Any]] | None = None,
    ) -> str:
        """Return the last real or virtual video name using the table's natural sort."""
        allowed_extensions = {
            ".mp4", ".m4v", ".mov", ".mkv", ".avi", ".wmv", ".flv"
        }
        filenames: list[str] = []
        try:
            with os.scandir(folder_path) as scan:
                filenames.extend(
                    entry.name
                    for entry in scan
                    if entry.is_file()
                    and os.path.splitext(entry.name)[1].lower()
                    in allowed_extensions
                )
        except OSError:
            pass

        current_relative = str(relative_folder or "").replace("\\", "/").strip("/")
        for record in virtual_records or []:
            record_relative = (
                str(record.get("relative_folder", "") or "")
                .replace("\\", "/")
                .strip("/")
            )
            if record_relative.casefold() != current_relative.casefold():
                continue

            filename = str(record.get("filename", "") or "").strip()
            if os.path.splitext(filename)[1].lower() in allowed_extensions:
                filenames.append(filename)

        if not filenames:
            return ""

        sort_key = windows_sort_key()
        filenames.sort(key=sort_key)
        return Path(filenames[-1]).stem

    def create_virtual_file(self) -> None:
        """Create a pending virtual file without discarding the dialog on validation errors."""
        try:
            year, master_path, relative_folder = self._virtual_file_context()
            virtual_records = list(
                load_virtual_files(
                    year,
                    master_path=master_path,
                )["virtual_files"]
            )
        except Exception as error:
            QtWidgets.QMessageBox.warning(
                self,
                "Crear archivo ficticio",
                str(error),
            )
            return

        dialog = VirtualFileDialog(
            year,
            relative_folder=relative_folder,
            last_filename_base=self._last_video_filename_base(
                self._current_folder,
                relative_folder,
                virtual_records,
            ),
            parent=self,
        )

        while dialog.exec() == QtWidgets.QDialog.DialogCode.Accepted:
            record = dialog.virtual_file_record()
            try:
                destination_folder = (
                    master_path / record["relative_folder"]
                ).resolve()
                try:
                    destination_folder.relative_to(master_path)
                except ValueError as error:
                    raise ValueError(
                        "La carpeta prevista sale del directorio master."
                    ) from error

                destination_path = destination_folder / record["filename"]
                if destination_path.exists():
                    raise FileExistsError(
                        "Ya existe un video real con ese nombre en la carpeta prevista. "
                        "Corrige el nombre o cancela para trabajar con el archivo existente."
                    )

                stored = load_virtual_files(
                    year,
                    master_path=master_path,
                )
                records = [dict(item) for item in stored["virtual_files"]]
                filename_key = record["filename"].casefold()
                duplicate = next(
                    (
                        existing
                        for existing in records
                        if str(existing.get("filename", "")).casefold()
                        == filename_key
                    ),
                    None,
                )
                if duplicate is not None:
                    duplicate_status = str(duplicate.get("status", "pending"))
                    duplicate_location = str(
                        duplicate.get("relative_folder", "") or "master"
                    )
                    raise ValueError(
                        f"Ya existe una ficha ficticia con el nombre "
                        f"'{record['filename']}' en {duplicate_location} "
                        f"(estado: {duplicate_status}). "
                        "No se cerró el diálogo: cambia el nombre para crear "
                        "otra ficha o cancela y edita la fila ya existente."
                    )

                records.append(record)
                markdown_path = save_virtual_files(
                    year,
                    records,
                    master_path=master_path,
                )
            except (ValueError, FileExistsError) as error:
                QtWidgets.QMessageBox.warning(
                    dialog,
                    "No se puede crear la ficha ficticia",
                    str(error),
                )
                dialog.filename_edit.setFocus()
                dialog.filename_edit.selectAll()
                continue
            except Exception as error:
                QtWidgets.QMessageBox.critical(
                    dialog,
                    "No se pudo guardar la ficha ficticia",
                    (
                        f"{error}\n\n"
                        "El diálogo permanece abierto para que puedas corregir "
                        "los datos o reintentar el guardado."
                    ),
                )
                dialog.filename_edit.setFocus()
                continue

            self._append_virtual_file_record(
                record,
                master_path,
                relative_folder,
            )
            self._sync_scrollbars()
            self.row_count_changed.emit(self.rowCount())
            self._virtual_reconcile_attempted_years.discard(year)
            self._maybe_start_virtual_reconciliation(
                self._folder_load_generation,
                self._current_folder,
            )

            QtWidgets.QMessageBox.information(
                self,
                "Archivo ficticio creado",
                (
                    f"Se guardó '{record['filename']}' como archivo pendiente.\n\n"
                    f"Documento: {markdown_path}"
                ),
            )
            return


    def _start_virtual_metadata_application(
        self,
        year: str,
        master_path: Path,
        records: list[dict[str, Any]],
    ) -> None:
        """Apply reserved metadata to newly matched files in a worker thread."""
        for record in records:
            record_id = str(record.get("id", ""))
            if (
                not record_id
                or record.get("status") != "matched"
                or record.get("metadata_status", "pending")
                in {"applied", "unsupported"}
            ):
                continue
            self._virtual_metadata_pending_records[record_id] = (
                str(year),
                Path(master_path),
                dict(record),
            )

        current = self._virtual_metadata_apply_thread
        if current is not None and current.isRunning():
            return

        pending = list(self._virtual_metadata_pending_records.values())
        if not pending:
            return

        self._virtual_metadata_pending_records.clear()
        active_year, active_master, _first_record = pending[0]
        active = [
            record
            for queued_year, queued_master, record in pending
            if queued_year == active_year
            and os.path.normcase(str(queued_master)) == os.path.normcase(str(active_master))
        ]
        worker = VirtualFileMetadataApplyThread(
            active_year,
            str(active_master),
            active,
            self,
        )
        self._virtual_metadata_apply_year = active_year
        self._virtual_metadata_apply_master_path = str(active_master)
        worker.progress.connect(self._on_virtual_metadata_apply_progress)
        worker.completed.connect(self._on_virtual_metadata_apply_completed)
        worker.finished.connect(self._on_virtual_metadata_worker_finished)
        worker.finished.connect(worker.deleteLater)
        self._virtual_metadata_apply_thread = worker
        worker.start()

    @QtCore.pyqtSlot()
    def _on_virtual_metadata_worker_finished(self) -> None:
        current = self.sender()
        if self._virtual_metadata_apply_thread is current:
            self._virtual_metadata_apply_thread = None
            self._virtual_metadata_apply_year = ""
            self._virtual_metadata_apply_master_path = ""
        if self._virtual_metadata_pending_records:
            queued = list(self._virtual_metadata_pending_records.values())
            first_year, first_master, _record = queued[0]
            self._start_virtual_metadata_application(
                first_year,
                first_master,
                [record for _year, _master, record in queued],
            )

    @QtCore.pyqtSlot(int, int, str)
    def _on_virtual_metadata_apply_progress(
        self,
        index: int,
        total: int,
        filename: str,
    ) -> None:
        if self.progress_bar is not None:
            self.progress_bar.setMaximum(max(1, total))
            self.progress_bar.setValue(index)
        if self.progress_label is not None:
            self.progress_label.setText(
                f"Aplicando metadatos reservados ({index}/{total}) "
                f"{filename}"
            )

    @QtCore.pyqtSlot(object)
    def _on_virtual_metadata_apply_completed(self, report: object) -> None:
        if not isinstance(report, dict):
            return

        counts = {
            key: len(report.get(key, []))
            for key in (
                "applied", "partial", "blocked", "unsupported", "failed"
            )
        }
        updated_items = (
            report.get("applied", [])
            + report.get("partial", [])
        )
        for item in updated_items:
            relative_path = str(item.get("path", "")).replace("\\", "/")
            if relative_path:
                absolute_path = Path(self._current_folder)
                try:
                    absolute_path = (
                        Path(self._virtual_metadata_apply_master_path).resolve()
                        / relative_path
                    )
                    self.invalidate_folder(str(absolute_path.parent))
                except Exception:
                    pass

        if self._current_folder:
            current_folder = self._current_folder
            self.load_folder(current_folder)

        details = [
            f"Aplicados: {counts['applied']}",
            f"Parciales: {counts['partial']}",
            f"Bloqueados por comentarios ajenos: {counts['blocked']}",
            f"Formato no compatible: {counts['unsupported']}",
            f"Errores: {counts['failed']}",
        ]
        for category in ("partial", "blocked", "unsupported", "failed"):
            for item in report.get(category, [])[:5]:
                reason = str(item.get("reason", "")).strip()
                filename = str(item.get("filename", "")).strip()
                if reason:
                    details.append(f"{filename}: {reason}")
                if category == "failed":
                    error_traceback = str(item.get("traceback", "")).strip()
                    if error_traceback:
                        details.append(error_traceback)

        has_issues = any(
            counts[key]
            for key in ("partial", "blocked", "unsupported", "failed")
        )
        if has_issues:
            dialog = QtWidgets.QDialog(self)
            dialog.setWindowTitle("Resultado de metadatos reservados")
            dialog.setMinimumSize(760, 480)
            layout = QtWidgets.QVBoxLayout(dialog)

            summary = QtWidgets.QLabel(
                "La ficha se conservó. Los campos que no pudieron aplicarse "
                "siguen pendientes y pueden corregirse desde su fila."
            )
            summary.setWordWrap(True)
            layout.addWidget(summary)

            totals = QtWidgets.QLabel(" · ".join(details[:5]))
            totals.setWordWrap(True)
            layout.addWidget(totals)

            detail_text = QtWidgets.QPlainTextEdit()
            detail_text.setReadOnly(True)
            detail_text.setPlainText("\n".join(details[5:]))
            detail_text.setLineWrapMode(
                QtWidgets.QPlainTextEdit.LineWrapMode.NoWrap
            )
            layout.addWidget(detail_text, 1)

            buttons = QtWidgets.QHBoxLayout()
            buttons.addStretch(1)
            copy_button = QtWidgets.QPushButton("Copiar detalles")
            copy_button.clicked.connect(
                lambda: QtWidgets.QApplication.clipboard().setText(
                    detail_text.toPlainText()
                )
            )
            close_button = QtWidgets.QPushButton("Cerrar")
            close_button.clicked.connect(dialog.accept)
            buttons.addWidget(copy_button)
            buttons.addWidget(close_button)
            layout.addLayout(buttons)
            dialog.exec()
        elif any(counts.values()):
            QtWidgets.QMessageBox.information(
                self,
                "Metadatos reservados aplicados",
                "\n".join(details),
            )

    def _maybe_start_virtual_reconciliation(
        self,
        generation: int,
        folder_path: str,
    ) -> None:
        """Run annual matching once in the background when a master folder opens."""
        if (
            generation != self._folder_load_generation
            or folder_path != self._current_folder
        ):
            return

        try:
            year, master_path, _relative_folder = self._virtual_file_context()
        except Exception:
            return

        if year in self._virtual_reconcile_attempted_years:
            return

        self._virtual_reconcile_attempted_years.add(year)
        try:
            stored = load_virtual_files(year, master_path=master_path)
            records = [
                dict(item)
                for item in stored.get("virtual_files", [])
                if isinstance(item, dict)
            ]
        except Exception as error:
            self._virtual_reconcile_attempted_years.discard(year)
            if self.progress_label is not None:
                self.progress_label.setText(
                    f"No se pudieron leer las fichas ficticias: {error}"
                )
            return

        if not records:
            return

        matched_needing_application = [
            record
            for record in records
            if record.get("status") == "matched"
            and record.get("metadata_status", "pending")
            not in {"applied", "unsupported"}
        ]
        has_unmatched_records = any(
            record.get("status") in {"pending", "conflict"}
            for record in records
        )
        if has_unmatched_records:
            self._start_virtual_reconciliation_worker(
                year,
                master_path,
                automatic=True,
            )
            return

        self._refresh_virtual_file_rows(records, master_path)
        if matched_needing_application:
            self._start_virtual_metadata_application(
                year,
                master_path,
                matched_needing_application,
            )

    def _start_virtual_reconciliation_worker(
        self,
        year: str,
        master_path: Path,
        *,
        automatic: bool,
    ) -> None:
        current = self._virtual_reconcile_thread
        if current is not None and current.isRunning():
            if not automatic:
                QtWidgets.QMessageBox.information(
                    self,
                    "Buscar videos reales",
                    "La búsqueda anual ya está en curso.",
                )
            return

        worker = VirtualFileReconcileThread(
            year,
            str(master_path),
            str(config.BASE_INTERNAL_ROOT),
            self,
        )
        worker._frameetude_automatic = automatic
        worker.progress.connect(self._on_virtual_reconciliation_progress)
        worker._frameetude_year = str(year)
        worker.completed.connect(self._on_virtual_reconciliation_completed)
        worker.finished.connect(
            lambda current=worker: setattr(
                self,
                "_virtual_reconcile_thread",
                None,
            )
            if self._virtual_reconcile_thread is current
            else None
        )
        worker.finished.connect(worker.deleteLater)
        self._virtual_reconcile_thread = worker
        if self.progress_label is not None:
            self.progress_label.setText(
                "Buscando asociaciones de archivos ficticios..."
            )
        worker.start()

    @QtCore.pyqtSlot(str)
    def _on_virtual_reconciliation_progress(self, message: str) -> None:
        if self.progress_label is not None:
            self.progress_label.setText(str(message))

    def _refresh_virtual_file_rows(
        self,
        records: list[dict[str, Any]],
        master_path: Path,
    ) -> None:
        """Refresh only synthetic rows, retaining physical rows and selection."""
        current_folder = self._current_folder
        if not current_folder:
            return
        try:
            current_relative_folder = (
                Path(current_folder).expanduser().resolve()
                .relative_to(master_path.expanduser().resolve())
                .as_posix()
            )
        except (OSError, ValueError):
            return
        if current_relative_folder == ".":
            current_relative_folder = ""

        for row in range(self.rowCount() - 1, -1, -1):
            if self._is_virtual_file_row(row):
                self.removeRow(row)
        self._virtual_file_records.clear()

        for record in records:
            self._append_virtual_file_record(
                dict(record),
                master_path,
                current_relative_folder,
            )
        self._sync_scrollbars()
        self.row_count_changed.emit(self.rowCount())

    @QtCore.pyqtSlot(object)
    def _on_virtual_reconciliation_completed(self, result: object) -> None:
        worker = self.sender()
        automatic = bool(getattr(worker, "_frameetude_automatic", False))
        worker_year = str(
            getattr(worker, "_frameetude_year", self._selected_year_full())
        )
        if not isinstance(result, dict) or not result.get("ok"):
            error = (
                str(result.get("error", "La búsqueda no devolvió resultados."))
                if isinstance(result, dict)
                else "La búsqueda no devolvió resultados."
            )
            if automatic:
                self._virtual_reconcile_attempted_years.discard(worker_year)
                if self.progress_label is not None:
                    self.progress_label.setText(
                        f"No se pudo buscar asociaciones: {error}"
                    )
            else:
                QtWidgets.QMessageBox.warning(
                    self,
                    "Búsqueda de archivos reales",
                    error,
                )
            return

        master_path = Path(str(result.get("master_path", "")))
        records = [
            dict(item)
            for item in result.get("records", [])
            if isinstance(item, dict)
        ]
        self._refresh_virtual_file_rows(records, master_path)

        year = worker_year
        active = [
            record
            for record in records
            if record.get("status") == "matched"
            and record.get("metadata_status", "pending")
            not in {"applied", "unsupported"}
        ]
        if active:
            self._start_virtual_metadata_application(
                year,
                master_path,
                active,
            )

        report = result.get("report", {})
        matched = len(report.get("matched", [])) if isinstance(report, dict) else 0
        conflicts = len(report.get("conflicts", [])) if isinstance(report, dict) else 0
        if self.progress_label is not None:
            self.progress_label.setText(
                f"Asociación anual: {matched} vinculados, {conflicts} conflictos."
            )
        if not automatic:
            QtWidgets.QMessageBox.information(
                self,
                "Búsqueda completada",
                (
                    f"Videos asociados: {matched}\n"
                    f"Conflictos: {conflicts}\n"
                    f"Fichas pendientes: {sum(1 for item in records if item.get('status') == 'pending')}"
                ),
            )

    def reapply_virtual_file_metadata(self, row: int) -> None:
        """Retry the selected linked virtual-file record from the table row."""
        record_id = self._virtual_file_id_for_row(row)
        record = self._virtual_file_records.get(record_id)
        if not record:
            return
        if record.get("status") != "matched":
            QtWidgets.QMessageBox.information(
                self,
                "Restaurar metadatos",
                "Esta ficha todavía no está asociada a un video real. "
                "Usa primero 'Buscar video real por nombre'.",
            )
            return

        try:
            year, master_path, _relative_folder = self._virtual_file_context()
            stored = load_virtual_files(year, master_path=master_path)
            records = [dict(item) for item in stored["virtual_files"]]
            target = next(
                (item for item in records if str(item.get("id", "")) == record_id),
                None,
            )
            if target is None:
                raise ValueError("La ficha ficticia ya no existe en The_Year.")
            if target.get("status") != "matched":
                raise ValueError("La ficha ya no está asociada a un video real.")

            matched_path = str(target.get("matched_path", ""))
            real_path = (master_path / matched_path).resolve()
            real_path.relative_to(master_path)
            if not real_path.is_file():
                raise FileNotFoundError(
                    f"No se encontró el video asociado: {matched_path}"
                )

            metadata = target.get("metadata", {})
            if not isinstance(metadata, dict) or not any(
                str(value).strip() for value in metadata.values()
            ):
                raise ValueError("La ficha no contiene metadatos reservados.")

            answer = QtWidgets.QMessageBox.warning(
                self,
                "Restaurar metadatos del video",
                (
                    f"Se volverán a aplicar los valores reservados de:\n"
                    f"{target.get('filename', '')}\n\n"
                    f"Video real:\n{real_path}\n\n"
                    "Los campos no vacíos reemplazarán sus etiquetas "
                    "correspondientes. Los campos vacíos no se modificarán. "
                    "La ficha y el plan se conservarán.\n\n¿Continuar?"
                ),
                QtWidgets.QMessageBox.StandardButton.Yes
                | QtWidgets.QMessageBox.StandardButton.No,
                QtWidgets.QMessageBox.StandardButton.No,
            )
            if answer != QtWidgets.QMessageBox.StandardButton.Yes:
                return

            target["metadata_status"] = "pending"
            target["metadata_applied_fields"] = []
            target["metadata_error"] = ""
            save_virtual_files(
                year,
                records,
                master_path=master_path,
            )
            self._virtual_file_records[record_id] = dict(target)
            self._start_virtual_metadata_application(
                year,
                master_path,
                [target],
            )
        except Exception as error:
            QtWidgets.QMessageBox.critical(
                self,
                "No se pudieron restaurar los metadatos",
                str(error),
            )

    def reconcile_virtual_files_now(self) -> None:
        """Search the complete annual master asynchronously."""
        try:
            year, master_path, _relative_folder = self._virtual_file_context()
        except Exception as error:
            QtWidgets.QMessageBox.warning(
                self,
                "Buscar videos reales",
                str(error),
            )
            return

        self._start_virtual_reconciliation_worker(
            year,
            master_path,
            automatic=False,
        )


        try:
            year, master_path, _relative_folder = self._virtual_file_context()
            inventory = scan_year_inventory(
                year,
                base_root=config.BASE_INTERNAL_ROOT,
            )
            report = reconcile_virtual_file_records(
                year,
                inventory["files"],
                master_path=master_path,
            )
            stored = load_virtual_files(year, master_path=master_path)
            self._start_virtual_metadata_application(
                year,
                master_path,
                [
                    dict(record)
                    for record in stored["virtual_files"]
                    if record.get("status") == "matched"
                ],
            )

            # Remove only the synthetic rows; physical rows and their selection
            # remain untouched. Re-add the still-pending/conflicting records.
            for row in range(self.rowCount() - 1, -1, -1):
                if self._is_virtual_file_row(row):
                    self.removeRow(row)
            self._virtual_file_records.clear()
            self._append_virtual_file_rows(
                self._folder_load_generation,
                self._current_folder,
            )
            self._sync_scrollbars()
            self.row_count_changed.emit(self.rowCount())

        except Exception as error:
            QtWidgets.QMessageBox.warning(
                self,
                "Búsqueda de archivos reales",
                str(error),
            )
            return

        matched = report.get("matched", [])
        conflicts = report.get("conflicts", [])
        detached = report.get("detached", [])
        lines = [
            f"Videos asociados: {len(matched)}",
            f"Conflictos: {len(conflicts)}",
            f"Fichas recuperadas como ficticias: {len(detached)}",
        ]
        for item in detached[:8]:
            lines.append(
                f"RECUPERADO: {item.get('filename', '')} — "
                f"ruta anterior: {item.get('previous_path', '')}"
            )
        for item in matched[:8]:
            lines.append(
                f"ASOCIADO: {item.get('filename', '')} → "
                f"{item.get('matched_path', '')}"
            )
        for item in conflicts[:8]:
            lines.append(
                f"CONFLICTO: {item.get('filename', '')} — "
                f"{item.get('reason', '')}"
            )
        if not matched and not conflicts:
            lines.append(
                "No se encontró un video con nombre exacto para las fichas pendientes."
            )

        if conflicts:
            QtWidgets.QMessageBox.warning(
                self,
                "Búsqueda completada con conflictos",
                "\n".join(lines),
            )
        else:
            QtWidgets.QMessageBox.information(
                self,
                "Búsqueda completada",
                "\n".join(lines),
            )

    def contextMenuEvent(self, event: QtGui.QContextMenuEvent):
        pos = event.pos()

        index = self.indexAt(pos)
        corner = (
            pos.x() < self.verticalHeader().width()
            and pos.y() < self.horizontalHeader().height()
        )
        header = (
            not index.isValid()
            and pos.y() < self.horizontalHeader().height()
        )

        cell = index.isValid()

        menu = QtWidgets.QMenu(self)                
        menu.setStyleSheet("""
            QMenu::item {
                padding: 4px 20px;
                color: #ffffff; /* Color de texto normal (ej. tema oscuro) */
            }
            QMenu::item:selected {
                background-color: #007acc; /* Color al pasar el cursor */
            }
            QMenu::item:disabled {
                color: #666666; /* Texto gris para indicar que está usado */
                background-color: transparent; /* Evita que resalte */
            }
        """)

        if not cell:
            if header or corner:
                return super().contextMenuEvent(event)
            menu.addAction(
                "Crear archivo ficticio...",
                self.create_virtual_file,
            )
            menu.exec(event.globalPos())
            event.accept()
            return

        if cell:
            index = self.indexAt(pos)
            if index.isValid():
                menu.addAction(
                    "Crear archivo ficticio...",
                    self.create_virtual_file,
                )
                menu.addSeparator()

                logical_col = index.column()
                logical_key = self.COLUMNS[logical_col][1]
                
                header_text = (
                    self.horizontalHeaderItem(logical_col).text()
                    if self.horizontalHeaderItem(logical_col)
                    else ""
                )

                self.setCurrentCell(index.row(), index.column())

                if self._is_virtual_file_row(index.row()):
                    virtual_row = index.row()
                    virtual_record = self._virtual_file_records.get(
                        self._virtual_file_id_for_row(virtual_row),
                        {},
                    )
                    if logical_key != "audio" and not (
                        logical_key == "filename"
                        and virtual_record.get("status") == "matched"
                    ):
                        menu.addAction(
                            "Editar esta celda",
                            self.edit_current_cell,
                        )

                    if logical_key not in ("audio", "duration", "filename"):
                        menu.addAction(
                            "Pegar datos desde esta columna",
                            lambda r=virtual_row, c=logical_col: self.paste_from_column(r, c),
                        )
                        menu.addAction(
                            "Rellenar esta columna con un dato",
                            lambda c=logical_col: self.fill_column_from_input(c),
                        )
                        menu.addSeparator()

                    if logical_key in ("album", "artist"):
                        menu.addSeparator()
                        self._add_season_context_menu(
                            menu,
                            virtual_row,
                            logical_col,
                        )

                    elif logical_key == "track":
                        menu.addSeparator()
                        self._add_virtual_track_context_menu(menu, virtual_row)

                    elif logical_key == "release_date":
                        menu.addSeparator()
                        release_menu = menu.addMenu("Obtener fechas del filename")
                        release_menu.addAction(
                            "Obtener solo desde este archivo",
                            lambda r=virtual_row: self._save_release_date_from_filename(r),
                        )
                        release_menu.addAction(
                            "Asignar a toda esta columna",
                            self._save_release_dates_from_filenames,
                        )

                    elif logical_key == "disk":
                        menu.addSeparator()
                        disk_menu = menu.addMenu(
                            "Agregar numero de disco/temporada"
                        )
                        disk_menu.addAction(
                            "Aplicar solo a este archivo",
                            lambda r=virtual_row: self._apply_disk_season_to_row(r),
                        )
                        disk_menu.addAction(
                            "Aplicar en toda la columna",
                            lambda c=logical_col: self._apply_disk_season_to_column(c),
                        )

                    elif logical_key == "genre":
                        menu.addSeparator()
                        genre_menu = menu.addMenu("Colocar tipo a toda la columna")
                        for genre_value in ("Episode", "Movie", "Soundtrack", "Short"):
                            genre_menu.addAction(
                                genre_value,
                                lambda _checked=False, value=genre_value: self.fill_genre_column_with_value(value),
                            )
                        self._add_genre_single_context_menu(
                            menu,
                            virtual_row,
                            logical_col,
                        )

                    if virtual_record.get("status") == "matched":
                        menu.addAction(
                            "Reaplicar metadatos al video real...",
                            lambda r=virtual_row:
                                self.reapply_virtual_file_metadata(r),
                        )
                    menu.addAction(
                        "Buscar video real por nombre...",
                        self.reconcile_virtual_files_now,
                    )
                    menu.addSeparator()
                    menu.addAction("Copiar celda", self.copy_current_cell)
                    menu.addAction("Copiar fila", self.copy_current_row)
                    menu.addSeparator()
                    menu.addAction(
                        "Copiar columna completa",
                        lambda col=logical_col: self.copy_column(
                            col,
                            include_header=True,
                        ),
                    )
                    menu.addAction(
                        "Copiar tabla con encabezados",
                        lambda: self.copy_all(True),
                    )
                    menu.exec(event.globalPos())
                    event.accept()
                    return

                if logical_key not in ("audio", "duration"):
                    menu.addAction("Editar esta celda", self.edit_current_cell)
                    menu.addAction("Pegar datos desde esta celda", self.paste_from_current_cell)
                    if logical_key != "filename":
                        menu.addAction(
                            "Pegar datos desde esta columna",
                            lambda r=index.row(), c=logical_col: self.paste_from_column(r, c),
                        )
                        menu.addAction(
                            "Pegar y Rellenar esta columna",
                            lambda col=logical_col: self.fill_column_from_clipboard(col),
                        )
                        menu.addAction(
                            "Rellenar esta columna con un dato",
                            lambda col=logical_col: self.fill_column_from_input(col),
                        )
                    menu.addAction(
                        "Vaciar esta columna",
                        lambda col=logical_col: self.fill_column_with_voids(col),
                    )
                    menu.addSeparator()

                menu.addAction("Copiar celda", self.copy_current_cell)
                menu.addAction("Copiar fila", self.copy_current_row)
                menu.addSeparator()

                header_action = menu.addAction(f"Copiar encabezado: {header_text}")
                header_action.triggered.connect(
                    lambda _=False, t=header_text: self.copy_to_clipboard(t)
                )
                
                if logical_key in ("album", "artist"):
                    menu.addSeparator()
                    self._add_season_context_menu(menu, index.row(), logical_col)
                                    
                if logical_key == "track":
                    menu.addSeparator()
                    self._add_track_context_menu(menu, index.row())
                                    

                if logical_key == "real_ctime":
                    menu.addSeparator()
                    menu.addAction(
                        "Rellenar esta columna con ctime",
                        lambda: self._save_filesystem_times_from_column("real_ctime")
                    )
                    self._add_real_timestamp_single_context_menu(menu, index.row(), logical_col)
                
                
                if logical_key == "real_mtime":
                    menu.addSeparator()
                    menu.addAction(
                        "Rellenar esta columna con mtime",
                        lambda: self._save_filesystem_times_from_column("real_mtime")
                    )
                    self._add_real_timestamp_single_context_menu(menu, index.row(), logical_col)
                                

                if logical_key == "genre":
                    menu.addSeparator()
                    genre_menu = menu.addMenu("Colocar tipo a toda la columna")

                    for genre_value in ("Episode", "Movie", "Soundtrack", "Short"):
                        genre_menu.addAction(
                            genre_value,
                            lambda checked=False, value=genre_value: self.fill_genre_column_with_value(value),
                        )
                        
                    self._add_genre_single_context_menu(menu, index.row(), logical_col)
                        
                if logical_key == "release_date":
                    menu.addSeparator()
                    release_menu = menu.addMenu("Obtener fechas del filename")
                    release_menu.addAction(
                        "Obtener solo desde este archivo",
                        lambda: self._save_release_date_from_filename(index.row()),
                    )
                    release_menu.addAction(
                        "Asignar a toda esta columna",
                        self._save_release_dates_from_filenames,
                    )
                    
                if logical_key == "disk":
                    menu.addSeparator()
                    disk_menu = menu.addMenu("Agregar numero de disco/temporada")

                    disk_menu.addAction(
                        "Aplicar solo a este archivo",
                        lambda row=index.row(): self._apply_disk_season_to_row(row),
                    )

                    disk_menu.addAction(
                        "Aplicar en toda la columna",
                        lambda col=logical_col: self._apply_disk_season_to_column(col),
                    )
                    
                menu.addSeparator()                
                menu.addAction(
                    "Copiar columna completa",
                    lambda col=logical_col: self.copy_column(col, include_header=True)
                )
                menu.addAction(
                    "Copiar columna sin encabezado",
                    lambda col=logical_col: self.copy_column(col, include_header=False)
                )
                
                menu.addSeparator()
                menu.addAction(
                    "Ajustar esta columna al contenido",
                    lambda col=logical_col: self.resize_column_to_content(col)
                )
                menu.addAction(
                    "Ajustar todas las columnas al contenido",
                    self.resize_all_columns_to_content
                )
                
                menu.addSeparator()
                menu.addAction(
                    "Copiar tabla con encabezados",
                    lambda: self.copy_all(True)
                )
                
                menu.addSeparator()
                menu.addAction("Copiar Ruta de este archivo", self.copy_current_file_path)
                menu.addAction("Abrir con rename dialog", self.open_current_file_with_rename_dialog)
                menu.addAction("Abrir en WorkFrame", self.open_current_file)
        else:
            return super().contextMenuEvent(event)

        if not menu.isEmpty():
            menu.exec(event.globalPos())
            event.accept()
            return
        super().contextMenuEvent(event)

    def copy_current_file_path(self):
        path = self.current_file_path()
        if path:
            QtWidgets.QApplication.clipboard().setText(path)

    def open_current_file_with_rename_dialog(self):
        path = self.current_file_path()
        if not path:
            return

        main_window = self.window()
        if hasattr(main_window, "open_rename_dialog"):
            main_window.open_rename_dialog(path)
            return

        QtWidgets.QMessageBox.warning(
            self,
            "Rename dialog",
            "La ventana principal no proporciona el editor de nombres y metadatos.",
        )

    def open_current_file(self):
        main_window = self.window()
        if hasattr(main_window, "load_selected_file"):
            main_window.load_selected_file()

    def _filename_column(self) -> int:
        for index, (_, key) in enumerate(self.COLUMNS):
            if key == "filename":
                return index
        return 0

    def set_audio_check_enabled(self, enabled: bool) -> None:
        self._audio_enabled = bool(enabled)
        audio_column = self._column_index_by_key("audio")
        if audio_column >= 0:
            self.setColumnHidden(audio_column, not self._audio_enabled)

        if not self._audio_enabled:
            for thread in tuple(self._audio_threads):
                if thread.isRunning():
                    thread.requestInterruption()
            return

        rows = []
        for row in range(self.rowCount()):
            path = self._path_for_row(row)
            if not path:
                continue

            cached_audio = self._audio_cache.get(path)
            if cached_audio is not None:
                self._update_audio_for_path(path, cached_audio)
            else:
                rows.append({"full_path": path})

        self._start_audio_fetch(rows)

    def _start_audio_fetch(self, rows: list[dict[str, Any]]) -> None:
        jobs = []
        for row in rows:
            path = self._safe_text(row.get("full_path", ""))
            if path and path not in self._audio_cache:
                jobs.append(AudioFetchJob(path=path))

        if not jobs:
            return

        thread = AudioFetchThread(jobs, self)
        thread.audio_ready.connect(self._on_audio_ready)
        thread.finished.connect(thread.deleteLater)
        self._audio_threads.append(thread)
        thread.finished.connect(
            lambda t=thread: self._audio_threads.remove(t)
            if t in self._audio_threads
            else None
        )
        thread.start()

    def _on_audio_ready(self, path: str, audio_text: str) -> None:
        self._audio_cache[path] = audio_text
        self._update_audio_for_path(path, audio_text)

    def _update_audio_for_path(self, path: str, audio_text: str) -> None:
        if not self._audio_enabled:
            return
        filename_col = self._filename_column()
        audio_col = self._column_index_by_key("audio")
        if filename_col < 0 or audio_col < 0:
            return

        for row in range(self.rowCount()):
            item = self.item(row, filename_col)
            if not item:
                continue
            if self._safe_text(item.data(QtCore.Qt.ItemDataRole.UserRole)) != path:
                continue

            audio_item = self.item(row, audio_col)
            if audio_item is None:
                audio_item = QtWidgets.QTableWidgetItem()
                audio_item.setFlags(audio_item.flags() & ~QtCore.Qt.ItemFlag.ItemIsEditable)
                self.setItem(row, audio_col, audio_item)
            audio_item.setText(audio_text)
            return

    def _start_duration_fetch(self, rows: list[dict[str, Any]]) -> None:
        jobs = []
        for row in rows:
            path = self._safe_text(row.get("full_path", ""))
            if path and path not in self._duration_cache:
                jobs.append(DurationFetchJob(path=path))

        if not jobs:
            return

        thread = DurationFetchThread(jobs, self)
        thread.duration_ready.connect(self._on_duration_ready)
        thread.finished.connect(thread.deleteLater)

        self._duration_threads.append(thread)
        thread.finished.connect(
            lambda t=thread: self._duration_threads.remove(t)
            if t in self._duration_threads
            else None
        )
        thread.start()

    def _on_duration_ready(self, path: str, duration_text: str) -> None:
        self._duration_cache[path] = duration_text
        self._update_duration_for_path(path, duration_text)

    def _update_duration_for_path(self, path: str, duration_text: str) -> None:
        filename_col = self._filename_column()

        for row in range(self.rowCount()):
            item = self.item(row, filename_col)
            if not item:
                continue
            if self._safe_text(item.data(QtCore.Qt.ItemDataRole.UserRole)) != path:
                continue

            duration_column = self._column_index_by_key("duration")
            if duration_column < 0:
                return
            duration_item = self.item(row, duration_column)
            if duration_item is None:
                duration_item = QtWidgets.QTableWidgetItem()
                duration_item.setFlags(
                    duration_item.flags() & ~QtCore.Qt.ItemFlag.ItemIsEditable
                )
                self.setItem(row, duration_column, duration_item)

            duration_item.setText(duration_text)
            return

    def _apply_bulk_updates_to_mixed_rows(
        self,
        updates_by_row: dict[int, dict[int, str]],
        title: str,
        description: str,
    ) -> None:
        """Apply changed column values to real videos and virtual records together."""
        real_jobs: list[MetadataSaveJob] = []
        virtual_changes: dict[str, dict[str, Any]] = {}
        real_count = 0
        virtual_count = 0

        for row, column_updates in updates_by_row.items():
            if row < 0 or row >= self.rowCount():
                continue

            updates_by_key: dict[str, str] = {}
            for column, raw_value in column_updates.items():
                if column < 0 or column >= self.columnCount():
                    continue

                key = self.COLUMNS[column][1]
                if key in {"audio", "duration", "filename"}:
                    continue

                value = str(raw_value).strip()
                item = self.item(row, column)
                current_value = item.text().strip() if item is not None else ""
                if current_value == value:
                    continue

                updates_by_key[key] = value

            if not updates_by_key:
                continue

            if self._is_virtual_file_row(row):
                record_id = self._virtual_file_id_for_row(row)
                if not record_id:
                    continue
                entry = virtual_changes.setdefault(
                    record_id,
                    {"row": row, "updates": {}},
                )
                entry["updates"].update(updates_by_key)
                virtual_count += 1
                continue

            path = self._path_for_row(row)
            if not path or not os.path.exists(path):
                continue

            real_jobs.append(
                MetadataSaveJob(
                    row=row,
                    path=path,
                    updates=updates_by_key,
                    replace_foreign_comments=False,
                )
            )
            real_count += 1

        virtual_count = len(virtual_changes)
        affected_count = real_count + virtual_count
        if affected_count <= 0:
            QtWidgets.QMessageBox.information(
                self,
                title,
                "No hay valores diferentes que actualizar. Las celdas que ya coinciden se omitieron.",
            )
            return

        if real_count and virtual_count:
            reply = QtWidgets.QMessageBox.warning(
                self,
                title,
                (
                    f"{description}\n\n"
                    "ADVERTENCIA: esta operación masiva modificará ambos tipos de elementos:\n"
                    f"• Videos reales: {real_count}\n"
                    f"• Archivos ficticios: {virtual_count}\n\n"
                    "Los valores que ya coincidan se omitirán. ¿Deseas continuar?"
                ),
                QtWidgets.QMessageBox.StandardButton.Yes
                | QtWidgets.QMessageBox.StandardButton.No,
                QtWidgets.QMessageBox.StandardButton.No,
            )
            if reply != QtWidgets.QMessageBox.StandardButton.Yes:
                return
        elif not self._confirm_bulk_operation(
            title,
            description,
            affected_count,
        ):
            return

        foreign_entries: list[tuple[str, str]] = []
        collecting_all = False
        for job in real_jobs:
            if not any(key in COMMENT_KEYS for key in job.updates):
                continue
            can_continue, collecting_all, replace_foreign = self._foreign_comment_resolution(
                job.path,
                foreign_entries,
                collecting_all,
                batch_mode=True,
            )
            if not can_continue:
                return
            job.replace_foreign_comments = replace_foreign

        if not self._show_foreign_comment_summary(foreign_entries):
            return

        if virtual_changes:
            try:
                year, master_path, _relative_folder = self._virtual_file_context()
                stored = load_virtual_files(year, master_path=master_path)
                records = [dict(record) for record in stored["virtual_files"]]
                updated_records: dict[str, dict[str, Any]] = {}

                for record_id, change in virtual_changes.items():
                    target = next(
                        (
                            record
                            for record in records
                            if record.get("id") == record_id
                        ),
                        None,
                    )
                    if target is None:
                        raise ValueError(
                            "Una de las fichas ficticias ya no existe en el documento anual."
                        )

                    metadata = dict(target.get("metadata", {}))
                    metadata.update(change["updates"])
                    target["metadata"] = metadata
                    if target.get("status") == "matched":
                        changed_keys = set(change["updates"])
                        target["metadata_applied_fields"] = [
                            str(key)
                            for key in target.get("metadata_applied_fields", [])
                            if str(key) not in changed_keys
                        ]
                        target["metadata_status"] = "pending"
                        target["metadata_error"] = ""
                    updated_records[record_id] = dict(target)

                save_virtual_files(
                    year,
                    records,
                    master_path=master_path,
                )
            except Exception as error:
                QtWidgets.QMessageBox.warning(
                    self,
                    "No se pudieron actualizar las fichas ficticias",
                    str(error),
                )
                return

            for record_id, target in updated_records.items():
                self._virtual_file_records[record_id] = target
                row = virtual_changes[record_id]["row"]
                for key, value in virtual_changes[record_id]["updates"].items():
                    column = self._column_index_by_key(key)
                    item = self.item(row, column) if column >= 0 else None
                    if item is not None:
                        item.setText(value)
                if target.get("status") == "matched":
                    self._start_virtual_metadata_application(
                        year,
                        master_path,
                        [target],
                    )

        if real_jobs:
            self._run_metadata_jobs(real_jobs)

    def paste_from_column(self, start_row: int, column: int) -> None:
        """Paste the first clipboard column downward from the selected table cell."""
        if (
            start_row < 0
            or start_row >= self.rowCount()
            or column < 0
            or column >= self.columnCount()
        ):
            return

        key = self.COLUMNS[column][1]
        if key in {"audio", "duration", "filename"}:
            return

        matrix = self._parse_clipboard_matrix()
        if not matrix:
            return

        updates_by_row: dict[int, dict[int, str]] = {}
        for offset, source_row in enumerate(matrix):
            target_row = start_row + offset
            if target_row >= self.rowCount():
                break
            value = source_row[0] if source_row else ""
            updates_by_row[target_row] = {column: value}

        if updates_by_row:
            self._apply_bulk_updates_to_mixed_rows(
                updates_by_row,
                "Pegar datos desde esta columna",
                f"Se pegarán los valores del portapapeles hacia abajo en la columna '{key}'.",
            )

    def fill_column_from_clipboard(self, column: int):
        if column < 0 or column >= self.columnCount():
            return

        key = self.COLUMNS[column][1]
        if key in {"audio", "duration", "filename"}:
            return

        value = QtWidgets.QApplication.clipboard().text()
        if not value.strip():
            return

        updates_by_row = {
            row: {column: value}
            for row in range(self.rowCount())
        }
        self._apply_bulk_updates_to_mixed_rows(
            updates_by_row,
            "Rellenar columna desde el portapapeles",
            f"Se aplicará el mismo dato del portapapeles a la columna '{key}'.",
        )

    def fill_column_from_input(self, column: int):
        if column < 0 or column >= self.columnCount():
            return

        key = self.COLUMNS[column][1]
        if key in {"audio", "duration", "filename"}:
            return

        value, ok = QtWidgets.QInputDialog.getText(
            self,
            "Introducir valor",
            f"Ingrese el dato para rellenar esta columna '{key}':"
        )

        if not ok or not value.strip():
            return

        updates_by_row = {
            row: {column: value}
            for row in range(self.rowCount())
        }
        self._apply_bulk_updates_to_mixed_rows(
            updates_by_row,
            "Rellenar esta columna con un dato",
            f"Se aplicará el dato indicado a la columna '{key}'.",
        )

    def fill_column_with_voids(self, column: int):
        if column < 0 or column >= self.columnCount():
            return

        key = self.COLUMNS[column][1]
        if key in ("audio", "duration", "filename"):
            return

        updates_by_row: dict[int, dict[int, str]] = {}
        for row in range(self.rowCount()):
            item = self.item(row, column)
            if item is None or not item.text().strip():
                continue
            updates_by_row[row] = {column: ""}

        self._apply_bulk_updates_to_mixed_rows(
            updates_by_row,
            "Vaciar columna",
            (
                f"Se eliminarán únicamente los valores existentes de la "
                f"columna '{key}'. Las celdas que ya estén vacías se omitirán."
            ),
        )

    def _genre_column(self) -> int:
        for index, (_, key) in enumerate(self.COLUMNS):
            if key == "genre":
                return index
        return -1


    def fill_genre_column_with_value(self, value: str) -> None:
        column = self._genre_column()
        if column < 0 or self.rowCount() <= 0:
            return

        updates_by_row = {
            row: {column: value}
            for row in range(self.rowCount())
        }
        self._apply_bulk_updates_to_mixed_rows(
            updates_by_row,
            "Colocar tipo a toda la columna",
            f"Se establecerá el tipo '{value}' para todos los archivos reales y ficticios.",
        )

    def _release_date_from_filename(self, path: str) -> str:
        filename = os.path.basename(path)

        for match in re.finditer(r'(?<!\d)((?:19|20)\d{2})-(\d{2})-(\d{2})(?!\d)', filename):
            year, month, day = (int(match.group(1)), int(match.group(2)), int(match.group(3)))
            try:
                datetime.date(year, month, day)
            except ValueError:
                continue
            return f"{year:04d}-{month:02d}-{day:02d}"

        return ""

    def _release_date_column_index(self) -> int:
        for index, (_, key) in enumerate(self.COLUMNS):
            if key == "release_date":
                return index
        return -1

    def _save_release_date_from_filename(self, row: int) -> None:
        if self._is_virtual_file_row(row):
            filename_item = self.item(row, self._filename_column())
            source_name = filename_item.text() if filename_item else ""
        else:
            path = self._path_for_row(row)
            if not path or not os.path.exists(path):
                return
            source_name = path

        value = self._release_date_from_filename(source_name)
        if not value:
            return

        release_col = self._release_date_column_index()
        if release_col < 0:
            return

        self._save_row_updates(row, {release_col: value})

    def _save_release_dates_from_filenames(self) -> None:
        release_col = self._release_date_column_index()
        if self.rowCount() <= 0 or release_col < 0:
            return

        updates_by_row: dict[int, dict[int, str]] = {}
        for row in range(self.rowCount()):
            if self._is_virtual_file_row(row):
                filename_item = self.item(row, self._filename_column())
                source_name = filename_item.text() if filename_item else ""
            else:
                path = self._path_for_row(row)
                if not path or not os.path.exists(path):
                    continue
                source_name = path

            value = self._release_date_from_filename(source_name)
            if not value:
                continue
            updates_by_row[row] = {release_col: value}

        self._apply_bulk_updates_to_mixed_rows(
            updates_by_row,
            "Obtener fechas del filename",
            (
                "Se actualizarán las fechas de lanzamiento obtenidas de los nombres "
                "de archivo, tanto reales como ficticios."
            ),
        )
            
    def _selected_year_full(self) -> str:
        window = self.window()

        # The current year is tracked independently from the visual selection.
        # This also covers hidden years, whose selector cell is intentionally cleared.
        year = str(getattr(window, "_active_year", "") or "").strip()

        if not year:
            year_selector = getattr(window, "year_selector_bar", None)
            year = year_selector.current_year().strip() if year_selector else ""

        if not year or year == "(no encontrado)":
            return ""

        return year

    def _selected_year_px(self) -> str:
        year = self._selected_year_full()
        if not year:
            return ""

        try:
            return f"{int(year) - 2003:02d}"
        except (TypeError, ValueError):
            return ""

    def _disk_column_index(self) -> int:
        for index, (_, key) in enumerate(self.COLUMNS):
            if key == "disk":
                return index
        return -1

    def _apply_disk_season_to_row(self, row: int) -> None:
        px = self._selected_year_px()
        if not px:
            return

        disk_col = self._disk_column_index()
        if disk_col < 0:
            return

        self._save_row_updates(row, {disk_col: px})

    def _apply_disk_season_to_column(self, column: int) -> None:
        px = self._selected_year_px()
        if not px:
            return

        if column < 0 or column >= self.columnCount():
            return
        if self.COLUMNS[column][1] in ("audio", "duration", "filename"):
            return

        updates_by_row = {
            row: {column: px}
            for row in range(self.rowCount())
        }
        self._apply_bulk_updates_to_mixed_rows(
            updates_by_row,
            "Agregar número de disco/temporada",
            f"Se aplicará el número '{px}' a toda la columna.",
        )
    
    def set_overwrite_1_hidden(self, hidden: bool) -> None:
        for column, (_, key) in enumerate(self.COLUMNS):
            if key == "overwrite_1_times":
                self.setColumnHidden(column, hidden)
                break


    def _column_index_by_key(self, key: str) -> int:
        for index, (_, current_key) in enumerate(self.COLUMNS):
            if current_key == key:
                return index
        return -1


    def _release_year_for_row(self, row: int) -> str:
        release_col = self._column_index_by_key("release_date")
        if release_col < 0:
            return ""

        item = self.item(row, release_col)
        text = self._safe_text(item.text() if item else "")
        match = re.search(r"(\d{4})", text)
        return match.group(1) if match else ""


    def _season_names_for_row(self, row: int) -> list[str]:
        year = self._selected_year_full()
        if not year:
            return []

        names: list[str] = []
        for record in load_seasons_for_year(year):
            name = self._safe_text(record.get("precure_season_name", ""))
            if name:
                names.append(name)
        return names


    def _apply_value_to_column(self, column: int, value: str, *, only_row: int | None = None) -> None:
        if column < 0 or column >= self.columnCount():
            return

        key = self.COLUMNS[column][1]
        if key in ("audio", "duration"):
            return

        if only_row is not None:
            self._save_row_updates(only_row, {column: value})
            return

        updates_by_row = {
            row: {column: value}
            for row in range(self.rowCount())
        }
        self._apply_bulk_updates_to_mixed_rows(
            updates_by_row,
            "Aplicar temporada a toda la columna",
            f"Se aplicará el valor '{value}' a la columna '{key}'.",
        )


    def _add_season_context_menu(
        self,
        menu: QtWidgets.QMenu,
        row: int,
        column: int,
    ) -> None:
        key = self.COLUMNS[column][1]
        if key not in ("album", "artist"):
            return

        season_menu = menu.addMenu("Obtener Temporada/Sp")
        single_menu = season_menu.addMenu("Aplicar solo a este archivo")
        column_menu = season_menu.addMenu("Aplicar a toda la columna")

        names = self._season_names_for_row(row)
        if not names:
            a1 = single_menu.addAction("Sin valores para este año")
            a1.setEnabled(False)
            a2 = column_menu.addAction("Sin valores para este año")
            a2.setEnabled(False)
            return

        for name in names:
            single_menu.addAction(
                name,
                lambda _checked=False, col=column, r=row, v=name: self._apply_value_to_column(col, v, only_row=r),
            )
            column_menu.addAction(
                name,
                lambda _checked=False, col=column, v=name: self._apply_value_to_column(col, v),
            )

    def _add_virtual_track_context_menu(
        self,
        menu: QtWidgets.QMenu,
        row: int,
    ) -> None:
        """Use the same row and whole-column track actions for virtual files."""
        self._add_track_context_menu(menu, row)


    def _add_genre_single_context_menu(self, menu: QtWidgets.QMenu, row: int, column: int) -> None:
        if self.COLUMNS[column][1] != "genre":
            return

        genre_menu = menu.addMenu("Colocar tipo solo a este archivo")
        for value in ("Episode", "Movie", "Soundtrack", "Short"):
            genre_menu.addAction(
                value,
                lambda _checked=False, r=row, c=column, v=value: self._save_row_updates(r, {c: v}),
            )


    def _save_single_row_filesystem_time(self, row: int, column: int, target_key: str) -> None:
        path = self._path_for_row(row)
        if not path or not os.path.exists(path):
            return

        ts_kind = "ctime" if target_key == "real_ctime" else "mtime"
        value = self._filesystem_timestamp_text(path, ts_kind)
        if not value:
            return

        self._save_row_updates(row, {column: value})


    def _add_real_timestamp_single_context_menu(self, menu: QtWidgets.QMenu, row: int, column: int) -> None:
        key = self.COLUMNS[column][1]
        if key not in ("real_ctime", "real_mtime"):
            return

        label = (
            "Obtener ctime solo para este archivo"
            if key == "real_ctime"
            else "Obtener mtime solo para este archivo"
        )
        menu.addAction(
            label,
            lambda _checked=False, r=row, c=column, k=key: self._save_single_row_filesystem_time(r, c, k),
        )