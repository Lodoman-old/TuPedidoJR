"""Importacion masiva de menu desde archivos Excel o CSV.

El flujo esta pensado para que un negocio descargue su catalogo, lo edite en
Excel y lo vuelva a subir para actualizar precios, categorias, descripciones y
disponibilidad de todos sus productos de una sola vez.

Siempre se puede ejecutar primero en modo vista previa para revisar que
cambiara antes de aplicar nada.
"""

from __future__ import annotations

import asyncio
import csv
import io
import json
import re
import unicodedata
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from uuid import UUID
from openpyxl import load_workbook
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.menu_category import MenuCategory
from app.models.menu_item import MenuItem
from app.models.setting import Setting

MAX_FILE_BYTES = 5 * 1024 * 1024
MAX_ROWS = 5000
PREVIEW_LIMIT = 500
INSPECT_ROWS = 12
INSPECT_SCAN_ROWS = 30
INSPECT_MAX_COLUMNS = 60
INSPECT_MAX_SHEETS = 10

SUPPORTED_EXTENSIONS = (".xlsx", ".xlsm", ".xls", ".csv", ".txt")

FIELD_LABELS = {
    "name": "producto",
    "price": "precio",
    "category": "categoria",
    "description": "descripcion",
    "available": "disponibilidad",
}

# Encabezados aceptados (se normalizan sin acentos, en minusculas y sin signos).
HEADER_ALIASES: dict[str, set[str]] = {
    "name": {
        "nombre", "nombre del producto", "nombre producto", "producto",
        "platillo", "articulo", "servicio", "item", "name",
    },
    "price": {
        "precio", "precio venta", "precio de venta", "precio publico",
        "precio unitario", "precio mxn", "price", "costo de venta",
    },
    "category": {
        "categoria", "seccion", "grupo", "category", "departamento",
    },
    "description": {
        "descripcion", "detalle", "detalles", "notas", "description",
    },
    "available": {
        "disponible", "disponibilidad", "activo", "estado", "existencia",
        "availability", "available",
    },
}

TRUE_VALUES = {
    "si", "sí", "s", "true", "1", "x", "activo", "activa", "disponible",
    "yes", "y", "ok",
}
FALSE_VALUES = {
    "no", "n", "false", "0", "inactivo", "inactiva", "agotado", "agotada",
    "no disponible", "sin existencia", "off",
}


class MenuImportError(ValueError):
    """Error de archivo o formato que se muestra al usuario."""


@dataclass
class ParsedRow:
    row_number: int
    name: str = ""
    price: Decimal | None = None
    category: str = ""
    description: str = ""
    available: bool | None = None
    error: str | None = None


@dataclass
class ParsedFile:
    file_name: str
    rows: list[ParsedRow]
    has_category: bool
    has_description: bool
    has_available: bool
    total_rows: int


@dataclass
class PlanRow:
    row: ParsedRow
    action: str
    item: MenuItem | None = None
    category_id: UUID | None = None
    new_category_name: str | None = None
    changes: dict = field(default_factory=dict)
    message: str | None = None


def _normalize(value: object) -> str:
    text = "" if value is None else str(value)
    text = unicodedata.normalize("NFKD", text)
    text = "".join(ch for ch in text if not unicodedata.combining(ch))
    text = text.casefold()
    text = re.sub(r"[^a-z0-9]+", " ", text)
    return re.sub(r"\s+", " ", text).strip()


def _cell_text(value: object) -> str:
    if value is None:
        return ""
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return re.sub(r"\s+", " ", str(value)).strip()


def _parse_price(value: object) -> Decimal:
    if value is None or (isinstance(value, str) and not value.strip()):
        raise ValueError("Falta el precio")
    if isinstance(value, bool):
        raise ValueError("Precio invalido")

    if isinstance(value, (int, float, Decimal)):
        amount = Decimal(str(value))
    else:
        text = str(value).strip()
        text = text.replace("$", "").replace("MXN", "").replace("mxn", "")
        text = text.replace(" ", "")
        if "," in text and "." in text:
            text = text.replace(",", "")
        elif "," in text:
            if re.search(r",\d{1,2}$", text):
                text = text.replace(",", ".")
            else:
                text = text.replace(",", "")
        try:
            amount = Decimal(text)
        except InvalidOperation as exc:
            raise ValueError("Precio invalido") from exc

    if not amount.is_finite():
        raise ValueError("Precio invalido")
    amount = amount.quantize(Decimal("0.01"))
    if amount < 0:
        raise ValueError("El precio no puede ser negativo")
    if amount > Decimal("9999999.99"):
        raise ValueError("El precio es demasiado alto")
    return amount


