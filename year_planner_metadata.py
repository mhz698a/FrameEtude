from __future__ import annotations

import json
import os
import threading
import traceback
from pathlib import Path, PurePosixPath

from PyQt6 import QtCore

from metadata_edit_lib import (
    COLUMN_TO_ATOM,
    COMMENT_KEYS,
    MP4,
    comment_status_from_path,
    is_valid_mp4_pair_value,
    save_mp4_updates,
)
from year_planner_inventory import scan_year_inventory
from year_planner_storage import (
    load_virtual_files,
    reconcile_virtual_file_records,
    update_virtual_file_application_state,
    virtual_file_id_from_plan_path,
)


MP4_METADATA_EXTENSIONS = frozenset({".mp4", ".m4v"})
PLANNER_OWNERSHIP_KEY = "_planner_after_of_episode"
PLANNER_OWNERSHIP_VALUE = "1"

_VIRTUAL_FILE_ACTIVE_IDS_LOCK = threading.Lock()
_ACTIVE_VIRTUAL_FILE_IDS: set[str] = set()

def _clean_text(value: object) -> str:
    if value is None:
        return ""
    if isinstance(value, (list, tuple)):
        value = value[0] if value else ""
    return str(value).strip()


def _clean_string_list(values: object) -> list[str]:
    if not isinstance(values, (list, tuple, set)):
        return []
    return [
        str(item).strip()
        for item in values
        if item is not None and str(item).strip()
    ]

def build_predecessor_map(
    scheduled_paths: dict[str, list[str]],
) -> dict[str, str]:
    """
    Flatten the annual schedule in chronological/day order.

    Physical files map to the preceding physical file in their contiguous
    scheduled segment. An unreceived virtual file starts a new segment because
    it has no physical path that can safely be written to MP4 metadata.
    """
    result: dict[str, str] = {}
    previous = ""
    for _day, paths in sorted(scheduled_paths.items()):
        for relative_path in paths:
            # Placeholders have a reserved planner reference, not a physical
            # video path. Keep them in the calendar but out of MP4 metadata
            # reconciliation until a real file has been associated.
            if virtual_file_id_from_plan_path(relative_path) is not None:
                # The next real video cannot point to an absent placeholder.
                # Start a new physical-video segment until association resolves.
                previous = ""
                continue

            if relative_path in result:
                raise ValueError(
                    f"El archivo aparece más de una vez en la secuencia: "
                    f"{relative_path}"
                )
            result[relative_path] = previous
            previous = relative_path
    return result


def _resolve_master_file(master_path: str | Path, relative_path: str) -> Path:
    relative_text = str(relative_path).replace("\\", "/")
    relative = PurePosixPath(relative_text)
    if (
        not relative.parts
        or relative.is_absolute()
        or relative_text.startswith("//")
        or any(part in {"", ".", ".."} for part in relative.parts)
        or ":" in relative.parts[0]
    ):
        raise ValueError(f"Ruta relativa inválida: {relative_path!r}")

    master = Path(master_path).expanduser().resolve()
    candidate = master.joinpath(*relative.parts)
    if candidate.is_symlink():
        raise ValueError(f"No se sincronizan rutas simbólicas: {relative_path!r}")
    resolved = candidate.resolve(strict=False)
    try:
        resolved.relative_to(master)
    except ValueError as error:
        raise ValueError(
            f"La referencia sale de la carpeta master: {relative_path!r}"
        ) from error
    return resolved


def _comment_payload(status: str, raw_comment: str) -> dict[str, object]:
    if status != "ours":
        return {}
    try:
        value = json.loads(raw_comment)
    except (TypeError, ValueError):
        return {}
    if not isinstance(value, dict):
        return {}
    return value

def _stored_text(payload: dict[str, object], key: str) -> str:
    return _clean_text(payload.get(key, ""))

