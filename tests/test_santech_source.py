# tests/test_santech_source.py
"""Проверяет адаптер Сантехкомплекта, сохранение версий и два экрана."""

import shutil
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient
from openpyxl import Workbook
from playwright.sync_api import expect, sync_playwright

from app.application.source_import import noop
from app.application.source_ports import SourceAccessError, SourceFormatError
from app.infrastructure.sources.santech.downloader import SantechDownloader, price_link
from app.infrastructure.sources.santech.parser import SantechParser
from app.infrastructure.supplier_pages import SupplierPages
from app.presentation.api import create_app
from app.settings import Settings
from tests.test_catalog_browser import browser_workspace as browser_workspace
from tests.test_catalog_pipeline import catalog as catalog

PUBLISH = "https://publisher.example/latest"
DIRECT = "https://publisher.example/files/Тест+выгрузка.xlsx"
COLUMNS = [
    "Номер ЕНС",
    "Номер JDE",
    "Артикул",
    "Наименование",
    "Бренд",
    "Цена с НДС",
    "Цена без НДС",
]


def workbook(
    path, *, date="26.11.2026", reverse=False, optional=True, conflict=False, price="459,90"
):
    """Создаёт собственный версионный пример с перемещаемыми заголовками и повтором."""
    book = Workbook()
    sheet = book.active
    sheet.title = "Каталог"
    pattern = COLUMNS if optional else [COLUMNS[i] for i in (0, 3, 5)]
    order = [COLUMNS.index(label) for label in pattern]
    if reverse:
        order.reverse()
    sheet.append([f"Прайс от {date}"])
    if reverse:
        sheet.append(["Действующие условия для партнёров"])
        sheet.append([" "])
    fields = [COLUMNS[i] for i in order]
    if reverse:
        fields[order.index(0)] = "  ENS\u00a0number "
        fields[order.index(3)] = "Наименование\n товара"
    sheet.append(fields)
    sheet.append(["Товарное направление - Инженерные изделия"])
    sheet.append(["Товарная категория - Измерение"])
    sheet.append(["Датчики давления"])
    one = [12, "043-9201", "0010A", "Датчик", "Стандарт", price, "377,00"]
    repeat = [*one]
    if conflict:
        repeat[3] = "Другое изделие"
    for values in (one, repeat):
        sheet.append([values[i] for i in order])
        sheet.cell(sheet.max_row, order.index(0) + 1).number_format = "0000-00000"
    sheet.append(["Условия продажи"])
    sheet.append(["Товарная категория - Прочие"])
    two = ["0000-00013", None, None, "Клапан", "Стандарт", "По запросу", None]
    sheet.append([two[i] for i in order])
    book.save(path)
    return path


@pytest.mark.parametrize("reverse,optional", [(False, True), (True, True), (True, False)])
def test_catalog_parser_layout(tmp_path, reverse, optional):
    """Сравнивает поля после перестановки колонок, переноса шапки и смены заголовков."""
    path = workbook(tmp_path / "test.xlsx", reverse=reverse, optional=optional)
    parsed = SantechParser(Settings()).parse(path, noop)
    first, duplicate, last = parsed.rows
    assert parsed.statistics["header_row"] == (4 if reverse else 2)
    assert parsed.statistics["unique_ens"] == 2 and parsed.statistics["repeat_rows"] == 1
    assert parsed.statistics["errors"] == 0 and not duplicate["primary"]
    assert first["values"]["ens_number"] == "0000-00012"
    assert first["values"]["jde_number"] == ("043-9201" if optional else None)
    assert first["values"]["article"] == ("0010A" if optional else None)
    assert first["raw"]["price_with_vat"] == "459,90"
    assert first["values"]["price_with_vat"] == "459.90"
    assert first["values"]["price_without_vat"] == ("377.00" if optional else None)
    assert first["values"]["category_path"] == [
        "Инженерные изделия",
        "Измерение",
        "Датчики давления",
    ]
    assert last["values"]["category_path"] == ["Инженерные изделия", "Прочие"]
    assert last["values"]["price_with_vat"] is None
    assert last["values"]["price_flags"]["price_with_vat"] == "on_request"


def test_rejects_conflicts_and_missing_or_corrupt_workbook(tmp_path):
    """Обнаруживает конфликт ЕНС, битый ZIP и неполную структуру."""
    parser = SantechParser(Settings())
    path = workbook(tmp_path / "conflict.xlsx", conflict=True)
    result = parser.parse(path, noop)
    assert result.statistics["errors"] == 1
    assert result.issues[0]["reason"] == "Противоречащий ЕНС"
    broken = tmp_path / "broken.xlsx"
    broken.write_bytes(path.read_bytes()[:-10])
    with pytest.raises(SourceFormatError, match="целостный"):
        parser.parse(broken, noop)
    book = Workbook()
    book.active.append(["Наименование", "Цена с НДС"])
    path = tmp_path / "missing.xlsx"
    book.save(path)
    with pytest.raises(SourceFormatError, match="заголовками"):
        parser.parse(path, noop)