def _parse_available(value: object) -> bool | None:
    if value is None:
        return None
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return bool(value)
    text = _normalize(value)
    if not text:
        return None
    if text in TRUE_VALUES:
        return True
    if text in FALSE_VALUES:
        return False
    raise ValueError("Valor de disponibilidad no reconocido")


def _validate_file(file_name: str, data: bytes) -> str:
    name = (file_name or "").strip()
    lower = name.casefold()

    if not data:
        raise MenuImportError("El archivo esta vacio.")
    if len(data) > MAX_FILE_BYTES:
        raise MenuImportError("El archivo supera el limite de 5 MB.")
    if not lower.endswith(SUPPORTED_EXTENSIONS):
        raise MenuImportError("Sube un archivo .xlsx, .xls, .xlsm o .csv.")
    return lower


def _load_xls(data: bytes):
    try:
        import xlrd
    except ImportError as exc:
        raise MenuImportError(
            "El servidor no tiene instalado el soporte para archivos .xls."
        ) from exc
    try:
        return xlrd.open_workbook(file_contents=data)
    except Exception as exc:
        raise MenuImportError(
            "No se pudo leer el archivo .xls. Verifica que no este danado."
        ) from exc


def _read_xls(data: bytes, sheet_name: str | None = None) -> list[list[object]]:
    workbook = _load_xls(data)
    try:
        if sheet_name:
            names = workbook.sheet_names()
            if sheet_name not in names:
                raise MenuImportError(f"No existe la hoja '{sheet_name}' en el archivo.")
            sheet = workbook.sheet_by_name(sheet_name)
        else:
            sheet = workbook.sheet_by_index(0)

        rows: list[list[object]] = []
        for row_index in range(min(sheet.nrows, MAX_ROWS + 30)):
            rows.append([
                sheet.cell_value(row_index, column)
                for column in range(sheet.ncols)
            ])
        return rows
    finally:
        workbook.release_resources()


def _load_xlsx(data: bytes):
    try:
        return load_workbook(io.BytesIO(data), read_only=True, data_only=True)
    except Exception as exc:  # openpyxl lanza varias excepciones distintas
        raise MenuImportError(
            "No se pudo leer el archivo de Excel. Verifica que sea un .xlsx valido."
        ) from exc


def _read_xlsx(data: bytes, sheet_name: str | None = None) -> list[list[object]]:
    workbook = _load_xlsx(data)
    try:
        if sheet_name:
            if sheet_name not in workbook.sheetnames:
                raise MenuImportError(f"No existe la hoja '{sheet_name}' en el archivo.")
            sheet = workbook[sheet_name]
        else:
            sheet = workbook.active
        rows: list[list[object]] = []
        for row in sheet.iter_rows(values_only=True):
            rows.append(list(row))
            if len(rows) > MAX_ROWS + 30:
                break
        return rows
    finally:
        workbook.close()


def _read_csv(data: bytes) -> list[list[object]]:
    text = None
    for encoding in ("utf-8-sig", "cp1252", "latin-1"):
        try:
            text = data.decode(encoding)
            break
        except UnicodeDecodeError:
            continue
    if text is None:
        raise MenuImportError("No se pudo leer el archivo CSV. Guardalo en UTF-8.")

    sample = text[:4096]
    try:
        dialect = csv.Sniffer().sniff(sample, delimiters=",;\t|")
    except csv.Error:
        dialect = csv.excel

    return [list(row) for row in csv.reader(io.StringIO(text), dialect)]


def _map_headers(row: list[object]) -> dict[str, int]:
    mapping: dict[str, int] = {}
    for index, cell in enumerate(row):
        header = _normalize(cell)
        if not header:
            continue
        for field, aliases in HEADER_ALIASES.items():
            if header in aliases and field not in mapping:
                mapping[field] = index
                break
    return mapping


