# tests/test_santech_source.py
"""Проверяет адаптер Сантехкомплекта, сохранение версий и два экрана."""

import shutil
from argparse import Namespace
from datetime import date
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient
from openpyxl import Workbook, load_workbook
from playwright.sync_api import expect, sync_playwright

from app import catalog_cli
from app.application.source_import import noop
from app.application.source_ports import SourceAccessError, SourceDownload, SourceFormatError
from app.domain.catalog import CatalogError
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


def test_original_price_list_counts():
    """Сверяет полный оригинал при его наличии в локальном хранилище."""
    path = Path("data/sources/santech/catalog_20261126.xlsx")
    if not path.is_file():
        pytest.skip("Оригинальный прайс доступен только в локальном хранилище")
    result = SantechParser(Settings()).parse(path, noop)
    expected = {
        "product_rows": 75713,
        "unique_ens": 75496,
        "repeat_rows": 217,
        "directions": 22,
        "categories": 191,
        "subcategory_rows": 22185,
        "subcategory_paths": 16192,
        "brands": 440,
        "without_article": 24804,
        "without_jde": 11,
        "on_request": 29,
        "errors": 0,
    }
    assert result.price_date == date(2026, 11, 26)
    assert {name: result.statistics[name] for name in expected} == expected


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
    assert (
        SantechDownloader(http, len(source)).download(PUBLISH, target, lambda _: None).url == DIRECT
    )
    assert target.read_bytes() == source
    assert b"+" in paths[-1]
    with pytest.raises(SourceFormatError, match="лимит"):
        SantechDownloader(http, len(source) - 1).download(PUBLISH, target, lambda _: None)


def fake_download(service, monkeypatch, path):
    """Подключает локальный синтетический файл через обычный порт скачивания."""

    def download(_url, target, found, **_policy):
        """Воспроизводит события обнаружения и получения файла."""
        found(DIRECT)
        shutil.copyfile(path, target)
        return SourceDownload(DIRECT)

    monkeypatch.setattr(service.source_import.adapters["santech"], "download", download)


def process_next(service, report):
    """Обрабатывает сохранённое задание через общий claim и диспетчер worker."""
    job_id = report["job"]["id"]
    assert service.store.claim_job(job_id) == job_id
    service.process(job_id)
    return service.source_import.report(job_id)


def test_info_hyperlink_is_preserved_but_other_formulas_fail(tmp_path):
    """Принимает буквальную ссылку info и сохраняет строгое правило для других формул."""
    path = workbook(tmp_path / "info.xlsx")
    book = load_workbook(path)
    sheet = book.active
    sheet["H2"] = "info"
    value = '=HYPERLINK("https://publisher.example/items/12"; "Подробно")'
    sheet["H6"] = value
    sheet["H7"] = value
    sheet["H10"] = "=HYPERLINK(A1; A2)"
    book.save(path)
    parsed = SantechParser(Settings()).parse(path, noop)
    assert parsed.rows[0]["raw"]["info"] == value
    assert parsed.rows[0]["values"]["info_url"] == "https://publisher.example/items/12"
    assert parsed.statistics["errors"] == 1


@pytest.mark.parametrize("error_status", [403, 429])
def test_robots_exception_is_scoped_and_does_not_retry_http_errors(tmp_path, error_status):
    """Проверяет локальность исключения, запрет приватного перехода и отсутствие обхода HTTP."""
    requested = []
    outcome = "http"

    def respond(request):
        """Моделирует отказ, приватный переход и переход на чужой домен."""
        host = request.headers["host"]
        requested.append((host, request.url.path))
        if request.url.path == "/robots.txt":
            return httpx.Response(200, text="User-agent: *\nDisallow: /")
        if request.url.path == "/latest":
            return httpx.Response(200, content=price_page(), headers={"content-type": "text/html"})
        if outcome != "http":
            location = (
                "https://127.0.0.1/"
                if outcome == "private"
                else "https://other.example/files/new.xlsx"
            )
            return httpx.Response(302, headers={"location": location})
        return httpx.Response(error_status)

    reader = SupplierPages(
        Settings(), transport=httpx.MockTransport(respond), resolver=lambda _: "93.184.216.34"
    )
    reader.interval = 0
    adapter = SantechDownloader(reader, 10240)
    options = {"robots_exempt_hosts": frozenset({"publisher.example"})}
    path = tmp_path / "received.xlsx"
    with pytest.raises(SourceAccessError, match=f"HTTP {error_status}"):
        adapter.download(PUBLISH, path, lambda _: None, **options)
    assert len(requested) == 2
    outcome = "private"
    with pytest.raises(SourceAccessError, match="публичным"):
        adapter.download(PUBLISH, path, lambda _: None, **options)
    assert not any(host == "127.0.0.1" for host, _ in requested)
    outcome = "foreign"
    with pytest.raises(SourceAccessError, match="robots.txt"):
        adapter.download(PUBLISH, path, lambda _: None, **options)
    assert requested[-1] == ("other.example", "/robots.txt")
    assert reader.fetch(PUBLISH)["status"] == "blocked"