def price_page() -> bytes:
    """Публикует относительную ссылку с новым годом и значимым плюсом."""
    return (
        '<meta charset="utf-8"><a href="/files/Тест+выгрузка.xlsx">'
        " Прайс-лист Сантехкомплект 2031 </a>"
    ).encode()


def test_price_link_and_robots_rule_stops_download(tmp_path):
    """Обнаруживает смену URL, сохраняет плюс и не запрашивает запрещённый файл."""
    assert price_link(price_page(), PUBLISH) == DIRECT
    with pytest.raises(SourceFormatError, match="разные"):
        price_link(price_page() + price_page().replace(b".xlsx", b"2.xlsx"), PUBLISH)
    requests = []

    def respond(request):
        """Имитирует запрет раздела файлов с сохранением доступной страницы публикации."""
        requests.append(request.url.path)
        if request.url.path == "/robots.txt":
            return httpx.Response(200, text="User-agent: *\nDisallow: /files/")
        return httpx.Response(200, content=price_page(), headers={"content-type": "text/html"})

    http = SupplierPages(
        Settings(), transport=httpx.MockTransport(respond), resolver=lambda _: "93.184.216.34"
    )
    http.interval = 0
    links = []
    with pytest.raises(SourceAccessError, match="robots.txt"):
        SantechDownloader(http, 100000).download(PUBLISH, tmp_path / "result.xlsx", links.append)
    assert links == [DIRECT] and requests == ["/robots.txt", "/latest", "/robots.txt"]


def test_streams_xlsx_with_size_limit_and_preserves_plus(tmp_path):
    """Скачивает байты через общий клиент с ограничением размера и точным путём."""
    source = workbook(tmp_path / "test.xlsx").read_bytes()
    paths = []

    def respond(request):
        """Отдаёт страницу публикации и полный XLSX из изолированной фикстуры."""
        paths.append(request.url.raw_path)
        if request.url.path == "/robots.txt":
            return httpx.Response(200, text="User-agent: *\nAllow: /")
        if request.url.path == "/latest":
            return httpx.Response(200, content=price_page(), headers={"content-type": "text/html"})
        assert "+" in request.url.path
        return httpx.Response(
            200, content=source, headers={"content-type": "application/octet-stream"}
        )

    http = SupplierPages(
        Settings(), transport=httpx.MockTransport(respond), resolver=lambda _: "93.184.216.34"
    )
    http.interval = 0
    target = tmp_path / "received.xlsx"
    assert SantechDownloader(http, len(source)).download(PUBLISH, target, lambda _: None) == DIRECT
    assert target.read_bytes() == source
    assert b"+" in paths[-1]
    with pytest.raises(SourceFormatError, match="лимит"):
        SantechDownloader(http, len(source) - 1).download(PUBLISH, target, lambda _: None)


def fake_download(service, monkeypatch, path):
    """Подключает локальный синтетический файл через обычный порт скачивания."""

    def download(_url, target, found):
        """Воспроизводит события обнаружения и получения файла."""
        found(DIRECT)
        shutil.copyfile(path, target)
        return DIRECT

    monkeypatch.setattr(service.source_import.adapters["santech"], "download", download)


def process_next(service, report):
    """Обрабатывает сохранённое задание через общий claim и диспетчер worker."""
    job_id = report["job"]["id"]
    assert service.store.claim_job(job_id) == job_id
    service.process(job_id)
    return service.source_import.report(job_id)


