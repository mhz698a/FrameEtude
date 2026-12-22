from __future__ import annotations

import json
import os
import re
import stat
import tempfile
import threading
import uuid
from datetime import date
from pathlib import Path, PurePosixPath
from typing import TypedDict
from urllib.parse import quote, unquote

from year_planner_inventory import find_master_folder


START_MARKER = "<!-- FRAMEETUDE:YEAR-PLANNER:START -->"
END_MARKER = "<!-- FRAMEETUDE:YEAR-PLANNER:END -->"
VIRTUAL_FILES_START_MARKER = "<!-- FRAMEETUDE:VIRTUAL-FILES:START -->"
VIRTUAL_FILES_END_MARKER = "<!-- FRAMEETUDE:VIRTUAL-FILES:END -->"
VIRTUAL_VIDEO_EXTENSIONS = frozenset(
    {".mp4", ".m4v", ".mov", ".mkv", ".avi", ".wmv", ".flv"}
)
VIRTUAL_PLAN_PATH_PREFIX = "__frameetude_virtual__"
VIRTUAL_PLAN_PATH_SUFFIX = ".virtual"

_YEAR_MARKDOWN_LOCK = threading.RLock()
PENDING_HEADING = "### Pendientes de fecha"
_TICK = chr(96)
_CODE_ITEM_RE = re.compile(
    r"^\s*-\s+(" + re.escape(_TICK) + r"+)(.*?)\1\s*$"
)
_NUMBERED_ITEM_RE = re.compile(
    r"^\s*\d+\.\s+(" + re.escape(_TICK) + r"+)(.*?)\1\s*$"
)
_DAY_HEADING_RE = re.compile(r"^###\s+(\d{4}-\d{2}-\d{2})\s*$")


class YearPlan(TypedDict):
    year: str
    markdown_path: str
    pending_paths: list[str]
    scheduled_paths: dict[str, list[str]]


class VirtualFileRecord(TypedDict):
    """Metadata reserved for a video that has not arrived yet."""

    id: str
    year: str
    filename: str
    relative_folder: str
    metadata: dict[str, str]
    status: str
    matched_path: str
    conflict_reason: str
    metadata_status: str
    metadata_applied_fields: list[str]
    metadata_error: str


def _normalize_year(year: int | str) -> str:
    value = str(year).strip()
    if len(value) != 4 or not value.isdigit():
        raise ValueError(f"Año inválido: {year!r}")
    numeric_year = int(value)
    if numeric_year < 1900 or numeric_year > 3000:
        raise ValueError(f"Año fuera de rango: {numeric_year}")
    return value


def resolve_year_markdown_path(
    year: int | str,
    master_path: str | Path | None = None,
    base_root: str | Path | None = None,
) -> Path:
    """Resolve the wroad destination used by phase_gen.pyw."""
    year_text = _normalize_year(year)
    master_dir = (
        Path(master_path).expanduser()
        if master_path is not None
        else find_master_folder(year_text, base_root=base_root)
    )
    if not master_dir.is_dir():
        raise FileNotFoundError(f"No existe la carpeta master: {master_dir}")

    prefix = f"{int(year_text) - 2003:02d}"
    expected = master_dir / f"{prefix}. wroad"
    if expected.exists():
        if not expected.is_dir():
            raise NotADirectoryError(f"La ruta wroad no es una carpeta: {expected}")
        wroad_dir = expected
    else:
        try:
            candidates = sorted(
                (
                    child
                    for child in master_dir.iterdir()
                    if child.is_dir() and child.name.casefold().endswith("wroad")
                ),
                key=lambda child: child.name.casefold(),
            )
        except OSError as error:
            raise OSError(f"No se pudo leer la carpeta master: {master_dir}") from error

        if len(candidates) > 1:
            names = ", ".join(candidate.name for candidate in candidates)
            raise ValueError(
                f"Hay varias carpetas wroad dentro de {master_dir}: {names}"
            )
        wroad_dir = candidates[0] if candidates else expected

    return wroad_dir / f"The_Year_{year_text}.md"


def _find_marked_section(
    markdown: str,
    start_marker: str,
    end_marker: str,
    section_name: str,
) -> tuple[int, int] | None:
    starts = [
        match.start()
        for match in re.finditer(re.escape(start_marker), markdown)
    ]
    ends = [
        match.start()
        for match in re.finditer(re.escape(end_marker), markdown)
    ]

    if not starts and not ends:
        return None
    if len(starts) != 1 or len(ends) != 1 or ends[0] < starts[0]:
        raise ValueError(
            f"La sección administrada de {section_name} está incompleta o "
            "duplicada. No se modificó el Markdown."
        )
    return starts[0], ends[0] + len(end_marker)


def _find_managed_section(markdown: str) -> tuple[int, int] | None:
    return _find_marked_section(
        markdown,
        START_MARKER,
        END_MARKER,
        "planeador",
    )