def _verify_mp4_updates(path: str, updates: dict[str, str]) -> None:
    """Read the file again and ensure every requested MP4 tag was persisted."""
    if MP4 is None:
        raise RuntimeError("mutagen.mp4 no está disponible para verificar las etiquetas.")

    media = MP4(path)
    tags = media.tags or {}
    missing: list[str] = []

    for key in updates:
        atom = COLUMN_TO_ATOM.get(key)
        if atom is not None:
            stored_values = tags.get(atom)
            if not stored_values:
                missing.append(key)
            elif key in {"track", "disk"}:
                value = str(updates[key]).strip()
                parts = value.split("/", 1)
                try:
                    expected_pair = (
                        int(parts[0].strip()),
                        int(parts[1].strip()) if len(parts) > 1 else 0,
                    )
                    actual_pair = stored_values[0]
                    if (
                        int(actual_pair[0]) != expected_pair[0]
                        or int(actual_pair[1]) != expected_pair[1]
                    ):
                        missing.append(key)
                except (TypeError, ValueError, IndexError):
                    missing.append(key)
            continue

        if key in COMMENT_KEYS:
            status, raw_comment = comment_status_from_path(path)
            if status != "ours":
                missing.append(key)
                continue
            try:
                payload = json.loads(raw_comment)
            except (TypeError, ValueError):
                missing.append(key)
                continue
            value = payload.get(key, "")
            if isinstance(value, (list, tuple)):
                present = any(str(part).strip() for part in value)
            else:
                present = bool(str(value or "").strip())
            if not present:
                missing.append(key)

    if missing:
        raise RuntimeError(
            "El archivo se guardó, pero no se pudieron confirmar estas etiquetas: "
            + ", ".join(sorted(set(missing)))
        )


class VirtualFileReconcileThread(QtCore.QThread):
    """Scan one annual master and reconcile virtual-file links off the UI thread."""

    progress = QtCore.pyqtSignal(str)
    completed = QtCore.pyqtSignal(object)

    def __init__(
        self,
        year: str,
        master_path: str,
        base_root: str,
        parent=None,
    ):
        super().__init__(parent)
        self.year = str(year)
        self.master_path = str(Path(master_path).expanduser().resolve())
        self.base_root = str(Path(base_root).expanduser().resolve())

    def run(self) -> None:
        try:
            self.progress.emit("Leyendo el inventario anual...")
            inventory = scan_year_inventory(
                self.year,
                base_root=self.base_root,
            )
            scanned_master = str(
                Path(inventory["master_path"]).expanduser().resolve()
            )
            if os.path.normcase(scanned_master) != os.path.normcase(self.master_path):
                raise RuntimeError(
                    "El inventario resolvió otra carpeta master. "
                    "No se modificó The_Year."
                )

            self.progress.emit("Comprobando asociaciones de archivos ficticios...")
            report = reconcile_virtual_file_records(
                self.year,
                inventory["files"],
                master_path=self.master_path,
            )
            stored = load_virtual_files(
                self.year,
                master_path=self.master_path,
            )
            self.completed.emit(
                {
                    "ok": True,
                    "report": report,
                    "records": stored["virtual_files"],
                    "inventory_count": len(inventory["files"]),
                    "master_path": self.master_path,
                }
            )
        except Exception as error:
            self.completed.emit(
                {
                    "ok": False,
                    "error": str(error),
                    "traceback": traceback.format_exc(),
                    "master_path": self.master_path,
                }
            )