def _detect_header(rows: list[list[object]]) -> tuple[int, dict[str, int]]:
    for index, row in enumerate(rows[:20]):
        mapping = _map_headers(row)
        if "name" in mapping and "price" in mapping:
            return index, mapping
    raise MenuImportError(
        "No encontre las columnas 'nombre' y 'precio'. "
        "Descarga la plantilla o asigna las columnas manualmente."
    )


def _looks_like_data_row(row: list[object]) -> bool:
    """Heuristica para detectar la primera fila con datos y precios."""
    has_price = False
    has_text = False
    for cell in row:
        text = _cell_text(cell)
        if not text:
            continue
        try:
            _parse_price(cell)
            has_price = True
        except ValueError:
            has_text = True
    return has_price and has_text


def _sheet_info(
    name: str,
    rows: list[list[object]],
    *,
    total_rows: int | None = None,
) -> dict:
    scan = rows[:INSPECT_SCAN_ROWS]
    max_columns = 0
    for row in scan:
        last = 0
        for index, value in enumerate(row):
            if _cell_text(value):
                last = index + 1
        max_columns = max(max_columns, last)
    max_columns = min(max(max_columns, 1), INSPECT_MAX_COLUMNS)

    header_index = None
    columns: dict[str, int] = {}
    for index, row in enumerate(scan[:20]):
        mapped = _map_headers(row)
        if "name" in mapped and "price" in mapped:
            header_index = index
            columns = {
                field: position
                for field, position in mapped.items()
                if field in FIELD_LABELS
            }
            break

    if header_index is not None:
        suggested = {
            "header_row": header_index + 1,
            "data_start_row": header_index + 2,
            "columns": columns,
        }
    else:
        # Aunque los encabezados no se llamen como los nuestros, intentamos
        # detectar donde empiezan los datos para no obligar al usuario a
        # ajustar la fila inicial a mano.
        suggested = {"header_row": None, "data_start_row": 1, "columns": {}}
        for index, row in enumerate(scan[:20]):
            if _looks_like_data_row(row):
                suggested = {
                    "header_row": index if index > 0 else None,
                    "data_start_row": index + 1,
                    "columns": {},
                }
                break

    sample = []
    for row in rows[:INSPECT_ROWS]:
        sample.append([
            _cell_text(row[index]) if index < len(row) else ""
            for index in range(max_columns)
        ])

    return {
        "name": name,
        "total_rows": total_rows if total_rows is not None else len(rows),
        "total_columns": max_columns,
        "rows": sample,
        "suggested": suggested,
    }


def inspect_import_file(file_name: str, data: bytes) -> dict:
    """Devuelve hojas, primeras filas y un mapeo sugerido para el asistente."""
    lower = _validate_file(file_name, data)

    if lower.endswith((".xlsx", ".xlsm")):
        workbook = _load_xlsx(data)
        try:
            worksheet_names = [sheet.title for sheet in workbook.worksheets]
            names = worksheet_names[:INSPECT_MAX_SHEETS]
            sheets = []
            for sheet_name in names:
                sheet = workbook[sheet_name]
                rows = [
                    list(row)
                    for row in sheet.iter_rows(
                        min_row=1,
                        max_row=INSPECT_SCAN_ROWS,
                        max_col=INSPECT_MAX_COLUMNS,
                        values_only=True,
                    )
                ]
                sheets.append(_sheet_info(
                    sheet_name,
                    rows,
                    total_rows=sheet.max_row or len(rows),
                ))
            truncated = len(worksheet_names) > INSPECT_MAX_SHEETS
        finally:
            workbook.close()
    elif lower.endswith(".xls"):
        workbook = _load_xls(data)
        try:
            worksheet_names = workbook.sheet_names()
            names = worksheet_names[:INSPECT_MAX_SHEETS]
            sheets = []
            for sheet_name in names:
                sheet = workbook.sheet_by_name(sheet_name)
                rows = [
                    [
                        sheet.cell_value(row_index, column)
                        for column in range(min(sheet.ncols, INSPECT_MAX_COLUMNS))
                    ]
                    for row_index in range(min(sheet.nrows, INSPECT_SCAN_ROWS))
                ]
                sheets.append(_sheet_info(
                    sheet_name,
                    rows,
                    total_rows=sheet.nrows,
                ))
            truncated = len(worksheet_names) > INSPECT_MAX_SHEETS
        finally:
            workbook.release_resources()
    else:
        rows = _read_csv(data)
        sheets = [_sheet_info("CSV", rows)]
        truncated = False

    if not sheets:
        raise MenuImportError("El archivo no tiene hojas con datos.")

    return {
        "file_name": (file_name or "").strip(),
        "sheets": sheets,
        "sheets_truncated": truncated,
    }


