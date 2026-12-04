# app/infrastructure/sources/santech/rules.py
"""Правила заголовков, цен, идентификаторов и разметки прайса Сантехкомплекта."""

import re
from datetime import date, datetime
from decimal import Decimal, InvalidOperation

from app.application.supplier_enrichment import supplier_url

HEADER_ALIASES = {
    "ens_number": ("Номер ЕНС", "ЕНС", "ENS", "ENS number", "Код ЕНС"),
    "jde_number": ("Номер JDE", "JDE", "Код JDE"),
    "article": ("Артикул", "Article", "Articul"),
    "mpn": ("Артикул производителя", "Manufacturer part number", "MPN"),
    "sku": ("SKU", "Код продавца"),
    "name": ("Название", "Наименование", "Наименование товара"),
    "unit": ("Ед. изм.", "Единица измерения", "Ед. измерения", "Ед.изм."),
    "brand": ("Бренд", "Brand", "Торговая марка"),
    "manufacturer": ("Производитель", "Изготовитель"),
    "model": ("Модель",),
    "series": ("Серия",),
    "mark": ("Марка",),
    "technical_characteristics": ("Технические характеристики", "Характеристики"),
    "info": ("info", "Информация", "Описание"),
    "price_without_vat": ("Цена без НДС, руб.", "Цена без НДС", "Цена без НДС руб."),
    "price_with_vat": ("Цена с НДС, руб.", "Цена с НДС", "Цена с НДС руб."),
}
PRICES = ("price_without_vat", "price_with_vat")
REQUIRED = {"ens_number", "name"}
LINK_TEXT = "прайс лист сантехкомплект"
GROUP = re.compile(r"^товарн(?:ое|ая)\s+(направление|категория)\s*[:–—-]\s*(\S.*)", re.I)
SERVICE = re.compile(
    r"^(?:итого|всего|примечани|услови|внимани|прайс|скидк|гаранти|оплат|доставк|"
    r"телефон|цены|цена|информаци|наличи|актуальн|контакт|www\.|https?://|©)",
    re.I,
)
DATE = re.compile(r"(?<!\d)(\d{2}[./-]\d{2}[./-]\d{4}|\d{4}-\d{2}-\d{2})(?!\d)")
ON_REQUEST = {"по запросу", "цена по запросу", "уточняйте"}
HYPERLINK = re.compile(r'^=HYPERLINK\(\s*"((?:[^"]|"")*)"\s*[,;]\s*"(?:[^"]|"")*"\s*\)$', re.I)


def info_link(value) -> str | None:
    """Читает только буквальный адрес HYPERLINK, без выполнения формул и перехода."""
    match = HYPERLINK.fullmatch(value) if isinstance(value, str) else None
    return supplier_url(match[1].replace('""', '"')) if match else None


def key(value) -> str:
    """Нормализует переносы, дефисы и пунктуацию заголовков."""
    return " ".join(re.findall(r"[a-zа-яё0-9]+", str(value).casefold()))


HEADERS = {key(label): field for field, labels in HEADER_ALIASES.items() for label in labels}


def identifier(cell) -> str | None:
    """Сохраняет знаки текста и ведущие нули явно заданной числовой маски Excel."""
    value = cell.value
    if value is None or value == "":
        return None
    if isinstance(value, (int, float)) and not isinstance(value, bool) and int(value) == value:
        digits = str(int(value))
        mask = getattr(cell, "number_format", "") or ""
        if value >= 0 and re.fullmatch(r"0+(?:-0+)*", mask):
            padded = iter(digits.zfill(mask.count("0")))
            if len(digits) <= mask.count("0"):
                return "".join(next(padded) if part == "0" else part for part in mask)
        return digits
    return str(value).strip() or None


def prices(value) -> tuple[str | None, str]:
    """Читает десятичную цену или явно обозначенное отсутствие цены."""
    if value is None or not str(value).strip():
        return None, "missing"
    if key(value) in ON_REQUEST:
        return None, "on_request"
    raw = re.sub(r"\s|₽|руб\.?", "", str(value).casefold()).replace(",", ".")
    try:
        number = Decimal(raw)
        if number.is_finite() and 0 <= number < Decimal("1000000000000"):
            return format(number, "f"), "numeric"
    except InvalidOperation:
        pass
    return None, "invalid"


def dates(value) -> set[date]:
    """Читает дату из текста или даты Excel в шапке, не из имени файла."""
    if isinstance(value, datetime):
        return {value.date()}
    if isinstance(value, date):
        return {value}
    found = set()
    for match in DATE.findall(str(value)):
        try:
            if len(match.split("-")[0]) == 4 and "-" in match:
                found.add(date.fromisoformat(match))
            else:
                found.add(datetime.strptime(re.sub(r"[/-]", ".", match), "%d.%m.%Y").date())
        except ValueError:
            continue
    return found