class VirtualFileMetadataApplyThread(QtCore.QThread):
    """
    Apply only populated fields from associated virtual-file records.

    The active-ID registry prevents two UI entry points from applying the same
    record simultaneously. State writes are serialized because all records
    share one Markdown document.
    """

    progress = QtCore.pyqtSignal(int, int, str)
    completed = QtCore.pyqtSignal(object)

    def __init__(
        self,
        year: str,
        master_path: str,
        records: list[dict[str, object]],
        parent=None,
    ):
        super().__init__(parent)
        self.year = str(year)
        self.master_path = str(master_path)
        self.records = [dict(record) for record in records]

    def _load_current_record(self, record_id: str) -> dict[str, object]:
        stored = load_virtual_files(
            self.year,
            master_path=self.master_path,
        )
        for item in stored["virtual_files"]:
            if str(item.get("id", "")) == record_id:
                return dict(item)
        raise ValueError(
            "La ficha ficticia asociada ya no existe en The_Year."
        )

    def _persist_state(
        self,
        record_id: str,
        metadata_status: str,
        applied_fields: list[str],
        metadata_error: str,
    ) -> None:
        update_virtual_file_application_state(
            self.year,
            record_id,
            metadata_status,
            applied_fields,
            metadata_error,
            master_path=self.master_path,
        )


    def run(self) -> None:
        report: dict[str, list[dict[str, object]]] = {
            "applied": [],
            "partial": [],
            "blocked": [],
            "unsupported": [],
            "failed": [],
            "skipped": [],
        }
        total = max(1, len(self.records))

        try:
            master = Path(self.master_path).expanduser().resolve()
            if not master.is_dir():
                raise FileNotFoundError(
                    f"No existe la carpeta master: {master}"
                )
        except Exception as error:
            report["failed"].append(
                {"id": "", "filename": "", "reason": str(error)}
            )
            self.completed.emit(report)
            return

        comment_field_keys = set(COMMENT_KEYS) - {PLANNER_OWNERSHIP_KEY}
        display_only_field_keys = {"duration"}
        supported_field_keys = (
            set(COLUMN_TO_ATOM)
            | comment_field_keys
            | display_only_field_keys
        )

        for index, requested_record in enumerate(self.records, start=1):
            if self.isInterruptionRequested():
                break

            record_id = _clean_text(requested_record.get("id", ""))
            requested_filename = _clean_text(
                requested_record.get("filename", "")
            )
            self.progress.emit(index - 1, total, requested_filename)

            if not record_id:
                report["failed"].append(
                    {
                        "id": "",
                        "filename": requested_filename,
                        "reason": "La ficha ficticia no tiene un ID válido.",
                    }
                )
                continue

            with _VIRTUAL_FILE_ACTIVE_IDS_LOCK:
                if record_id in _ACTIVE_VIRTUAL_FILE_IDS:
                    report["skipped"].append(
                        {
                            "id": record_id,
                            "filename": requested_filename,
                            "reason": "La ficha ya está siendo procesada.",
                        }
                    )
                    continue
                _ACTIVE_VIRTUAL_FILE_IDS.add(record_id)

            try:
                try:
                    record = self._load_current_record(record_id)
                    filename = _clean_text(
                        record.get("filename", requested_filename)
                    )
                    if _clean_text(record.get("status", "")) != "matched":
                        report["skipped"].append(
                            {
                                "id": record_id,
                                "filename": filename,
                                "reason": "La ficha ya no está asociada a un video real.",
                            }
                        )
                        continue

                    current_status = (
                        _clean_text(record.get("metadata_status", "pending"))
                        or "pending"
                    )
                    if current_status in {"applied", "unsupported"}:
                        report["skipped"].append(
                            {
                                "id": record_id,
                                "filename": filename,
                                "reason": f"Estado: {current_status}.",
                            }
                        )
                        continue

                    metadata = record.get("metadata", {})
                    if not isinstance(metadata, dict):
                        raise ValueError(
                            "La ficha contiene metadatos con formato inválido."
                        )

                    applied_fields = _clean_string_list(
                        record.get("metadata_applied_fields", [])
                    )
                    applied_set = set(applied_fields)

                    unsupported_fields = sorted(
                        str(key)
                        for key, val in metadata.items()
                        if str(key) not in supported_field_keys
                        and _clean_text(val)
                        and str(key) not in applied_set
                    )
                    if unsupported_fields:
                        reason = (
                            "Campos sin soporte para escritura MP4: "
                            + ", ".join(unsupported_fields)
                        )
                        self._persist_state(
                            record_id,
                            "unsupported",
                            applied_fields,
                            reason,
                        )
                        report["unsupported"].append(
                            {
                                "id": record_id,
                                "filename": filename,
                                "reason": reason,
                            }
                        )
                        continue

                    self._persist_state(
                        record_id,
                        "applying",
                        applied_fields,
                        "",
                    )

                    relative_path = _clean_text(
                        record.get("matched_path", "")
                    )
                    path = _resolve_master_file(master, relative_path)
                    if not path.is_file():
                        raise FileNotFoundError(
                            f"No existe el video asociado: {relative_path}"
                        )

                    remaining = {
                        str(key): _clean_text(value)
                        for key, value in metadata.items()
                        if (
                            _clean_text(value)
                            and str(key) not in applied_set
                            and str(key) not in display_only_field_keys
                        )
                    }
                    if not remaining:
                        self._persist_state(
                            record_id,
                            "applied",
                            applied_fields,
                            "",
                        )
                        report["applied"].append(
                            {
                                "id": record_id,
                                "filename": filename,
                                "path": str(path),
                                "fields": [],
                                "blocked_fields": [],
                                "reason": "No había campos definidos pendientes de aplicar.",
                            }
                        )
                        continue

                    if path.suffix.lower() not in MP4_METADATA_EXTENSIONS:
                        reason = (
                            f"El formato {path.suffix.lower() or '(sin extensión)'} "
                            "no admite esta escritura de metadatos; solo MP4/M4V."
                        )
                        self._persist_state(
                            record_id,
                            "unsupported",
                            applied_fields,
                            reason,
                        )
                        report["unsupported"].append(
                            {
                                "id": record_id,
                                "filename": filename,
                                "path": relative_path,
                                "reason": reason,
                            }
                        )
                        continue

                    normal_updates = {
                        key: value
                        for key, value in remaining.items()
                        if key in COLUMN_TO_ATOM
                    }
                    comment_updates = {
                        key: value
                        for key, value in remaining.items()
                        if key in comment_field_keys
                    }

                    blocked_fields: list[str] = []
                    invalid_pair_fields = sorted(
                        key
                        for key in ("track", "disk")
                        if key in normal_updates
                        and not is_valid_mp4_pair_value(normal_updates[key])
                    )
                    for key in invalid_pair_fields:
                        normal_updates.pop(key, None)
                    blocked_fields.extend(invalid_pair_fields)

                    blocked_comment_fields: list[str] = []
                    if comment_updates:
                        comment_status, _raw_comment = (
                            comment_status_from_path(str(path))
                        )
                        if comment_status == "foreign":
                            blocked_comment_fields = sorted(comment_updates)
                            blocked_fields.extend(blocked_comment_fields)
                            comment_updates = {}

                    updates = {**normal_updates, **comment_updates}
                    
                    if updates:
                        save_mp4_updates(str(path), updates)
                        _verify_mp4_updates(str(path), updates)
                        applied_fields = list(
                            dict.fromkeys(applied_fields + sorted(updates))
                        )

                    if blocked_fields:
                        reason_parts = []
                        if invalid_pair_fields:
                            reason_parts.append(
                                "Valores inválidos para: "
                                + ", ".join(invalid_pair_fields)
                                + ". Corrige esos campos en la ficha ficticia."
                            )
                        if blocked_comment_fields:
                            reason_parts.append(
                                "Se conservaron los comentarios ajenos a FrameEtude."
                            )
                        reason = " ".join(reason_parts)
                        next_status = (
                            "partial" if applied_fields else "blocked"
                        )
                        report_key = next_status
                    else:
                        reason = ""
                        next_status = "applied"
                        report_key = "applied"

                    self._persist_state(
                        record_id,
                        next_status,
                        applied_fields,
                        reason,
                    )
                    report[report_key].append(
                        {
                            "id": record_id,
                            "filename": filename,
                            "path": str(path),
                            "fields": sorted(updates),
                            "blocked_fields": list(blocked_fields),
                            "reason": reason,
                        }
                    )
                except Exception as error:
                    reason = str(error)
                    error_traceback = traceback.format_exc()
                    stored_error = (
                        f"{reason}\n\nTraceback:\n{error_traceback}"
                    )
                    try:
                        current_record = self._load_current_record(record_id)
                        current_applied = _clean_string_list(
                            current_record.get("metadata_applied_fields", [])
                        )
                        self._persist_state(
                            record_id,
                            "failed",
                            current_applied,
                            stored_error,
                        )
                    except Exception as persist_error:
                        reason += (
                            f" Además, no se pudo guardar el estado: {persist_error}"
                        )
                    report["failed"].append(
                        {
                            "id": record_id,
                            "filename": requested_filename,
                            "path": _clean_text(
                                requested_record.get("matched_path", "")
                            ),
                            "reason": reason,
                            "traceback": error_traceback,
                        }
                    )
            finally:
                with _VIRTUAL_FILE_ACTIVE_IDS_LOCK:
                    _ACTIVE_VIRTUAL_FILE_IDS.discard(record_id)

        self.progress.emit(total, total, "")
        self.completed.emit(report)