def normalize_import_mapping(raw: dict) -> dict:
    """Valida y limpia el mapeo de columnas que envia el asistente."""
    if not isinstance(raw, dict):
        raise MenuImportError("La configuracion de columnas no es valida.")

    columns_raw = raw.get("columns") or {}
    if not isinstance(columns_raw, dict):
        raise MenuImportError("La configuracion de columnas no es valida.")

    columns: dict[str, int] = {}
    for field in FIELD_LABELS:
        value = columns_raw.get(field)
        if value is None or value == "":
            continue
        try:
            index = int(value)
        except (TypeError, ValueError) as exc:
            raise MenuImportError(
                f"La columna seleccionada para {FIELD_LABELS[field]} no es valida."
            ) from exc
        if index < 0:
            raise MenuImportError(
                f"La columna seleccionada para {FIELD_LABELS[field]} no es valida."
            )
        columns[field] = index

    if "name" not in columns or "price" not in columns:
        raise MenuImportError("Selecciona las columnas de producto y precio.")

    header_row = None
    raw_header = raw.get("header_row")
    if raw_header not in (None, ""):
        try:
            header_row = int(raw_header)
        except (TypeError, ValueError) as exc:
            raise MenuImportError("La fila de encabezados no es valida.") from exc
        if header_row < 1:
            header_row = None

    raw_start = raw.get("data_start_row")
    if raw_start in (None, ""):
        data_start_row = (header_row or 0) + 1
    else:
        try:
            data_start_row = int(raw_start)
        except (TypeError, ValueError) as exc:
            raise MenuImportError("La fila donde empiezan los datos no es valida.") from exc

    if data_start_row < 1:
        raise MenuImportError("La fila donde empiezan los datos no es valida.")
    if header_row and data_start_row <= header_row:
        raise MenuImportError(
            "La fila donde empiezan los datos debe ser mayor que la fila de encabezados."
        )

    sheet = raw.get("sheet")
    if sheet in (None, ""):
        sheet = None
    elif not isinstance(sheet, str):
        raise MenuImportError("La hoja seleccionada no es valida.")

    return {
        "sheet": sheet,
        "header_row": header_row,
        "data_start_row": data_start_row,
        "columns": columns,
    }