def _find_virtual_files_section(markdown: str) -> tuple[int, int] | None:
    return _find_marked_section(
        markdown,
        VIRTUAL_FILES_START_MARKER,
        VIRTUAL_FILES_END_MARKER,
        "archivos ficticios",
    )


def extract_planner_section(markdown: str) -> str | None:
    """Return the complete marked section without changing surrounding text."""
    bounds = _find_managed_section(markdown)
    if bounds is None:
        return None
    start, end = bounds
    return markdown[start:end]


def merge_planner_section(markdown: str, section: str) -> str:
    """
    Replace only the marked planner section, or append it when absent.
    All Markdown outside the markers remains unchanged.
    """
    newline = "\r\n" if "\r\n" in markdown else "\n"
    normalized_section = section.replace("\r\n", "\n").replace("\n", newline)
    bounds = _find_managed_section(markdown)
    if bounds is not None:
        start, end = bounds
        return markdown[:start] + normalized_section + markdown[end:]

    if not markdown:
        return normalized_section + newline

    if markdown.endswith(newline * 2):
        separator = ""
    elif markdown.endswith(newline):
        separator = newline
    else:
        separator = newline * 2
    return markdown + separator + normalized_section + newline

def extract_virtual_files_section(markdown: str) -> str | None:
    """Return the complete marked virtual-file block without altering it."""
    bounds = _find_virtual_files_section(markdown)
    if bounds is None:
        return None
    start, end = bounds
    return markdown[start:end]


def merge_virtual_files_section(markdown: str, section: str) -> str:
    """Replace or append only the virtual-file block."""
    newline = "\r\n" if "\r\n" in markdown else "\n"
    normalized_section = section.replace("\r\n", "\n").replace("\n", newline)
    bounds = _find_virtual_files_section(markdown)
    if bounds is not None:
        start, end = bounds
        return markdown[:start] + normalized_section + markdown[end:]

    if not markdown:
        return normalized_section + newline

    if markdown.endswith(newline * 2):
        separator = ""
    elif markdown.endswith(newline):
        separator = newline
    else:
        separator = newline * 2
    return markdown + separator + normalized_section + newline


def preserve_planner_section(
    generated_markdown: str,
    previous_markdown: str,
) -> str:
    """Carry both managed planner blocks into freshly generated inventory Markdown."""
    planner_section = extract_planner_section(previous_markdown)
    if planner_section is not None:
        generated_markdown = merge_planner_section(
            generated_markdown,
            planner_section,
        )

    virtual_section = extract_virtual_files_section(previous_markdown)
    if virtual_section is not None:
        generated_markdown = merge_virtual_files_section(
            generated_markdown,
            virtual_section,
        )
    return generated_markdown

def _validate_relative_path(value: str) -> str:
    path_text = str(value).replace("\\", "/")
    path = PurePosixPath(path_text)
    if (
        not path_text
        or not path.parts
        or path.is_absolute()
        or path_text.startswith("//")
        or any(part in {"", ".", ".."} for part in path.parts)
        or (path.parts and ":" in path.parts[0])
    ):
        raise ValueError(f"Referencia relativa inválida en el plan: {value!r}")
    return path.as_posix()


def _encode_path(value: str) -> str:
    return quote(_validate_relative_path(value), safe="/._-")


def _decode_code_item(match: re.Match[str]) -> str:
    return _validate_relative_path(unquote(match.group(2)))


def _validate_day(day: str, year: str) -> str:
    try:
        parsed = date.fromisoformat(day)
    except ValueError as error:
        raise ValueError(f"Fecha inválida en el plan: {day!r}") from error
    if parsed.year != int(year):
        raise ValueError(f"La fecha {day} no pertenece al año activo {year}.")
    return parsed.isoformat()


def render_planner_section(
    year: int | str,
    pending_paths: list[str],
    scheduled_paths: dict[str, list[str]],
) -> str:
    """Render the machine-managed annual planner section."""
    year_text = _normalize_year(year)
    pending = [_validate_relative_path(path) for path in pending_paths]
    scheduled: dict[str, list[str]] = {}

    for day, paths in sorted(scheduled_paths.items()):
        valid_day = _validate_day(day, year_text)
        scheduled[valid_day] = [
            _validate_relative_path(path) for path in paths
        ]

    all_paths = list(pending)
    for paths in scheduled.values():
        all_paths.extend(paths)
    if len(all_paths) != len(set(all_paths)):
        raise ValueError("Un archivo aparece más de una vez en el plan.")

    lines = [
        START_MARKER,
        "## Planeador anual",
        "",
        PENDING_HEADING,
    ]
    if pending:
        lines.extend(
            f"- {_TICK}{_encode_path(path)}{_TICK}" for path in pending
        )
    else:
        lines.append("_Ninguno._")

    for day, paths in scheduled.items():
        lines.extend(["", f"### {day}"])
        if paths:
            lines.extend(
                f"{index}. {_TICK}{_encode_path(path)}{_TICK}"
                for index, path in enumerate(paths, start=1)
            )
        else:
            lines.append("_Sin archivos programados._")

    lines.append(END_MARKER)
    return "\n".join(lines)