def test_conditional_download_uses_both_validators_and_rejects_unsolicited_304(tmp_path):
    """Применяет валидаторы только к прежнему адресу конкретного Excel."""
    calls = []

    def respond(request):
        """Возвращает 304 с проверяемыми условиями запроса."""
        if request.url.path == "/robots.txt":
            return httpx.Response(200, text="User-agent: *\nAllow: /")
        if request.url.path == "/latest":
            return httpx.Response(200, content=price_page(), headers={"content-type": "text/html"})
        calls.append(
            (request.headers.get("if-none-match"), request.headers.get("if-modified-since"))
        )
        return httpx.Response(304)

    reader = SupplierPages(
        Settings(), transport=httpx.MockTransport(respond), resolver=lambda _: "93.184.216.34"
    )
    reader.interval = 0
    adapter = SantechDownloader(reader, 10240)
    path = tmp_path / "received.xlsx"
    last = "Thu, 26 Nov 2026 10:00:00 GMT"
    result = adapter.download(
        PUBLISH, path, lambda _: None, previous=SourceDownload(DIRECT, '"v1"', last)
    )
    assert result.not_modified and path.stat().st_size == 0
    with pytest.raises(SourceAccessError, match="HTTP 304"):
        adapter.download(PUBLISH, path, lambda _: None)
    assert calls == [('"v1"', last), (None, None)]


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

    def fail_file(*_args):
        """Имитирует недоступность файлового хранилища после записи строк в транзакции."""
        raise OSError("Хранилище недоступно")

    workbook(local, price="420")
    with monkeypatch.context() as patch:
        patch.setattr(service, "keep_file", fail_file)
        failed = process_next(catalog, client.post(route).json())
        assert failed["run"]["counters"]["result"] == "storage_error"
    assert [version["id"] for version in service.versions(source_id)] == [snapshot]
    assert len(list((service.root / "santech").glob("*.xlsx"))) == 1

    save = service.repository.save
    queued = client.post(route).json()

    def cancel_during_transaction(*args):
        """Между записью строк и публикацией пользователь всё ещё может остановить задание."""
        version = save(*args)
        assert service.stop(queued["job"]["id"])["job"]["status"] == "cancel_requested"
        return version

    with monkeypatch.context() as patch:
        patch.setattr(service.repository, "save", cancel_during_transaction)
        assert process_next(catalog, queued)["job"]["status"] == "canceled"
    assert [version["id"] for version in service.versions(source_id)] == [snapshot]
    assert len(list((service.root / "santech").glob("*.xlsx"))) == 1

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
    source = service.list_sources()["sources"][0]
    assert source["last_successful_check"] is not None
    assert source["last_error"] == "Не удалось сохранить результат прайса"
    assert not client.get("/api/v1/import-jobs").json()
    with catalog.store.transaction() as unit:
        for table, rows in before.items():
            assert unit.all(table) == rows