class YearPlannerMetadataSyncThread(QtCore.QThread):
    """
    Reconcile After of... only for physical files in the current schedule.

    Paths outside the plan are never enumerated or modified. The ownership
    key identifies values written by the planner while the files remain
    scheduled; removing a file from the plan leaves its existing metadata intact.
    """

    progress = QtCore.pyqtSignal(int, int, str)
    completed = QtCore.pyqtSignal(object)

    def __init__(
        self,
        master_path: str,
        current_schedule: dict[str, list[str]],
        parent=None,
    ):
        super().__init__(parent)
        self.master_path = master_path
        self.current_schedule = {
            day: list(paths) for day, paths in current_schedule.items()
        }

    def run(self) -> None:
        """Always notify the UI, even if scanning fails unexpectedly."""
        try:
            self._run_sync()
        except Exception as error:
            self.completed.emit(
                {
                    "updated": [],
                    "unchanged": [],
                    "unsupported": [],
                    "missing": [],
                    "blocked": [],
                    "failed": [
                        {
                            "path": "",
                            "reason": f"Error inesperado al sincronizar After of...: {error}",
                        }
                    ],
                }
            )

    def _run_sync(self) -> None:
        report: dict[str, list[dict[str, str]]] = {
            "updated": [],
            "unchanged": [],
            "unsupported": [],
            "missing": [],
            "blocked": [],
            "failed": [],
        }

        try:
            current_links = build_predecessor_map(self.current_schedule)
            master = Path(self.master_path).expanduser().resolve()
            if not master.is_dir():
                raise FileNotFoundError(f"No existe la carpeta master: {master}")
        except Exception as error:
            report["failed"].append({"path": "", "reason": str(error)})
            self.completed.emit(report)
            return

        total = max(1, len(current_links))
        progress_index = 0

        # Iterate the plan's sequence directly. Do not walk the annual master:
        # files outside the current plan must remain untouched.
        for relative_path, desired_after in current_links.items():
            if self.isInterruptionRequested():
                break

            progress_index += 1
            if Path(relative_path).suffix.lower() not in MP4_METADATA_EXTENSIONS:
                report["unsupported"].append(
                    {
                        "path": relative_path,
                        "reason": "El archivo no es MP4/M4V; no admite este campo.",
                    }
                )
                self.progress.emit(progress_index, total, relative_path)
                continue

            try:
                path = _resolve_master_file(master, relative_path)
                if not path.is_file():
                    report["missing"].append(
                        {
                            "path": relative_path,
                            "reason": (
                                "El MP4/M4V no existe o no es accesible "
                                "dentro de master."
                            ),
                        }
                    )
                    self.progress.emit(progress_index, total, relative_path)
                    continue

                status, raw_comment = comment_status_from_path(str(path))
                if status == "foreign":
                    report["blocked"].append(
                        {
                            "path": relative_path,
                            "reason": (
                                "El comentario ©cmt contiene datos ajenos "
                                "a FrameEtude; se conservó sin modificar."
                            ),
                        }
                    )
                    self.progress.emit(progress_index, total, relative_path)
                    continue

                payload = _comment_payload(status, raw_comment)
                stored_after = _stored_text(payload, "after_of_episode")
                is_planner_owned = (
                    _stored_text(payload, PLANNER_OWNERSHIP_KEY)
                    == PLANNER_OWNERSHIP_VALUE
                )

                if is_planner_owned and stored_after == desired_after:
                    report["unchanged"].append({"path": relative_path})
                else:
                    save_mp4_updates(
                        str(path),
                        {
                            "after_of_episode": desired_after,
                            PLANNER_OWNERSHIP_KEY: PLANNER_OWNERSHIP_VALUE,
                        },
                    )
                    report["updated"].append({"path": relative_path})
            except Exception as error:
                report["failed"].append(
                    {"path": relative_path, "reason": str(error)}
                )

            self.progress.emit(progress_index, total, relative_path)

        self.completed.emit(report)
