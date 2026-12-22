from __future__ import annotations

import os
from pathlib import Path
from typing import TypedDict

import config


MASTER_MARKER = "___["
# Keep the inventory aligned with FrameEtude's configured video formats.
# The file table also accepts M4V, although the older shared config omitted it.
VIDEO_EXTENSIONS = frozenset(
    str(extension).lower() for extension in config.VIDEO_EXTS
) | {".m4v"}


class InventoryEntry(TypedDict):
    """One video discovered under a year's master directory."""

    path: str
    relative_path: str
    source_folder: str
    filename: str
    extension: str


class YearInventory(TypedDict):
    """Files discovered for one year, ready for the planner UI."""

    year: str
    master_path: str
    files: list[InventoryEntry]


def _normalize_year(year: int | str) -> str:
    value = str(year).strip()
    if len(value) != 4 or not value.isdigit():
        raise ValueError(f"Año inválido: {year!r}")

    numeric_year = int(value)
    if numeric_year < 1900 or numeric_year > 3000:
        raise ValueError(f"Año fuera de rango: {numeric_year}")

    return value


def find_master_folder(
    year: int | str,
    base_root: str | Path | None = None,
) -> Path:
    """
    Locate the master directory for a year.

    Prefer the established year prefix (year - 2003) and retain compatibility
    with legacy years whose single master directory does not use that prefix.
    Ambiguous master directories are rejected instead of choosing one silently.
    """
    year_text = _normalize_year(year)
    root = Path(base_root) if base_root is not None else Path(config.BASE_INTERNAL_ROOT)
    year_dir = root.expanduser() / year_text

    if not year_dir.is_dir():
        raise FileNotFoundError(f"No existe la carpeta del año: {year_dir}")

    try:
        candidates = sorted(
            (
                entry
                for entry in year_dir.iterdir()
                if entry.is_dir() and MASTER_MARKER in entry.name
            ),
            key=lambda entry: entry.name.casefold(),
        )
    except OSError as error:
        raise OSError(f"No se pudo leer la carpeta del año: {year_dir}") from error

    if not candidates:
        raise FileNotFoundError(
            f"No se encontró una carpeta master con '{MASTER_MARKER}' en {year_dir}"
        )

    expected_prefix = f"{int(year_text) - 2003:02d}. "
    preferred = [
        candidate
        for candidate in candidates
        if candidate.name.startswith(expected_prefix)
    ]

    if len(preferred) == 1:
        return preferred[0]

    if len(preferred) > 1:
        candidates = preferred
    elif len(candidates) == 1:
        # Older year folders may predate the current numeric prefix convention.
        return candidates[0]

    names = ", ".join(candidate.name for candidate in candidates)
    raise ValueError(
        f"Hay varias carpetas master para {year_text}; no se puede elegir "
        f"una automáticamente: {names}"
    )


def is_valid_source_folder(folder: str | Path) -> bool:
    """
    Apply the same source-folder exclusions used by phase_gen.pyw.

    - Folders containing 'sh_' are excluded.
    - Folders containing '_eps' are included only when they end in '.on'.
    - Folders containing 'sp' are included only when they end in '.on'.
    """
    name = Path(folder).name.lower()

    if "sh_" in name:
        return False

    if "_eps" in name and not name.endswith(".on"):
        return False

    if "sp" in name and not name.endswith(".on"):
        return False

    return True


def collect_master_video_files(
    master_dir: str | Path,
) -> list[InventoryEntry]:
    """
    Recursively collect supported video files beneath a master directory.

    Paths intended for later Markdown persistence are stored relative to
    master_dir and use forward slashes. Absolute paths are included only for
    current-session file access by the planner UI.
    """
    master_path = Path(master_dir).expanduser()
    if not master_path.is_dir():
        raise FileNotFoundError(f"No existe la carpeta master: {master_path}")

    master_path = master_path.absolute()
    entries: list[InventoryEntry] = []
    walk_errors: list[OSError] = []

    def record_walk_error(error: OSError) -> None:
        walk_errors.append(error)

    for current_dir, directory_names, filenames in os.walk(
        master_path,
        topdown=True,
        onerror=record_walk_error,
        followlinks=False,
    ):
        directory_names.sort(key=str.casefold)
        current_path = Path(current_dir)

        for filename in filenames:
            candidate = current_path / filename
            extension = candidate.suffix.lower()

            if extension not in VIDEO_EXTENSIONS:
                continue

            if candidate.is_symlink() or not candidate.is_file():
                continue

            relative_path = candidate.relative_to(master_path)
            # phase_gen.pyw filters the immediate child folder under master.
            # Apply the same rule even when a video is nested more deeply.
            if relative_path.parts and not is_valid_source_folder(
                master_path / relative_path.parts[0]
            ):
                continue

            relative_folder = (
                ""
                if relative_path.parent == Path(".")
                else relative_path.parent.as_posix()
            )

            entries.append(
                {
                    "path": str(candidate),
                    "relative_path": relative_path.as_posix(),
                    "source_folder": relative_folder,
                    "filename": candidate.name,
                    "extension": extension,
                }
            )

    if walk_errors:
        first_error = walk_errors[0]
        raise OSError(
            "El inventario quedó incompleto porque no se pudo leer "
            f"'{first_error.filename or master_path}': {first_error}"
        ) from first_error

    entries.sort(
        key=lambda entry: (
            entry["source_folder"].casefold(),
            entry["filename"].casefold(),
            entry["relative_path"].casefold(),
        )
    )
    return entries


def scan_year_inventory(
    year: int | str,
    base_root: str | Path | None = None,
) -> YearInventory:
    """Find a year's master directory and return its complete video inventory."""
    year_text = _normalize_year(year)
    master_path = find_master_folder(year_text, base_root=base_root)

    return {
        "year": year_text,
        "master_path": str(master_path.absolute()),
        "files": collect_master_video_files(master_path),
    }