def parse_planner_section(
    markdown: str,
    year: int | str,
) -> tuple[list[str], dict[str, list[str]]]:
    """Parse pending and scheduled relative paths from the managed section."""
    year_text = _normalize_year(year)
    section = extract_planner_section(markdown)
    if section is None:
        return [], {}
    if section.count(PENDING_HEADING) != 1:
        raise ValueError(
            "La sección del planeador debe contener exactamente un bloque "
            "de pendientes. No se modificó el Markdown."
        )

    pending: list[str] = []
    scheduled: dict[str, list[str]] = {}
    mode: str | None = None
    active_day: str | None = None

    for line in section.splitlines():
        stripped = line.strip()
        if stripped == PENDING_HEADING:
            mode = "pending"
            active_day = None
            continue

        day_match = _DAY_HEADING_RE.fullmatch(stripped)
        if day_match:
            active_day = _validate_day(day_match.group(1), year_text)
            scheduled.setdefault(active_day, [])
            mode = "scheduled"
            continue

        if stripped.startswith("### "):
            raise ValueError(
                f"Encabezado de día inválido en el plan: {stripped}"
            )
        if stripped in {START_MARKER, END_MARKER, "## Planeador anual"}:
            continue
        if stripped.startswith("#"):
            raise ValueError(f"Encabezado inesperado en el plan: {stripped}")

        if mode == "pending":
            if not stripped or stripped == "_Ninguno._":
                continue
            match = _CODE_ITEM_RE.fullmatch(line)
            if not match:
                raise ValueError(
                    f"Elemento pendiente con formato inválido: {stripped}"
                )
            pending.append(_decode_code_item(match))
        elif mode == "scheduled" and active_day is not None:
            if not stripped or stripped == "_Sin archivos programados._":
                continue
            match = _NUMBERED_ITEM_RE.fullmatch(line)
            if not match:
                raise ValueError(
                    f"Elemento programado con formato inválido: {stripped}"
                )
            scheduled[active_day].append(_decode_code_item(match))
        elif stripped:
            raise ValueError(
                f"Contenido fuera de una sección conocida del planeador: {stripped}"
            )

    all_paths = list(pending)
    for paths in scheduled.values():
        all_paths.extend(paths)
    if len(all_paths) != len(set(all_paths)):
        raise ValueError("El Markdown contiene archivos duplicados en el plan.")

    return pending, scheduled


def virtual_plan_path(record_id: str) -> str:
    """Return a stable, non-file path used to store a virtual item in the plan."""
    try:
        identifier = uuid.UUID(str(record_id)).hex
    except (ValueError, AttributeError) as error:
        raise ValueError("El ID del archivo ficticio no es válido.") from error
    return (
        f"{VIRTUAL_PLAN_PATH_PREFIX}/"
        f"{identifier}{VIRTUAL_PLAN_PATH_SUFFIX}"
    )


def virtual_file_id_from_plan_path(relative_path: str) -> str | None:
    """Return the virtual-file ID for a reserved planner reference, if valid."""
    normalized = str(relative_path or "").replace("\\", "/")
    parts = PurePosixPath(normalized).parts
    if (
        len(parts) != 2
        or parts[0] != VIRTUAL_PLAN_PATH_PREFIX
        or not parts[1].endswith(VIRTUAL_PLAN_PATH_SUFFIX)
    ):
        return None

    identifier_text = parts[1][:-len(VIRTUAL_PLAN_PATH_SUFFIX)]
    try:
        return uuid.UUID(identifier_text).hex
    except (ValueError, AttributeError):
        return None


def _validate_relative_folder(value: str) -> str:
    folder = str(value or "").replace("\\", "/").strip()
    if not folder:
        return ""
    return _validate_relative_path(folder)