def parse_import_file(
    file_name: str,
    data: bytes,
    mapping: dict | None = None,
) -> ParsedFile:
    """Lee el archivo y valida cada fila sin tocar la base de datos."""
    lower = _validate_file(file_name, data)
    normalized = normalize_import_mapping(mapping) if mapping else None
    name = (file_name or "").strip()

    if lower.endswith((".xlsx", ".xlsm")):
        rows = _read_xlsx(data, normalized["sheet"] if normalized else None)
    elif lower.endswith(".xls"):
        rows = _read_xls(data, normalized["sheet"] if normalized else None)
    else:
        rows = _read_csv(data)
    if not rows:
        raise MenuImportError("El archivo no tiene datos.")

    if normalized:
        columns = normalized["columns"]
        max_columns = max((len(row) for row in rows), default=0)
        for field, index in columns.items():
            if index >= max_columns:
                raise MenuImportError(
                    f"La columna seleccionada para {FIELD_LABELS[field]} "
                    "no existe en el archivo."
                )
        data_start_index = normalized["data_start_row"] - 1
        if data_start_index >= len(rows):
            raise MenuImportError(
                "No hay filas de datos despues de la fila que indicaste."
            )
        data_rows = rows[data_start_index:]
        first_row_number = normalized["data_start_row"]
    else:
        header_index, columns = _detect_header(rows)
        data_start_index = header_index + 1
        data_rows = rows[data_start_index:]
        first_row_number = data_start_index + 1

    has_category = "category" in columns
    has_description = "description" in columns
    has_available = "available" in columns

    parsed: list[ParsedRow] = []
    for offset, raw in enumerate(data_rows, start=first_row_number):
        if len(parsed) >= MAX_ROWS:
            raise MenuImportError(
                f"El archivo tiene mas de {MAX_ROWS} filas. "
                "Dividelo en varios archivos mas pequenos."
            )
        if not any(_cell_text(cell) for cell in raw):
            continue

        def cell(field_name: str) -> object:
            index = columns.get(field_name)
            if index is None or index >= len(raw):
                return None
            return raw[index]

        row = ParsedRow(row_number=offset)
        errors: list[str] = []

        try:
            row.name = _cell_text(cell("name"))[:300]
        except Exception:
            row.name = ""
        if not row.name:
            errors.append("Falta el nombre del producto")
        elif len(row.name) > 150:
            errors.append("El nombre supera los 150 caracteres")

        try:
            row.price = _parse_price(cell("price"))
        except ValueError as exc:
            errors.append(str(exc))

        if has_category:
            row.category = _cell_text(cell("category"))[:300]
            if len(row.category) > 100:
                errors.append("La categoria supera los 100 caracteres")

        if has_description:
            row.description = _cell_text(cell("description"))

        if has_available:
            try:
                row.available = _parse_available(cell("available"))
            except ValueError as exc:
                errors.append(str(exc))

        if errors:
            row.error = "; ".join(errors)
        parsed.append(row)

    if not parsed:
        raise MenuImportError("No encontre filas con productos en el archivo.")

    repeated: dict[str, list[ParsedRow]] = {}
    for row in parsed:
        if row.name:
            repeated.setdefault(_normalize(row.name), []).append(row)
    for rows_with_name in repeated.values():
        if len(rows_with_name) > 1:
            numbers = ", ".join(str(row.row_number) for row in rows_with_name)
            message = f"El nombre se repite en el archivo (filas {numbers})"
            for row in rows_with_name:
                row.error = f"{row.error}; {message}" if row.error else message

    return ParsedFile(
        file_name=name,
        rows=parsed,
        has_category=has_category,
        has_description=has_description,
        has_available=has_available,
        total_rows=len(parsed),
    )


def _build_catalog(
    items: list[MenuItem], categories: list[MenuCategory]
) -> tuple[dict[str, list[MenuItem]], dict[str, MenuCategory]]:
    items_by_name: dict[str, list[MenuItem]] = {}
    for item in items:
        items_by_name.setdefault(_normalize(item.name), []).append(item)
    categories_by_name = {
        _normalize(category.name): category for category in categories
    }
    return items_by_name, categories_by_name


