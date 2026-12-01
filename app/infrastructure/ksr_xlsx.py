# app/infrastructure/ksr_xlsx.py
"""Читает выгрузку КСР с проверкой структуры и сохранением исходных строк."""

import re
from collections import Counter
from datetime import datetime, timedelta, timezone
from io import BytesIO
from pathlib import Path
from zipfile import BadZipFile

from openpyxl import load_workbook

from app.domain.catalog import CatalogError

HEADER = re.compile(r"(Книга|Часть|Раздел|Группа)\s+([\d.]+)\s*:\s*(.+)")
SHORT = r"[0-9]{2}(?:\.[0-9])?\.[0-9]{2}\.[0-9]{2}-[0-9]{3,4}"
RESOURCE = re.compile(
    rf"(?:(?P<prefix>[0-9]{{2}}\.[0-9]{{2}}\.[0-9]{{2}}\.[0-9]{{3}})\.)?(?P<short>{SHORT})(?(prefix)-[0-9]{{3}})"
)
KINDS = {"Книга": "book", "Часть": "part", "Раздел": "section", "Группа": "group"}
SHEETS = (("book", "part", "section", "group"), ("book", "section", "group"))


def read_ksr(data: bytes) -> tuple[list[dict], list[dict], dict, datetime]:
    """Возвращает структурные элементы, ресурсы, счётчики и время самой выгрузки."""
    try:
        book = load_workbook(BytesIO(data), read_only=True, data_only=True, keep_links=False)
    except (BadZipFile, KeyError, ValueError) as error:
        raise CatalogError("Некорректный формат книги КСР") from error
    structure, resources, counts, timestamps = [], [], {}, set()
    seen = set()
    try:
        if len(book.worksheets) != len(SHEETS):
            raise CatalogError("Выгрузка КСР должна содержать два листа")
        for sheet, levels in zip(book.worksheets, SHEETS, strict=True):
            lineage: list[dict] = []
            totals: Counter = Counter()
            for line, cells in enumerate(sheet.iter_rows(max_col=3, values_only=True), 1):
                code, name, unit = (str(v).strip() if v is not None else "" for v in cells)
                stamp = re.search(
                    r"(\d{2}\.\d{2}\.\d{4})\s+(\d{2}:\d{2})", " ".join((code, name, unit))
                )
                if stamp and not (code[:1].isdigit() and name):
                    timestamps.add(
                        datetime.strptime(" ".join(stamp.groups()), "%d.%m.%Y %H:%M").replace(
                            tzinfo=timezone(timedelta(hours=3))
                        )
                    )
                if match := HEADER.fullmatch(code):
                    label, code, name = match.groups()
                    kind = KINDS[label]
                    depth = levels.index(kind) if kind in levels else -1
                    if depth < 0 or len(lineage) < depth or code in seen:
                        raise CatalogError(f"КСР {sheet.title}, строка {line}: неверная иерархия")
                    lineage = lineage[:depth]
                    parent = lineage[-1]["code"] if lineage else None
                    if len(code.split(".")) != depth + 1 or (
                        parent and code.rpartition(".")[0] != parent
                    ):
                        raise CatalogError(
                            f"КСР {sheet.title}, строка {line}: неверный код родителя"
                        )
                    row = dict(
                        code=code,
                        parent_code=parent,
                        name=name,
                        kind=kind,
                        sheet=sheet.title,
                        row_number=line,
                        path=" → ".join([*(p["name"] for p in lineage), name]),
                    )
                    lineage.append(row)
                    structure.append(row)
                    seen.add(code)
                    totals[kind] += 1
                elif match := RESOURCE.fullmatch(code):
                    short = match["short"]
                    group = short.partition("-")[0]
                    if (
                        len(lineage) != len(levels)
                        or group != lineage[-1]["code"]
                        or not name
                        or code in seen
                    ):
                        raise CatalogError(
                            f"КСР {sheet.title}, строка {line}: неверный ресурс {code}"
                        )
                    resources.append(
                        dict(
                            code=code,
                            short_code=short,
                            group_code=group,
                            name=name,
                            unit=unit or None,
                            sheet=sheet.title,
                            row_number=line,
                        )
                    )
                    seen.add(code)
                    totals["full" if match["prefix"] else "short"] += 1
                elif code.startswith(tuple(KINDS)) or (code[:1].isdigit() and name and unit):
                    raise CatalogError(
                        f"КСР {sheet.title}, строка {line}: неизвестный формат {code}"
                    )
            if not totals["group"] or not totals["short"]:
                raise CatalogError(f"КСР {sheet.title}: отсутствуют группы или ресурсы")
            counts[sheet.title] = dict(totals)
    finally:
        book.close()
    if len(timestamps) != 1:
        raise CatalogError("Ожидалась одна дата формирования выгрузки КСР")
    short_codes = {row["code"] for row in resources if row["code"] == row["short_code"]}
    for row in resources:
        if row["short_code"] not in short_codes:
            raise CatalogError(f"У ресурса КСР {row['code']} отсутствует короткий код")
    return structure, resources, counts, timestamps.pop()


def read_snapshot(path: Path, max_bytes: int) -> bytes:
    """Ограничивает размер читаемого файла до открытия книги."""
    if path.stat().st_size > max_bytes:
        raise CatalogError("Превышен лимит размера выгрузки КСР")
    return path.read_bytes()