def _validate_virtual_file_record(
    value: dict[str, object],
    year: int | str,
) -> VirtualFileRecord:
    year_text = _normalize_year(year)
    if not isinstance(value, dict):
        raise ValueError("Cada archivo ficticio debe ser un objeto.")

    identifier = str(value.get("id", "")).strip().lower()
    try:
        identifier = uuid.UUID(identifier).hex
    except (ValueError, AttributeError) as error:
        raise ValueError("El identificador del archivo ficticio no es válido.") from error

    record_year = _normalize_year(str(value.get("year", year_text)))
    if record_year != year_text:
        raise ValueError(
            f"El archivo ficticio {identifier} pertenece al año {record_year}, "
            f"no al año activo {year_text}."
        )

    filename = str(value.get("filename", "")).strip()
    if (
        not filename
        or filename in {".", ".."}
        or "/" in filename
        or "\\" in filename
        or ":" in filename
        or "\x00" in filename
        or Path(filename).name != filename
    ):
        raise ValueError(f"Nombre de archivo ficticio inválido: {filename!r}")
    if Path(filename).suffix.lower() not in VIRTUAL_VIDEO_EXTENSIONS:
        raise ValueError(
            f"Extensión no admitida para un archivo ficticio: {filename!r}"
        )

    relative_folder = _validate_relative_folder(
        str(value.get("relative_folder", ""))
    )
    raw_metadata = value.get("metadata", {})
    if not isinstance(raw_metadata, dict):
        raise ValueError(f"Los metadatos de {filename} deben ser un objeto.")

    metadata: dict[str, str] = {}
    for raw_key, raw_value in raw_metadata.items():
        key = str(raw_key).strip()
        if not re.fullmatch(r"[a-z][a-z0-9_]*", key):
            raise ValueError(f"Clave de metadatos inválida: {key!r}")
        if not isinstance(raw_value, str):
            raise ValueError(
                f"El valor de metadatos '{key}' debe ser texto."
            )
        if "\x00" in raw_value:
            raise ValueError(f"El valor de metadatos '{key}' contiene caracteres inválidos.")
        metadata[key] = raw_value

    status = str(value.get("status", "pending")).strip().lower()
    if status not in {"pending", "matched", "conflict"}:
        raise ValueError(f"Estado de archivo ficticio inválido: {status!r}")

    matched_path = str(value.get("matched_path", "")).strip()
    if matched_path:
        matched_path = _validate_relative_path(matched_path)
    if status == "matched" and not matched_path:
        raise ValueError(
            f"El archivo ficticio {filename} figura como asociado pero no tiene ruta real."
        )

    conflict_reason = str(value.get("conflict_reason", "")).strip()
    if status != "conflict":
        conflict_reason = ""

    metadata_status = str(
        value.get("metadata_status", "pending")
    ).strip().lower()
    if metadata_status not in {
        "pending", "applying", "applied", "partial",
        "blocked", "failed", "unsupported",
    }:
        raise ValueError(
            f"Estado de aplicación de metadatos inválido: {metadata_status!r}"
        )

    raw_applied_fields = value.get("metadata_applied_fields", [])
    if not isinstance(raw_applied_fields, list):
        raise ValueError(
            f"Los campos aplicados de {filename} deben ser una lista."
        )
    metadata_applied_fields = []
    for raw_key in raw_applied_fields:
        key = str(raw_key).strip()
        if not re.fullmatch(r"[a-z][a-z0-9_]*", key):
            raise ValueError(f"Campo aplicado inválido: {key!r}")
        if key not in metadata:
            raise ValueError(
                f"El campo aplicado '{key}' no existe en los metadatos de {filename}."
            )
        if key not in metadata_applied_fields:
            metadata_applied_fields.append(key)

    metadata_error = str(value.get("metadata_error", "")).strip()

    return {
        "id": identifier,
        "year": year_text,
        "filename": filename,
        "relative_folder": relative_folder,
        "metadata": metadata,
        "status": status,
        "matched_path": matched_path,
        "conflict_reason": conflict_reason,
        "metadata_status": metadata_status,
        "metadata_applied_fields": metadata_applied_fields,
        "metadata_error": metadata_error,
    }


def new_virtual_file_record(
    year: int | str,
    filename: str,
    relative_folder: str = "",
    metadata: dict[str, str] | None = None,
) -> VirtualFileRecord:
    """Create and validate a pending virtual-file record."""
    record: dict[str, object] = {
        "id": uuid.uuid4().hex,
        "year": _normalize_year(year),
        "filename": filename,
        "relative_folder": relative_folder,
        "metadata": dict(metadata or {}),
        "status": "pending",
        "matched_path": "",
        "conflict_reason": "",
        "metadata_status": "pending",
        "metadata_applied_fields": [],
        "metadata_error": "",
    }
    return _validate_virtual_file_record(record, year)


def render_virtual_files_section(
    year: int | str,
    virtual_files: list[dict[str, object]],
) -> str:
    """Render all virtual-file definitions into their independent Markdown block."""
    year_text = _normalize_year(year)
    normalized = [
        _validate_virtual_file_record(record, year_text)
        for record in virtual_files
    ]
    identifiers = [record["id"] for record in normalized]
    if len(identifiers) != len(set(identifiers)):
        raise ValueError("Hay identificadores duplicados en los archivos ficticios.")

    payload = json.dumps(
        normalized,
        ensure_ascii=False,
        indent=2,
        sort_keys=True,
    )
    return "\n".join(
        [
            VIRTUAL_FILES_START_MARKER,
            "## Archivos ficticios",
            "",
            "~~~json",
            payload,
            "~~~",
            VIRTUAL_FILES_END_MARKER,
        ]
    )