def _analyze(
    parsed: ParsedFile,
    items: list[MenuItem],
    categories: list[MenuCategory],
    *,
    create_missing: bool,
    create_categories: bool,
    update_existing: bool,
    skip_zero_price: bool,
) -> tuple[list[PlanRow], dict[str, str]]:
    items_by_name, categories_by_name = _build_catalog(items, categories)
    pending_categories: dict[str, str] = {}
    plan: list[PlanRow] = []

    for row in parsed.rows:
        if row.error:
            plan.append(PlanRow(row=row, action="error", message=row.error))
            continue

        key = _normalize(row.name)
        matches = items_by_name.get(key, [])

        category_id: UUID | None = None
        new_category_name: str | None = None
        warning: str | None = None
        missing_category = False
        if row.category:
            category = categories_by_name.get(_normalize(row.category))
            if category:
                category_id = category.id
            elif create_categories:
                new_category_name = row.category
                pending_categories.setdefault(_normalize(row.category), row.category)
            else:
                missing_category = True

        if len(matches) > 1:
            plan.append(PlanRow(
                row=row,
                action="error",
                message=(
                    f"Hay {len(matches)} productos con este nombre en tu menu. "
                    "Renombra el producto para poder actualizarlo."
                ),
            ))
            continue

        if skip_zero_price and row.price is not None and row.price == 0:
            item = matches[0] if len(matches) == 1 else None
            plan.append(PlanRow(
                row=row,
                action="skipped",
                item=item,
                message=(
                    "Precio en 0: se mantiene el precio actual"
                    if item is not None
                    else "Precio en 0: no se crea el producto"
                ),
            ))
            continue

        if len(matches) == 1:
            item = matches[0]
            if not row.category or missing_category:
                category_id = item.category_id
            if missing_category:
                warning = (
                    f"La categoria '{row.category}' no existe; "
                    "se mantiene la categoria actual"
                )
            changes: dict[str, tuple[object, object]] = {}

            if item.price != row.price:
                changes["price"] = (item.price, row.price)
            if parsed.has_description and row.description and item.description != row.description:
                changes["description"] = (item.description, row.description)
            if parsed.has_available and row.available is not None and item.is_available != row.available:
                changes["available"] = (item.is_available, row.available)
            if row.category and not missing_category and category_id != item.category_id:
                changes["category"] = (item.category_id, row.category)

            if not update_existing:
                plan.append(PlanRow(
                    row=row,
                    action="skipped",
                    item=item,
                    message="La actualizacion de productos existentes esta desactivada",
                ))
            elif changes:
                plan.append(PlanRow(
                    row=row,
                    action="update",
                    item=item,
                    category_id=category_id,
                    new_category_name=new_category_name,
                    changes=changes,
                    message=warning,
                ))
            else:
                plan.append(PlanRow(
                    row=row,
                    action="unchanged",
                    item=item,
                    category_id=category_id,
                    new_category_name=new_category_name,
                    message=warning,
                ))
            continue

        # Producto nuevo.
        if missing_category:
            warning = (
                f"La categoria '{row.category}' no existe; "
                "el producto se creara sin categoria"
            )
        if not create_missing:
            plan.append(PlanRow(
                row=row,
                action="skipped",
                message="La creacion de productos nuevos esta desactivada",
            ))
            continue

        plan.append(PlanRow(
            row=row,
            action="create",
            category_id=category_id,
            new_category_name=new_category_name,
            message=warning,
        ))

    return plan, pending_categories


def _detail(plan_row: PlanRow) -> dict:
    item = plan_row.item
    detail = {
        "row": plan_row.row.row_number,
        "action": plan_row.action,
        "name": plan_row.row.name,
        "price": float(plan_row.row.price) if plan_row.row.price is not None else None,
        "old_price": (
            float(item.price)
            if item is not None and item.price is not None
            else None
        ),
        "category": plan_row.row.category or None,
        "changed_fields": sorted(plan_row.changes.keys()),
        "message": plan_row.message,
    }
    return detail


def _summary(plan: list[PlanRow]) -> dict[str, int]:
    counts = {
        "create": 0,
        "update": 0,
        "unchanged": 0,
        "skipped": 0,
        "error": 0,
    }
    for entry in plan:
        counts[entry.action] = counts.get(entry.action, 0) + 1
    return counts


def _result(
    parsed: ParsedFile,
    plan: list[PlanRow],
    pending_categories: dict[str, str],
    *,
    applied: bool,
) -> dict:
    details = [_detail(entry) for entry in plan[:PREVIEW_LIMIT]]
    return {
        "file_name": parsed.file_name,
        "applied": applied,
        "total_rows": parsed.total_rows,
        "summary": _summary(plan),
        "categories_to_create": list(pending_categories.values()),
        "details": details,
        "details_truncated": len(plan) > PREVIEW_LIMIT,
        "processed": len(plan),
    }


async def _load_catalog(
    db: AsyncSession, restaurant_id: str
) -> tuple[list[MenuItem], list[MenuCategory]]:
    items = (
        await db.execute(
            select(MenuItem).where(MenuItem.restaurant_id == restaurant_id)
        )
    ).scalars().all()
    categories = (
        await db.execute(
            select(MenuCategory).where(MenuCategory.restaurant_id == restaurant_id)
        )
    ).scalars().all()
    return list(items), list(categories)


def _mapping_key(restaurant_id: str) -> str:
    return f"MENU_IMPORT_MAP_{restaurant_id}"


