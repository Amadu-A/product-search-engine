# app/infrastructure/sources/santech/parser.py
"""Последовательный разбор XLSX Сантехкомплекта с сохранением исходных размещений."""

from collections.abc import Callable
from pathlib import Path
from zipfile import BadZipFile, ZipFile

from lxml import etree
from openpyxl import load_workbook
from openpyxl.utils.exceptions import InvalidFileException

from app.application.source_ports import SourceFormatError, SourcePriceList
from app.domain.catalog import fingerprint, json_value, normalize_text
from app.infrastructure.sources.santech.rules import (
    GROUP,
    HEADERS,
    PRICES,
    REQUIRED,
    SERVICE,
    dates,
    identifier,
    info_link,
    key,
    prices,
)

VERSION = "santech-xlsx-v2"
HEADER_SCAN_ROWS = 128
EXPLICIT_FIELDS = (
    "mpn",
    "sku",
    "manufacturer",
    "series",
    "model",
    "mark",
    "technical_characteristics",
)


class SantechParser:
    """Использует содержимое книги и позицию строки, не выполняя формул."""

    def __init__(self, settings):
        """Использует действующие пределы файлов, листов, строк и ячеек."""
        self.settings = settings

    def validate_zip(self, path: Path) -> None:
        """Проверяет формат XLSX, размер распаковки и CRC перед чтением XML."""
        size = path.stat().st_size
        if not 0 < size <= self.settings.upload_max_bytes:
            raise SourceFormatError("Недопустимый размер XLSX")
        with ZipFile(path) as archive:
            entries = archive.infolist()
            expanded = sum(entry.file_size for entry in entries)
            files = {entry.filename for entry in entries}
            if (
                len(entries) != len(files)
                or not {"[Content_Types].xml", "xl/workbook.xml"} <= files
                or any(
                    entry.flag_bits & 1 or entry.filename.lower().endswith("vbaproject.bin")
                    for entry in entries
                )
                or expanded > self.settings.upload_zip_max_bytes
                or expanded > size * self.settings.upload_zip_max_ratio
            ):
                raise SourceFormatError("ZIP не соответствует ограничениям XLSX")
            if archive.testzip() is not None:
                raise SourceFormatError("Повреждённый ZIP-контейнер XLSX")

    def header(self, book) -> tuple:
        """Ищет один пригодный лист и читает дату из его шапки."""
        if len(book.worksheets) > self.settings.upload_max_sheets:
            raise SourceFormatError("Превышен лимит листов")
        candidates = []
        for sheet in book.worksheets:
            found_dates = set()
            for row_number, cells in enumerate(
                sheet.iter_rows(
                    max_row=min(HEADER_SCAN_ROWS, sheet.max_row or HEADER_SCAN_ROWS),
                    max_col=min(sheet.max_column or 256, 256),
                    values_only=True,
                ),
                1,
            ):
                columns = {}
                duplicate = set()
                for index, value in enumerate(cells):
                    if value is None:
                        continue
                    if field := HEADERS.get(key(value)):
                        if field in columns:
                            duplicate.add(field)
                        columns[field] = index
                if REQUIRED <= columns.keys() and columns.keys() & set(PRICES):
                    if duplicate:
                        raise SourceFormatError(
                            "Неоднозначные столбцы: " + ", ".join(sorted(duplicate))
                        )
                    candidates.append((sheet, row_number, columns, found_dates))
                    break
                for value in cells:
                    if value is not None:
                        found_dates.update(dates(value))
        if len(candidates) != 1:
            raise SourceFormatError("Ожидается один лист с заголовками ЕНС, наименования и цены")
        sheet, row_number, columns, found_dates = candidates[0]
        if len(found_dates) != 1:
            raise SourceFormatError("Дата прайса в шапке отсутствует или неоднозначна")
        return sheet, row_number, columns, found_dates.pop()

    def parse(self, path: Path, checkpoint: Callable[[], None]) -> SourcePriceList:
        """Читает пригодные строки и диагностику, закрывая книгу при остановке."""
        try:
            self.validate_zip(path)
            book = load_workbook(path, read_only=True, data_only=False, keep_links=False)
            try:
                sheet, header, columns, price_date = self.header(book)
                return self.read_rows(sheet, header, columns, price_date, checkpoint)
            finally:
                book.close()
        except SourceFormatError:
            raise
        except (
            BadZipFile,
            InvalidFileException,
            etree.LxmlError,
            KeyError,
            OSError,
            ValueError,
        ) as error:
            raise SourceFormatError("Не удалось прочитать целостный Excel-прайс") from error

    def read_rows(self, sheet, header, columns, price_date, checkpoint) -> SourcePriceList:
        """Хранит текущий путь групп и обрабатывает каждую строку один раз."""
        rows, groups, issues = [], [], []
        primary, direction, category, subgroup, pending = {}, None, None, None, None
        errors = repeats = 0
        width = max(columns.values()) + 1
        if sheet.max_column and sheet.max_column > 512:
            raise SourceFormatError("Превышен лимит ширины листа")
        width = max(width, sheet.max_column or width)
        for number, cells in enumerate(
            sheet.iter_rows(min_row=header + 1, max_col=width), header + 1
        ):
            if number % 512 == 0:
                checkpoint()
            if (
                number > self.settings.upload_max_rows + HEADER_SCAN_ROWS
                or number * width > self.settings.upload_max_cells
            ):
                raise SourceFormatError("Превышен лимит строк или ячеек Excel")
            present = [cell for cell in cells if cell.value is not None and str(cell.value).strip()]
            if not present:
                continue
            heading = str(present[0].value).strip()
            group = GROUP.fullmatch(heading) if len(present) == 1 else None
            if group:
                name = group[2].strip()
                if group[1].casefold() == "направление":
                    direction, category = name, None
                    level = "direction"
                else:
                    category = name
                    level = "category"
                subgroup = pending = None
                groups.append(
                    {"kind": level, "path": [p for p in (direction, category) if p], "row": number}
                )
                continue
            ens_cell, name_cell = cells[columns["ens_number"]], cells[columns["name"]]
            if (
                HEADERS.get(key(ens_cell.value)) == "ens_number"
                and HEADERS.get(key(name_cell.value)) == "name"
            ):
                continue
            fields = {field: cells[index] for field, index in columns.items()}
            ens = identifier(ens_cell)
            hints = [
                fields[field].value
                for field in ("jde_number", "article", *PRICES)
                if field in fields
            ]
            has_product = len(present) > 1 and (
                ens or (name_cell.value and any(v is not None for v in hints))
            )
            if not has_product:
                if len(present) == 1 and category and not SERVICE.search(heading):
                    pending = (number, heading)
                else:
                    pending = None
                continue
            if pending:
                group_row, subgroup = pending
                groups.append(
                    {
                        "kind": "subcategory",
                        "path": [p for p in (direction, category, subgroup) if p],
                        "row": group_row,
                    }
                )
                pending = None
            path = [part for part in (direction, category, subgroup) if part]
            row = self.product(fields, number, sheet.title, price_date, path)
            values = row["values"]
            invalid = (
                not ens
                or not values["name"]
                or any(
                    cell.data_type in {"f", "e"} and not (field == "info" and values["info_url"])
                    for field, cell in fields.items()
                )
                or "invalid" in values["price_flags"].values()
            )
            signature = fingerprint({k: v for k, v in values.items() if k != "category_path"})
            previous = primary.get(ens)
            conflict = previous is not None and previous[0] != signature
            if invalid or conflict:
                errors += 1
                if len(issues) < 100:
                    issues.append(
                        {
                            "row": number,
                            "ens": ens,
                            "previous_row": previous[1] if previous else None,
                            "reason": "Противоречащий ЕНС"
                            if conflict
                            else "Некорректная товарная строка",
                        }
                    )
            if previous is not None:
                repeats += 1
            elif ens:
                primary[ens] = (signature, number)
            row["primary"] = previous is None
            rows.append(row)
        if not rows:
            raise SourceFormatError("В прайсе нет товарных строк")
        counts = {
            "sheet": sheet.title,
            "header_row": header,
            "product_rows": len(rows),
            "unique_ens": len(primary),
            "repeat_rows": repeats,
            "errors": errors,
            "directions": len({tuple(g["path"]) for g in groups if g["kind"] == "direction"}),
            "categories": len({tuple(g["path"]) for g in groups if g["kind"] == "category"}),
            "subcategory_rows": sum(g["kind"] == "subcategory" for g in groups),
            "subcategory_paths": len(
                {tuple(g["path"]) for g in groups if g["kind"] == "subcategory"}
            ),
            "brands": len({r["values"]["brand"] for r in rows if r["values"]["brand"]}),
            "without_article": sum(not r["values"]["article"] for r in rows),
            "without_jde": sum(not r["values"]["jde_number"] for r in rows),
            "on_request": sum("on_request" in r["values"]["price_flags"].values() for r in rows),
            "priced_rows": sum("numeric" in r["values"]["price_flags"].values() for r in rows),
        }
        version = VERSION + "-identifiers" if columns.keys() & set(EXPLICIT_FIELDS) else VERSION
        return SourcePriceList(price_date, rows, groups, counts, issues, version)

    def product(self, cells, row, sheet, price_date, path) -> dict:
        """Сохраняет значения ячеек и нормализует только общеупотребительные поля."""
        raw = {key: json_value(cell.value) for key, cell in cells.items()}
        values = {key: normalize_text(raw.get(key)) for key in ("name", "unit", "brand", "info")}
        values["info_url"] = info_link(raw.get("info"))
        for field in ("ens_number", "jde_number", "article"):
            values[field] = identifier(cells[field]) if field in cells else None
        for field in EXPLICIT_FIELDS:
            if field in cells:
                values[field] = identifier(cells[field])
        flags = {}
        for field in PRICES:
            values[field], flags[field] = prices(raw.get(field))
        values.update(
            currency="RUB", price_date=price_date.isoformat(), category_path=path, price_flags=flags
        )
        return {"sheet": sheet, "row": row, "raw": raw, "values": values}