def parse_virtual_files_section(
    markdown: str,
    year: int | str,
) -> list[VirtualFileRecord]:
    """Parse and validate virtual-file definitions from the annual Markdown."""
    section = extract_virtual_files_section(markdown)
    if section is None:
        return []

    match = re.fullmatch(
        r"\s*" + re.escape(VIRTUAL_FILES_START_MARKER)
        + r"\s*## Archivos ficticios\s*~~~json\s*(.*?)\s*~~~\s*"
        + re.escape(VIRTUAL_FILES_END_MARKER) + r"\s*",
        section,
        flags=re.DOTALL,
    )
    if not match:
        raise ValueError(
            "El bloque de archivos ficticios tiene un formato inválido. "
            "No se modificó el Markdown."
        )

    try:
        payload = json.loads(match.group(1))
    except json.JSONDecodeError as error:
        raise ValueError(
            f"El JSON de archivos ficticios está dañado: {error}"
        ) from error

    if not isinstance(payload, list):
        raise ValueError("El bloque de archivos ficticios debe contener una lista.")

    records = [
        _validate_virtual_file_record(record, year)
        for record in payload
    ]
    identifiers = [record["id"] for record in records]
    if len(identifiers) != len(set(identifiers)):
        raise ValueError("El Markdown contiene identificadores ficticios duplicados.")
    return records


def load_virtual_files(
    year: int | str,
    master_path: str | Path | None = None,
    base_root: str | Path | None = None,
) -> dict[str, object]:
    """Load virtual-file records from the same The_Year_{year}.md document."""
    year_text = _normalize_year(year)
    markdown_path = resolve_year_markdown_path(
        year_text,
        master_path=master_path,
        base_root=base_root,
    )
    if markdown_path.exists():
        try:
            with markdown_path.open("r", encoding="utf-8", newline="") as stream:
                markdown = stream.read()
        except OSError as error:
            raise OSError(
                f"No se pudo leer el registro de archivos ficticios: {markdown_path}"
            ) from error
    else:
        markdown = ""

    return {
        "year": year_text,
        "markdown_path": str(markdown_path),
        "virtual_files": parse_virtual_files_section(markdown, year_text),
    }


def _save_virtual_files_locked(
    year: int | str,
    virtual_files: list[dict[str, object]],
    master_path: str | Path | None = None,
    base_root: str | Path | None = None,
) -> Path:
    """Atomically save virtual-file definitions without touching the planner block."""
    year_text = _normalize_year(year)
    markdown_path = resolve_year_markdown_path(
        year_text,
        master_path=master_path,
        base_root=base_root,
    )
    section = render_virtual_files_section(year_text, virtual_files)

    if markdown_path.exists():
        try:
            with markdown_path.open("r", encoding="utf-8", newline="") as stream:
                markdown = stream.read()
        except OSError as error:
            raise OSError(
                f"No se pudo leer el documento antes de guardar los archivos ficticios: "
                f"{markdown_path}"
            ) from error
    else:
        markdown = f"# The Year {year_text}\n"

    # Never replace a virtual-file block that cannot be parsed safely.
    parse_virtual_files_section(markdown, year_text)
    updated_markdown = merge_virtual_files_section(markdown, section)
    markdown_path.parent.mkdir(parents=True, exist_ok=True)

    temp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            newline="",
            prefix=f".{markdown_path.name}.",
            suffix=".tmp",
            dir=markdown_path.parent,
            delete=False,
        ) as stream:
            temp_path = Path(stream.name)
            stream.write(updated_markdown)
            stream.flush()
            os.fsync(stream.fileno())

        if markdown_path.exists():
            os.chmod(
                temp_path,
                stat.S_IMODE(markdown_path.stat().st_mode),
            )
        os.replace(temp_path, markdown_path)
        temp_path = None
    except OSError as error:
        raise OSError(
            f"No se pudieron guardar los archivos ficticios en {markdown_path}: {error}"
        ) from error
    finally:
        if temp_path is not None:
            try:
                temp_path.unlink(missing_ok=True)
            except OSError:
                pass

    return markdown_path


def save_virtual_files(
    year: int | str,
    virtual_files: list[dict[str, object]],
    master_path: str | Path | None = None,
    base_root: str | Path | None = None,
) -> Path:
    """Serialize virtual-file updates with annual planner document writes."""
    with _YEAR_MARKDOWN_LOCK:
        return _save_virtual_files_locked(
            year,
            virtual_files,
            master_path=master_path,
            base_root=base_root,
        )