@pytest.mark.integration
def test_manual_cli_upload_policy_conditionals_and_confirmation(catalog, tmp_path, monkeypatch):
    """Проверяет общий ручной вход, SHA, условную загрузку и явное подтверждение сокращения."""
    service = catalog.source_import
    service.root = tmp_path / "accepted"
    client = TestClient(create_app(catalog))
    source = service.list_sources()["sources"][0]
    source_id = source["id"]
    route = f"/api/v1/supplier-sources/{source_id}"
    assert source["respect_robots_txt"] is True
    config = {
        key: source[key]
        for key in ("name", "base_url", "publication_url", "kind", "adapter_key", "enabled")
    }
    update = client.put(route, json={**config, "respect_robots_txt": False})
    assert update.status_code == 200 and update.json()["respect_robots_txt"] is False

    path = workbook(tmp_path / "current.xlsx")
    monkeypatch.setattr(catalog_cli, "build_catalog", lambda _settings: catalog)
    options = dict(command="source-accept", source="santech", input=path)
    with pytest.raises(CatalogError, match="--apply"):
        catalog_cli.dispatch_catalog(Namespace(**options, apply=False), catalog.settings)
    assert service.versions(source_id) == []

    def unexpected(*_args, **_kwargs):
        """Запрещает сеть во время обработки локального файла."""
        pytest.fail("Ручной файл не должен скачиваться")

    adapter = service.adapters["santech"]
    monkeypatch.setattr(adapter, "download", unexpected)
    accepted = process_next(
        catalog, catalog_cli.dispatch_catalog(Namespace(**options, apply=True), catalog.settings)
    )
    assert accepted["run"]["counters"]["result"] == "accepted"
    previous = service.versions(source_id)[0]
    assert previous["acquisition"] == "manual" and previous["download_url"] is None
    identical = client.post(route + "/upload", files={"file": (path.name, path.read_bytes())})
    result = process_next(catalog, identical.json())
    assert result["run"]["counters"]["result"] == "unchanged"

    seen = []

    def network(_url, target, found, *, robots_exempt_hosts, previous):
        """Имитирует известный ETag и следующий условный ответ для принятого снимка."""
        assert robots_exempt_hosts == frozenset({"www.santech.ru"})
        found(DIRECT)
        seen.append(previous)
        if previous is not None:
            return SourceDownload(DIRECT, not_modified=True)
        shutil.copyfile(path, target)
        return SourceDownload(DIRECT, etag='"verified"')

    monkeypatch.setattr(adapter, "download", network)
    auto = process_next(catalog, client.post(route + "/jobs?mode=check").json())
    assert any(event["type"] == "source.robots_exception" for event in auto["events"])
    cached = process_next(catalog, client.post(route + "/jobs").json())
    assert cached["run"]["counters"]["http_not_modified"] is True
    assert seen == [None, SourceDownload(DIRECT, etag='"verified"')]
    assert service.versions(source_id)[0]["acquisition"] == "manual"

    reduced = workbook(tmp_path / "older.xlsx", date="25.11.2026")
    book = load_workbook(reduced)
    book.active.delete_rows(7, 4)
    book.save(reduced)
    upload = client.post(route + "/upload", files={"file": (reduced.name, reduced.read_bytes())})
    held = process_next(catalog, upload.json())
    assert held["job"]["status"] == "completed_with_issues"
    decision = held["run"]["counters"]
    assert decision["result"] == "confirmation_required"
    assert decision["completeness"]["missing_ens"] == 1
    assert service.versions(source_id)[0]["id"] == previous["id"]
    confirm = f"/api/v1/supplier-jobs/{held['job']['id']}/confirm"
    assert client.post(confirm, json={"sha256": "b" * 64}).status_code == 409
    approved = client.post(confirm, json={"sha256": decision["sha256"]})
    report = process_next(catalog, approved.json())
    assert report["run"]["counters"]["result"] == "accepted"
    assert [snapshot["price_date"] for snapshot in service.versions(source_id)] == [
        "2026-11-26",
        "2026-11-25",
    ]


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
        page.get_by_label("Учитывать ограничения robots.txt").uncheck()
        page.get_by_role("button", name="Сохранить").click()
        page.get_by_role("link", name="Перейти к обновлению").click()
        with page.expect_file_chooser() as chooser:
            page.get_by_role("button", name="Загрузить прайс вручную").click()
        chooser.value.set_files(str(tmp_path / "catalog.xlsx"))
        expect(page.locator("#source-progress-label")).to_have_text("В очереди")
        page.reload()
        expect(page.locator("#source-progress-label")).to_have_text("В очереди")
        job = catalog.store.claim_job()
        assert job
        catalog.process(job)
        expect(page.locator("#source-progress-label")).to_have_text("Прайс разобран")
        page.get_by_text("Технические подробности", exact=True).click()
        assert "Уникальных ЕНС" in page.locator("#source-stats").inner_text()
        assert "Ручная загрузка" in page.locator("#source-result-meta").inner_text()
        assert "Прайс разобран" in page.locator("#source-result-meta").inner_text()
        assert "Операция поставщика завершена" in page.locator("#source-events").inner_text()
        report = page.get_by_role("link", name="Отчёт JSON")
        expect(report).to_have_attribute("href", "/api/v1/supplier-jobs/" + job)
        output = Path(".tmp/browser")
        output.mkdir(parents=True, exist_ok=True)
        page.screenshot(path=output / "stage051-update.png", full_page=True)
        page.get_by_role("link", name="Доверенные сайты").click()
        expect(page.locator("#source-list")).to_contain_text("Прайс стенда")
        expect(page.locator("#source-fields")).to_contain_text("Индивидуальное исключение")
        page.screenshot(path=output / "stage051-trusted.png", full_page=True)
        assert not errors
        browser.close()
