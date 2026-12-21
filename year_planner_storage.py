from __future__ import annotations

import os
import re
import stat
import tempfile
from datetime import date
from pathlib import Path, PurePosixPath
from typing import TypedDict
from urllib.parse import quote, unquote

from year_planner_inventory import find_master_folder


START_MARKER = "<!-- FRAMEETUDE:YEAR-PLANNER:START -->"
END_MARKER = "<!-- FRAMEETUDE:YEAR-PLANNER:END -->"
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


def _find_managed_section(markdown: str) -> tuple[int, int] | None:
    starts = [
        match.start()
        for match in re.finditer(re.escape(START_MARKER), markdown)
    ]
    ends = [
        match.start()
        for match in re.finditer(re.escape(END_MARKER), markdown)
    ]

    if not starts and not ends:
        return None
    if len(starts) != 1 or len(ends) != 1 or ends[0] < starts[0]:
        raise ValueError(
            "La sección administrada del planeador está incompleta o duplicada. "
            "No se modificó el Markdown."
        )
    return starts[0], ends[0] + len(END_MARKER)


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
    bounds = _find_managed_section(markdown)
    if bounds is not None:
        start, end = bounds
        return markdown[:start] + section + markdown[end:]

    if not markdown:
        return section + "\n"

    newline = "\r\n" if "\r\n" in markdown else "\n"
    if markdown.endswith(newline * 2):
        separator = ""
    elif markdown.endswith(newline):
        separator = newline
    else:
        separator = newline * 2
    return markdown + separator + section.replace("\n", newline) + newline


def preserve_planner_section(
    generated_markdown: str,
    previous_markdown: str,
) -> str:
    """Carry the saved planner block into freshly generated inventory Markdown."""
    section = extract_planner_section(previous_markdown)
    if section is None:
        return generated_markdown
    newline = "\r\n" if "\r\n" in generated_markdown else "\n"
    section = section.replace("\r\n", "\n").replace("\n", newline)
    return merge_planner_section(generated_markdown, section)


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


def save_year_plan(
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

    newline = "\r\n" if "\r\n" in markdown else "\n"
    section = section.replace("\n", newline)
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