def update_virtual_file_application_state(
    year: int | str,
    record_id: str,
    metadata_status: str,
    applied_fields: list[str],
    metadata_error: str,
    master_path: str | Path | None = None,
    base_root: str | Path | None = None,
) -> Path:
    """Atomically update one virtual-file application state in the shared Markdown."""
    with _YEAR_MARKDOWN_LOCK:
        stored = load_virtual_files(
            year,
            master_path=master_path,
            base_root=base_root,
        )
        records = [dict(item) for item in stored["virtual_files"]]
        target = next(
            (
                item for item in records
                if str(item.get("id", "")) == str(record_id)
            ),
            None,
        )
        if target is None:
            raise ValueError(
                "La ficha ficticia asociada ya no existe en The_Year."
            )

        target["metadata_status"] = metadata_status
        target["metadata_applied_fields"] = list(applied_fields)
        target["metadata_error"] = metadata_error
        return save_virtual_files(
            year,
            records,
            master_path=master_path,
            base_root=base_root,
        )


def _reconcile_virtual_file_records_locked(
    year: int | str,
    inventory_files: list[dict[str, str]],
    master_path: str | Path | None = None,
    base_root: str | Path | None = None,
) -> dict[str, object]:
    """
    Associate pending placeholders with unique real files by exact filename.

    Matching is case-insensitive but never fuzzy. If a previously matched
    physical path disappears from the inventory, its planner reference returns
    to the virtual item before matching again. Ambiguous candidates remain
    conflicts. The planner and virtual-file blocks are replaced in one atomic
    Markdown write.
    """
    year_text = _normalize_year(year)
    markdown_path = resolve_year_markdown_path(
        year_text,
        master_path=master_path,
        base_root=base_root,
    )

    if markdown_path.exists():
        try:
            with markdown_path.open("r", encoding="utf-8", newline="") as stream:
                markdown = stream.read()
        except OSError as error:
            raise OSError(
                f"No se pudo leer el documento para asociar archivos ficticios: "
                f"{markdown_path}"
            ) from error
    else:
        markdown = f"# The Year {year_text}\n"

    records = parse_virtual_files_section(markdown, year_text)

    def discard_virtual_duration_estimate(record: VirtualFileRecord) -> bool:
        metadata = dict(record.get("metadata", {}))
        if "duration" not in metadata:
            return False

        metadata.pop("duration", None)
        record["metadata"] = metadata
        record["metadata_applied_fields"] = [
            key
            for key in record.get("metadata_applied_fields", [])
            if key != "duration"
        ]

        # Older builds could mark a duration-only record unsupported because
        # estimated duration is display data, not an MP4 metadata atom.
        if (
            record.get("metadata_status") == "unsupported"
            and str(record.get("metadata_error", "")).startswith(
                "Campos sin soporte para escritura MP4:"
            )
        ):
            unsupported = {
                value.strip()
                for value in str(record.get("metadata_error", "")).split(":", 1)[-1].split(",")
                if value.strip()
            }
            if unsupported <= {"duration"}:
                record["metadata_status"] = "pending"
                record["metadata_error"] = ""

        return True

    if not records:
        return {
            "year": year_text,
            "markdown_path": str(markdown_path),
            "matched": [],
            "conflicts": [],
            "pending": [],
            "detached": [],
            "changed": False,
        }

    pending_paths, scheduled_paths = parse_planner_section(markdown, year_text)
    records_changed = False
    planner_changed = False
    detached: list[dict[str, str]] = []

    inventory_by_path = {
        str(entry.get("relative_path", "")).casefold(): str(
            entry.get("relative_path", "")
        )
        for entry in inventory_files
        if str(entry.get("relative_path", "")).strip()
    }

    # Recover matched records whose physical path no longer appears in the
    # annual inventory. Restore their virtual planner reference so the item is
    # visible and can be matched again without losing its schedule position.
    planned_before_recovery = set(pending_paths)
    for paths in scheduled_paths.values():
        planned_before_recovery.update(paths)

    for record in records:
        if record["status"] != "matched":
            continue

        old_path = record["matched_path"]
        current_path = inventory_by_path.get(old_path.casefold())
        current_filename = (
            Path(current_path).name if current_path else ""
        )
        if (
            current_path is not None
            and current_filename.casefold() == record["filename"].casefold()
        ):
            if discard_virtual_duration_estimate(record):
                records_changed = True
            continue

        virtual_path = virtual_plan_path(record["id"])
        virtual_already_planned = virtual_path in planned_before_recovery
        if old_path in pending_paths:
            if virtual_already_planned:
                pending_paths = [
                    path for path in pending_paths if path != old_path
                ]
            else:
                pending_paths = [
                    virtual_path if path == old_path else path
                    for path in pending_paths
                ]
            planner_changed = True

        for day, paths in list(scheduled_paths.items()):
            if old_path not in paths:
                continue
            if virtual_already_planned:
                scheduled_paths[day] = [
                    path for path in paths if path != old_path
                ]
            else:
                scheduled_paths[day] = [
                    virtual_path if path == old_path else path
                    for path in paths
                ]
            planner_changed = True

        record["status"] = "pending"
        record["matched_path"] = ""
        record["conflict_reason"] = ""
        record["metadata_status"] = "pending"
        record["metadata_applied_fields"] = []
        record["metadata_error"] = ""
        records_changed = True
        detached.append(
            {
                "id": record["id"],
                "filename": record["filename"],
                "previous_path": old_path,
            }
        )

    records_by_name: dict[str, list[VirtualFileRecord]] = {}
    active_records = [
        record for record in records
        if record["status"] in {"pending", "conflict"}
    ]
    for record in active_records:
        records_by_name.setdefault(
            record["filename"].casefold(), []
        ).append(record)

    files_by_name: dict[str, list[dict[str, str]]] = {}
    for entry in inventory_files:
        filename = str(entry.get("filename", ""))
        relative_path = _validate_relative_path(
            str(entry.get("relative_path", ""))
        )
        files_by_name.setdefault(filename.casefold(), []).append(
            {"filename": filename, "relative_path": relative_path}
        )

    planned_paths = set(pending_paths)
    for paths in scheduled_paths.values():
        planned_paths.update(paths)

    matched: list[dict[str, str]] = []
    conflicts: list[dict[str, str]] = []
    pending: list[dict[str, str]] = []

    for record in active_records:
        filename_key = record["filename"].casefold()
        physical_candidates = files_by_name.get(filename_key, [])
        duplicate_records = records_by_name.get(filename_key, [])

        reason = ""
        candidate_path = ""
        if len(duplicate_records) > 1:
            reason = (
                "Hay varios archivos ficticios con el mismo nombre. "
                "Cada nombre debe identificar una sola ficha."
            )
        elif len(physical_candidates) > 1:
            candidate_names = ", ".join(
                sorted(
                    item["relative_path"] for item in physical_candidates
                )
            )
            reason = (
                "Se encontraron varios videos con ese nombre: "
                f"{candidate_names}"
            )
        elif len(physical_candidates) == 1:
            candidate_path = physical_candidates[0]["relative_path"]
            virtual_path = virtual_plan_path(record["id"])
            virtual_is_planned = virtual_path in planned_paths
            real_is_planned = candidate_path in planned_paths

            if virtual_is_planned and real_is_planned:
                reason = (
                    "El video real ya está incluido en el plan y el ficticio "
                    "también. No se duplicó ni se cambió la programación."
                )

        previous_status = record["status"]
        previous_path = record["matched_path"]
        previous_reason = record["conflict_reason"]

        if reason:
            record["status"] = "conflict"
            record["matched_path"] = ""
            record["conflict_reason"] = reason
            conflicts.append(
                {
                    "id": record["id"],
                    "filename": record["filename"],
                    "reason": reason,
                }
            )
        elif candidate_path:
            duration_estimate_removed = discard_virtual_duration_estimate(record)
            record["status"] = "matched"
            record["matched_path"] = candidate_path
            record["conflict_reason"] = ""
            virtual_path = virtual_plan_path(record["id"])

            if virtual_path in pending_paths:
                pending_paths = [
                    candidate_path if path == virtual_path else path
                    for path in pending_paths
                ]
                planner_changed = True
            for day, paths in list(scheduled_paths.items()):
                if virtual_path in paths:
                    scheduled_paths[day] = [
                        candidate_path if path == virtual_path else path
                        for path in paths
                    ]
                    planner_changed = True

            matched.append(
                {
                    "id": record["id"],
                    "filename": record["filename"],
                    "matched_path": candidate_path,
                }
            )
        else:
            record["status"] = "pending"
            record["matched_path"] = ""
            record["conflict_reason"] = ""
            pending.append(
                {
                    "id": record["id"],
                    "filename": record["filename"],
                }
            )

        if (
            record["status"] != previous_status
            or record["matched_path"] != previous_path
            or record["conflict_reason"] != previous_reason
            or (
                candidate_path
                and not reason
                and duration_estimate_removed
            )
        ):
            records_changed = True

    if not records_changed and not planner_changed:
        return {
            "year": year_text,
            "markdown_path": str(markdown_path),
            "matched": matched,
            "conflicts": conflicts,
            "pending": pending,
            "detached": detached,
            "changed": False,
        }

    updated_markdown = markdown
    if planner_changed:
        planner_section = render_planner_section(
            year_text,
            pending_paths,
            scheduled_paths,
        )
        updated_markdown = merge_planner_section(
            updated_markdown,
            planner_section,
        )

    if records_changed:
        virtual_section = render_virtual_files_section(year_text, records)
        updated_markdown = merge_virtual_files_section(
            updated_markdown,
            virtual_section,
        )

    markdown_path.parent.mkdir(parents=True, exist_ok=True)
    temp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            newline="",
            prefix=f".{markdown_path.name}.",
            suffix=".tmp",
            dir=markdown_path.parent,
            delete=False,
        ) as stream:
            temp_path = Path(stream.name)
            stream.write(updated_markdown)
            stream.flush()
            os.fsync(stream.fileno())

        if markdown_path.exists():
            os.chmod(
                temp_path,
                stat.S_IMODE(markdown_path.stat().st_mode),
            )
        os.replace(temp_path, markdown_path)
        temp_path = None
    except OSError as error:
        raise OSError(
            f"No se pudo guardar la asociación de archivos ficticios en "
            f"{markdown_path}: {error}"
        ) from error
    finally:
        if temp_path is not None:
            try:
                temp_path.unlink(missing_ok=True)
            except OSError:
                pass

    return {
        "year": year_text,
        "markdown_path": str(markdown_path),
        "matched": matched,
        "conflicts": conflicts,
        "pending": pending,
        "detached": detached,
        "changed": True,
    }


