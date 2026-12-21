from __future__ import annotations

import os
from pathlib import Path, PurePosixPath

from PyQt6 import QtCore

from metadata_edit_lib import (
    comment_display_value,
    comment_status_from_path,
    save_mp4_updates,
)


MP4_METADATA_EXTENSIONS = frozenset({".mp4", ".m4v"})


def build_predecessor_map(
    scheduled_paths: dict[str, list[str]],
) -> dict[str, str]:
    """
    Flatten the annual schedule in chronological/day order.

    Every scheduled item maps to the relative path of the immediately
    preceding item. The first item maps to an empty string.
    """
    result: dict[str, str] = {}
    previous = ""
    for _day, paths in sorted(scheduled_paths.items()):
        for relative_path in paths:
            if relative_path in result:
                raise ValueError(
                    f"El archivo aparece más de una vez en la secuencia: "
                    f"{relative_path}"
                )
            result[relative_path] = previous
            previous = relative_path
    return result


def _resolve_master_file(master_path: str | Path, relative_path: str) -> Path:
    relative = PurePosixPath(str(relative_path).replace("\\", "/"))
    if (
        not relative.parts
        or relative.is_absolute()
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


class YearPlannerMetadataSyncThread(QtCore.QThread):
    """Synchronize after_of_episode tags without blocking the planner UI."""

    progress = QtCore.pyqtSignal(int, int, str)
    completed = QtCore.pyqtSignal(object)

    def __init__(
        self,
        master_path: str,
        previous_schedule: dict[str, list[str]],
        current_schedule: dict[str, list[str]],
        parent=None,
    ):
        super().__init__(parent)
        self.master_path = master_path
        self.previous_schedule = {
            day: list(paths) for day, paths in previous_schedule.items()
        }
        self.current_schedule = {
            day: list(paths) for day, paths in current_schedule.items()
        }

    def run(self) -> None:
        report: dict[str, list[dict[str, str]]] = {
            "updated": [],
            "unchanged": [],
            "unsupported": [],
            "missing": [],
            "blocked": [],
            "preserved": [],
            "failed": [],
        }

        try:
            current_links = build_predecessor_map(self.current_schedule)
            previous_links = build_predecessor_map(self.previous_schedule)
        except Exception as error:
            report["failed"].append(
                {"path": "", "reason": str(error)}
            )
            self.completed.emit(report)
            return

        operations: list[tuple[str, str, str | None]] = []
        for relative_path, predecessor in current_links.items():
            operations.append((relative_path, predecessor, None))

        current_paths = set(current_links)
        for relative_path, old_predecessor in previous_links.items():
            if relative_path in current_paths or not old_predecessor:
                continue
            # Clear a removed/unassigned link only if the tag still contains
            # the value previously written by the planner. Manual changes win.
            operations.append((relative_path, "", old_predecessor))

        total = len(operations)
        if total == 0:
            self.completed.emit(report)
            return

        for index, (relative_path, desired_value, expected_old) in enumerate(
            operations, start=1
        ):
            display_path = relative_path
            try:
                path = _resolve_master_file(self.master_path, relative_path)
                if path.suffix.lower() not in MP4_METADATA_EXTENSIONS:
                    report["unsupported"].append(
                        {
                            "path": display_path,
                            "reason": "El archivo no es MP4/M4V; no admite este campo.",
                        }
                    )
                    self.progress.emit(index, total, display_path)
                    continue

                if not path.is_file():
                    report["missing"].append(
                        {
                            "path": display_path,
                            "reason": "El archivo ya no existe o no es un archivo regular.",
                        }
                    )
                    self.progress.emit(index, total, display_path)
                    continue

                status, raw_comment = comment_status_from_path(str(path))
                if status == "foreign":
                    report["blocked"].append(
                        {
                            "path": display_path,
                            "reason": (
                                "El comentario ©cmt contiene datos ajenos a "
                                "FrameEtude; se conservó sin modificar."
                            ),
                        }
                    )
                    self.progress.emit(index, total, display_path)
                    continue

                current_value = (
                    comment_display_value(raw_comment, "after_of_episode")
                    if status == "ours"
                    else ""
                )

                if expected_old is not None and current_value != expected_old:
                    report["preserved"].append(
                        {
                            "path": display_path,
                            "reason": (
                                "El valor actual de After of... fue cambiado "
                                "manualmente; no se sobrescribió."
                            ),
                        }
                    )
                    self.progress.emit(index, total, display_path)
                    continue

                if current_value == desired_value:
                    report["unchanged"].append({"path": display_path})
                    self.progress.emit(index, total, display_path)
                    continue

                save_mp4_updates(
                    str(path),
                    {"after_of_episode": desired_value},
                )
                report["updated"].append({"path": display_path})
            except Exception as error:
                report["failed"].append(
                    {"path": display_path, "reason": str(error)}
                )

            self.progress.emit(index, total, display_path)

        self.completed.emit(report)