async def load_import_mapping(
    db: AsyncSession, restaurant_id: str
) -> dict | None:
    """Recupera el ultimo mapeo de columnas guardado por el negocio."""
    row = await db.scalar(
        select(Setting).where(Setting.key == _mapping_key(restaurant_id))
    )
    if not row or not row.value:
        return None
    try:
        raw = json.loads(row.value)
        return normalize_import_mapping(raw)
    except (TypeError, ValueError, MenuImportError):
        return None


async def save_import_mapping(
    db: AsyncSession, restaurant_id: str, mapping: dict
) -> dict:
    """Guarda el mapeo para que la siguiente subida lo use automaticamente."""
    normalized = normalize_import_mapping(mapping)
    key = _mapping_key(restaurant_id)
    row = await db.scalar(select(Setting).where(Setting.key == key))
    value = json.dumps(normalized, ensure_ascii=False)
    if row:
        row.value = value
    else:
        db.add(Setting(
            key=key,
            value=value,
            description="Mapa de columnas para importar el menu",
        ))
    await db.commit()
    return normalized


async def preview_import(
    db: AsyncSession,
    restaurant_id: str,
    file_name: str,
    data: bytes,
    *,
    create_missing: bool = True,
    create_categories: bool = True,
    update_existing: bool = True,
    skip_zero_price: bool = True,
    mapping: dict | None = None,
) -> dict:
    """Valida el archivo y regresa que se crearia, actualizaria o fallaria."""
    parsed = await asyncio.to_thread(parse_import_file, file_name, data, mapping)
    items, categories = await _load_catalog(db, restaurant_id)
    plan, pending_categories = _analyze(
        parsed,
        items,
        categories,
        create_missing=create_missing,
        create_categories=create_categories,
        update_existing=update_existing,
        skip_zero_price=skip_zero_price,
    )
    return _result(parsed, plan, pending_categories, applied=False)


async def apply_import(
    db: AsyncSession,
    restaurant_id: str,
    file_name: str,
    data: bytes,
    *,
    create_missing: bool = True,
    create_categories: bool = True,
    update_existing: bool = True,
    skip_zero_price: bool = True,
    mapping: dict | None = None,
) -> dict:
    """Aplica los cambios validos del archivo en una sola transaccion."""
    parsed = await asyncio.to_thread(parse_import_file, file_name, data, mapping)
    items, categories = await _load_catalog(db, restaurant_id)
    plan, pending_categories = _analyze(
        parsed,
        items,
        categories,
        create_missing=create_missing,
        create_categories=create_categories,
        update_existing=update_existing,
        skip_zero_price=skip_zero_price,
    )

    categories_by_name = {
        _normalize(category.name): category for category in categories
    }
    next_sort = max((category.sort_order or 0 for category in categories), default=0) + 1
    changes_made = False

    async def get_or_create_category(display_name: str | None) -> UUID | None:
        nonlocal next_sort, changes_made
        if not display_name:
            return None
        key = _normalize(display_name)
        existing = categories_by_name.get(key)
        if existing is not None:
            if existing.id is None:
                await db.flush()
            return existing.id
        category = MenuCategory(
            restaurant_id=restaurant_id,
            name=display_name.strip()[:100],
            sort_order=next_sort,
        )
        next_sort += 1
        db.add(category)
        await db.flush()
        categories_by_name[key] = category
        changes_made = True
        return category.id

    for entry in plan:
        row = entry.row
        if entry.action == "update" and entry.item is not None:
            item = entry.item
            if "price" in entry.changes:
                item.price = row.price
            if "description" in entry.changes:
                item.description = row.description
            if "available" in entry.changes:
                item.is_available = bool(row.available)
            if row.category:
                if entry.new_category_name:
                    item.category_id = await get_or_create_category(
                        entry.new_category_name
                    )
                else:
                    item.category_id = entry.category_id
            changes_made = True
        elif entry.action == "create" and row.price is not None:
            item = MenuItem(
                restaurant_id=restaurant_id,
                name=row.name,
                description=row.description or None,
                price=row.price,
                is_available=True if row.available is None else row.available,
                category_id=None,
            )
            if entry.new_category_name:
                item.category_id = await get_or_create_category(
                    entry.new_category_name
                )
            else:
                item.category_id = entry.category_id
            db.add(item)
            changes_made = True

    if changes_made:
        await db.commit()

    return _result(parsed, plan, pending_categories, applied=True)