def reconcile_virtual_file_records(
    year: int | str,
    inventory_files: list[dict[str, str]],
    master_path: str | Path | None = None,
    base_root: str | Path | None = None,
) -> dict[str, object]:
    """Serialize matching and reference migration with all The_Year writes."""
    with _YEAR_MARKDOWN_LOCK:
        return _reconcile_virtual_file_records_locked(
            year,
            inventory_files,
            master_path=master_path,
            base_root=base_root,
        )


def load_year_plan(
    year: int | str,
    master_path: str | Path | None = None,
    base_root: str | Path | None = None,
) -> YearPlan:
    """Load the annual plan from its wroad Markdown file."""
    year_text = _normalize_year(year)
    markdown_path = resolve_year_markdown_path(
        year_text,
        master_path=master_path,
        base_root=base_root,
    )

    if markdown_path.exists():
        try:
            with markdown_path.open("r", encoding="utf-8", newline="") as stream:
                markdown = stream.read()
        except OSError as error:
            raise OSError(
                f"No se pudo leer el plan anual: {markdown_path}"
            ) from error
    else:
        markdown = ""

    pending, scheduled = parse_planner_section(markdown, year_text)
    return {
        "year": year_text,
        "markdown_path": str(markdown_path),
        "pending_paths": pending,
        "scheduled_paths": scheduled,
    }