@pytest.mark.integration
def test_source_versions_repeat_conflict_rotation_and_no_catalog_writes(
    catalog, tmp_path, monkeypatch
):
    """Проверяет приём, идемпотентность, rollback, ротацию и нулевые вызовы моделей."""
    service = catalog.source_import
    service.root = tmp_path / "saved"
    source = service.list_sources()["sources"][0]
    assert source["source_key"] == "santech"
    source_id = source["id"]
    client = TestClient(create_app(catalog))
    route = f"/api/v1/supplier-sources/{source_id}/jobs"

    def forbidden(*args):
        """Работа поставщика не обращается к моделям."""
        pytest.fail("На этапе получения прайса inference не разрешён")

    monkeypatch.setattr(catalog.inference, "answer", forbidden)
    monkeypatch.setattr(catalog.inference, "embed", forbidden)
    with catalog.store.transaction() as unit:
        before = {
            table: unit.all(table)
            for table in ("products", "categories", "offers", "price_observations")
        }
    local = workbook(tmp_path / "catalog.xlsx")
    fake_download(catalog, monkeypatch, local)
    checked = process_next(catalog, client.post(route + "?mode=check").json())
    assert checked["run"]["counters"]["result"] == "checked"
    assert service.versions(source_id) == []
    queued = client.post(route).json()
    assert client.post(route).status_code == 409
    stopped = client.post(f"/api/v1/supplier-jobs/{queued['job']['id']}/cancel").json()
    assert stopped["job"]["status"] == "canceled" and catalog.store.claim_job() is None
    queued = client.post(route).json()
    accepted = process_next(catalog, queued)
    assert accepted["run"]["counters"]["result"] == "accepted"
    snapshot = accepted["run"]["counters"]["snapshot_id"]
    first = service.snapshot(snapshot, 0, 100)["items"]
    assert len(first) == 3 and first[1]["is_primary"] is False
    assert first[0]["attributes"]["fields"]["article"] == "0010A"
    assert len(service.snapshot(snapshot, 0, 100, jde="043-9201")["items"]) == 2
    result = process_next(catalog, client.post(route).json())
    assert result["run"]["counters"]["result"] == "unchanged"
    assert service.versions(source_id)[0]["id"] == snapshot

    workbook(local, conflict=True)
    failed = process_next(catalog, client.post(route).json())
    assert failed["job"]["status"] == "failed"
    assert failed["run"]["counters"]["result"] == "format_error"
    assert service.versions(source_id)[0]["id"] == snapshot

    for price in ("440", "430"):
        workbook(local, price=price)
        result = process_next(catalog, client.post(route).json())
        assert result["run"]["counters"]["result"] == "accepted"
    versions = service.versions(source_id)
    assert len(versions) == 3
    assert len(set(v["file_name"] for v in versions[:2])) == 2
    assert versions[-1]["file_name"] is None
    assert len(list((service.root / "santech").glob("*.xlsx"))) == 2
    assert service.snapshot(snapshot, 0, 100)["items"] == first
    assert not client.get("/api/v1/import-jobs").json()
    with catalog.store.transaction() as unit:
        for table, rows in before.items():
            assert unit.all(table) == rows


@pytest.mark.integration
@pytest.mark.e2e
def test_source_management_and_update_over_browser(browser_workspace, tmp_path, monkeypatch):
    """Добавляет и правит источник, видит проверку, запускает и восстанавливает обновление."""
    catalog, address = browser_workspace
    catalog.source_import.root = tmp_path / "saved"
    fake_download(catalog, monkeypatch, workbook(tmp_path / "catalog.xlsx"))
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(args=["--no-sandbox"])
        page = browser.new_page(viewport={"width": 1200, "height": 900})
        errors = []
        page.on("pageerror", lambda error: errors.append(str(error)))
        page.goto(address + "/trusted-sites")
        page.get_by_role("button", name="Добавить источник").click()
        dialog = page.get_by_role("dialog", name="Добавить источник")
        dialog.get_by_label("Название").fill("Прайс стенда")
        dialog.get_by_label("Адрес сайта").fill("https://publisher.example/")
        dialog.get_by_label("Страница публикации прайса").fill(PUBLISH)
        dialog.get_by_role("button", name="Проверить подключение").click()
        expect(dialog.get_by_role("status")).to_contain_text("Excel проверен")
        dialog.get_by_role("button", name="Сохранить").click()
        expect(page.locator("#source-title")).to_contain_text("Прайс стенда")
        page.get_by_role("button", name="Редактировать").click()
        page.get_by_label("Источник активен").uncheck()
        page.get_by_role("button", name="Сохранить").click()
        expect(page.locator("#source-list")).to_contain_text("Отключён")
        page.get_by_role("button", name="Редактировать").click()
        page.get_by_label("Источник активен").check()
        page.get_by_role("button", name="Сохранить").click()
        page.get_by_role("link", name="Перейти к обновлению").click()
        page.get_by_role("button", name="Скачать и разобрать").click()
        expect(page.locator("#source-progress-label")).to_have_text("В очереди")
        page.reload()
        expect(page.locator("#source-progress-label")).to_have_text("В очереди")
        job = catalog.store.claim_job()
        assert job
        catalog.process(job)
        expect(page.locator("#source-progress-label")).to_have_text("Прайс разобран")
        expect(page.locator("#source-stats")).to_contain_text("Уникальных ЕНС")
        report = page.get_by_role("link", name="Отчёт JSON")
        expect(report).to_have_attribute("href", "/api/v1/supplier-jobs/" + job)
        output = Path(".tmp/browser")
        output.mkdir(parents=True, exist_ok=True)
        page.screenshot(path=output / "stage051-update.png", full_page=True)
        page.get_by_role("link", name="Доверенные сайты").click()
        expect(page.locator("#source-list")).to_contain_text("Прайс стенда")
        page.screenshot(path=output / "stage051-trusted.png", full_page=True)
        assert not errors
        browser.close()