def _save_year_plan_locked(
    year: int | str,
    pending_paths: list[str],
    scheduled_paths: dict[str, list[str]],
    master_path: str | Path | None = None,
    base_root: str | Path | None = None,
) -> Path:
    """
    Save atomically while preserving all Markdown outside the planner section.
    """
    year_text = _normalize_year(year)
    markdown_path = resolve_year_markdown_path(
        year_text,
        master_path=master_path,
        base_root=base_root,
    )
    section = render_planner_section(
        year_text,
        pending_paths,
        scheduled_paths,
    )

    if markdown_path.exists():
        try:
            with markdown_path.open("r", encoding="utf-8", newline="") as stream:
                markdown = stream.read()
        except OSError as error:
            raise OSError(
                f"No se pudo leer el documento antes de guardarlo: {markdown_path}"
            ) from error
    else:
        markdown = f"# The Year {year_text}\n"

    updated_markdown = merge_planner_section(markdown, section)

    markdown_path.parent.mkdir(parents=True, exist_ok=True)
    temp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            newline="",
            prefix=f".{markdown_path.name}.",
            suffix=".tmp",
            dir=markdown_path.parent,
            delete=False,
        ) as stream:
            temp_path = Path(stream.name)
            stream.write(updated_markdown)
            stream.flush()
            os.fsync(stream.fileno())

        if markdown_path.exists():
            os.chmod(
                temp_path,
                stat.S_IMODE(markdown_path.stat().st_mode),
            )
        os.replace(temp_path, markdown_path)
        temp_path = None
    except OSError as error:
        raise OSError(
            f"No se pudo guardar el plan anual en {markdown_path}: {error}"
        ) from error
    finally:
        if temp_path is not None:
            try:
                temp_path.unlink(missing_ok=True)
            except OSError:
                pass

    return markdown_path


def save_year_plan(
    year: int | str,
    pending_paths: list[str],
    scheduled_paths: dict[str, list[str]],
    master_path: str | Path | None = None,
    base_root: str | Path | None = None,
) -> Path:
    """Serialize annual planner updates with virtual-file state persistence."""
    with _YEAR_MARKDOWN_LOCK:
        return _save_year_plan_locked(
            year,
            pending_paths,
            scheduled_paths,
            master_path=master_path,
            base_root=base_root,
        )

