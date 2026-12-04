<!-- README.md -->
# Product Search Engine

Главная страница `/` — каталог товаров с деревом категорий, поиском, фильтром
производителя, страницами результатов и карточкой с историей цен.
[Возможности каталога и API](docs/catalog.md).
[Сопоставление изделий, предложения продавцов и объединение дублей](docs/product-matching.md).
[Справочник КСР, автоматическое расширение дерева и повторная обработка](docs/ksr.md).
[Технический аудит и очистка индекса категорий](docs/reports/catalog-risk-audit.md).

Импорт каталогов товаров в PostgreSQL с нормализацией, распознаванием через shared
VLM, поиском категорий в проектном Qdrant и ручной проверкой внутри `/admin/import`.
Ссылки `/admin/import?job=<UUID>` и `/admin/review?job=<UUID>` открывают сохранённое задание,
старый адрес сразу переходит к ручной проверке. Swagger доступен по `/docs`.
Цены из файлов сохраняются как **исторические непроверенные наблюдения**.
Повторное распределение может прочитать публичные HTTPS-карточки поставщиков
для уточнения назначения изделия.

Для структурированных прайсов «Обновить всё» получает, проверяет и публикует
снимок. Группы сопоставляются с деревом без VLM, недостающие категории создаются
из исходного пути, карточки переиспользуются по артикулу. Предложения и цены
относятся к конкретным поставщикам и снимкам. «Опубликовать каталог» повторно
применяет последний принятый снимок из PostgreSQL. [Операции с прайсами](docs/stage-05-1-santech.md).

Категории в рабочей БД сохраняются с прежними UUID. Старый файл из 2775 узлов
`data/initial/input.json` для этапа 02 **не загружать**: текущий источник истины — SQL.
Предоставленный `data/fixtures/categories_fixture.dump` используется только тестами.

Структура: `app/domain/` — DTO и независимые правила; `app/application/` — общие
операции CLI/HTTP; `app/infrastructure/` — PostgreSQL, форматы, shared/Rabbit/Qdrant;
`app/presentation/` — FastAPI, шаблон и отдельные CSS/JS; `app/workers/` — обработка
заданий; `migrations/` — Alembic; `tests/` — регрессии и Playwright;
`docs/contracts/`, `docs/prompts/`, `docs/embedding/` — проверяемые контракты.
Логи, кэши и скриншоты находятся в `.tmp/`. Принятые Excel-прайсы хранятся
в локальном `data/sources/`, исключённом из Git.

В `.env` нужны `POSTGRES_PASSWORD` и для серверного live-режима
`RABBITMQ_PASSWORD` отдельного пользователя проекта. Не копировать туда весь baseline
и не перетирать существующий файл. Все поддерживаемые настройки описаны в
`.env.example`; Pydantic читает `.env.example` → `.env` → окружение процесса.
Compose использует те же defaults/overrides. Проверять интерполяцию через
`docker compose --env-file .env.example --env-file .env config --quiet`.
По решению владельца от 24.11.2026 авторизация UI/API сейчас отключена;
audit actor `operator_unverified` не выдаётся за проверенную личность.

На Ubuntu, после заполнения секретов (Docker Compose ≥2.24, Git, Python 3):

```bash
cd ~/projects/product-search-engine
bash scripts/up.sh
```

Утверждённый рабочий адрес aistation — [http://192.168.55.3:8092/](http://192.168.55.3:8092/).
Bind IP и порт заданы в `.env.example`. `up.sh` читает этот файл и выводит
фактический адрес. Локальный режим `--mock` использует loopback и свободный порт.
Запуск сохраняет volumes, пароли и категории, делает backup перед миграциями 0003 и 0004,
проверяет project RabbitMQ user/vhost, миграции, индекс и HTTP readiness.
Shared сервисы не перезапускаются; PostgreSQL и Qdrant не публикуются наружу.
Каталоги автоматически не загружаются.

Боковое меню объединяет каталог `/`, импорт `/admin/import`, управление товарами
`/admin/products`, категории `/admin/categories` и историю заданий `/admin/history`.
В «Доверенных сайтах» `/trusted-sites` можно настроить и проверить поставщика,
задать расписание и увидеть последний принятый и последний опубликованный прайс.
В «Обновлении» `/update` можно принять Excel, сопоставить группы, опубликовать
снимок или выполнить полный цикл. Существенное сокращение выгрузки требует
подтверждения. Для Сантехкомплекта предусмотрено расписание на четверг в 05:00 UTC
(07:00 зимой и 08:00 летом по Риге). Оно действует после первой публикации
при включении в карточке источника.
[Сантехкомплект, формат прайса и диагностика](docs/stage-05-1-santech.md).
«Загрузка Excel» `/excel` предназначена для будущего заполнения спецификаций.
Нагрузочный прогон на 25 000 синтетических строк запускается командой
`bash scripts/test.sh --catalog-load`.

На Windows для локального MOCK (Docker Desktop и Git Bash, секрет PostgreSQL
в собственном `.env`; отдельные VLM/embedding/RabbitMQ не нужны):

```powershell
$env:MSYS_NO_PATHCONV = '1'
& 'C:\Program Files\Git\bin\bash.exe' scripts/up.sh --mock
```

Открыть опубликованный loopback-порт из вывода. На Ubuntu тот же изолированный
режим запускается `bash scripts/up.sh --mock`. В UI виден явный баннер MOCK.
Обычный серверный режим использует `shared-vlm`, `shared-embedding` в `ai-shared`
и отдельные `product_search_engine_app` / `product-search-engine` в shared RabbitMQ.
Отсутствующие project user/vhost создаются только вместе, существующие credentials
не меняются. При конфликте ownership запуск останавливается с диагностикой.

Поддерживаются четыре входных формата. Обязательное поле — `name`.
Дополнительные: `source_key`, `brand`, `manufacturer`, `mpn`, `unit`, `quantity`,
`price`, `currency`, `price_date`, `seller`, `seller_inn`, `product_url`, `category_path`.
Поля идентификации `model`, `mark`, `series`, `seller_sku` и
`technical_characteristics` можно передать отдельными строками.
`price`/`quantity` — десятичные строки; отсутствующие валюту/единицу не угадываем.
Seller не становится Brand/Manufacturer. Исходные байты и raw сохраняются отдельно.

JSON `catalog_items_v1`:

```json
{"schema_version":1,"source":"supplier_example","items":[{"source_key":"row-1","name":"Кабель тестовый","unit":"м","quantity":"2","price":"12.50","currency":"RUB","price_date":"2024-11-18","category_path":["Электрика","Кабели"]}]}
```

Также принимается **исходный AITIM** без преобразования:

```json
{"source":"archive_example","total_unique_records":1,"records":[{"name":"Кабель тестовый","unit":null,"price":"12.50","date":"30.11.2024","organization":"Пример продавца","inn":null,"url":null,"matched_queries":["кабель"]}]}
```

Обычный массив JSON с произвольными ключами требует подтверждённого mapping.
XML `catalog_items_v1` (DTD/XXE/XInclude запрещены):

```xml
<catalog schema_version="1" source="supplier_example"><item><name>Кабель тестовый</name><unit>м</unit><price>12.50</price><currency>RUB</currency><category_path><part>Электрика</part><part>Кабели</part></category_path></item></catalog>
```

CSV — UTF-8/BOM; CP1251 выбирается явно. Разделители `;`, `,`, tab и quoting:

```csv
source_key;name;unit;quantity;price;currency;price_date;category_path
row-1;Кабель тестовый;м;2;12.50;RUB;2024-11-18;Электрика > Кабели
```

XLSX — выбранные листы, строка заголовков по умолчанию №1, те же колонки, что CSV.
Дата — ISO-строка или Excel date; `category_path` разделён ` > `. Формулы не
исполняются; отсутствие cached value отмечается. XLS/XLSM/SVC не поддерживаются.
Для CSV/XLSX/обычного JSON источник можно задать в UI; default — имя файла.
Готовые синтетические шаблоны всех четырёх форматов скачиваются в UI.
[Полная спецификация форматов](docs/import-formats.md).

Проверки Windows (uv и Python 3.12; полная интеграция требует Docker Desktop):

```powershell
./ops/check-quality.ps1
./ops/check-quality.ps1 -Integration
```

Ubuntu:

```bash
bash scripts/test.sh        # настоящие временные PostgreSQL/Qdrant, MOCK inference
bash scripts/test.sh --live # на aistation: реальные shared-модели, тестовые БД/индекс
```

Если стандартный пул Docker исчерпан, скрипт проверит запасную подсеть
`172.16.237.0/28` по сетям Docker и маршрутам Linux и попробует запустить тесты в ней.
Свою свободную подсеть можно указать через `PRODUCT_SEARCH_TEST_SUBNET`.

Для полного AITIM E2E должны присутствовать локальные
`examples/aitim_200_raw.json` и `data/fixtures/categories_fixture.dump`.
`examples/` остаётся в `.gitignore`, передаётся на сервер отдельно. Без этих файлов
соответствующий offline тест помечается skipped; live-приёмка требует их наличия.
Остальные browser-тесты используют собственные данные. Assisted-разметка не является Gold.

CLI использует тот же импортёр. Windows gate выше подготавливает `.tmp/venv`:

```powershell
& .tmp/venv/Scripts/python.exe -m app import-file --input examples/aitim_200_raw.json --dry-run
```

Серверные импорт и отчёт — две явные операции; вторая выполняется после окончания
задания, UUID берётся из первой команды:

```bash
mkdir -p .tmp/uploads/bootstrap
cp examples/aitim_200_raw.json .tmp/uploads/bootstrap/
docker compose --env-file .env.example --env-file .env run --rm --no-deps app import-file --input .tmp/uploads/bootstrap/aitim_200_raw.json --profile auto --apply
docker compose --env-file .env.example --env-file .env run --rm --no-deps app import-report --job-id UUID --summary | tee .tmp/reports/catalog-pilot.json
```

Без `--apply` CLI не пишет jobs/raw/товары. HTTP upload сохраняет preview job,
а `start` ставит его в очередь. При 1000 строках и более подготовка записей
происходит в worker с продолжением по последней порции. Ручные решения имеют
приоритет при повторе.
Валидный выбор VLM автоматически назначает категорию. Оператор может изменить
назначение, и его решение сохраняется при повторной обработке. Файл mapping:
`{"fields":{"name":"Описание","price":"Стоимость"},"confirmed":true}`.
Для продолжения CLI: `import-file --job-id UUID --apply`.

Для ранее завершённого задания `reclassify --job-id UUID` покажет число строк
к повторной классификации, а `reclassify --job-id UUID --apply` поставит их в очередь.
Команда работает с сохранёнными данными задания, даже если файл загрузки истёк.
Она также создаёт недостающие Product для старых назначений с категорией.
Кнопка «Распределить оставшиеся» с выбором «Все перечисленные» обрабатывает
позиции на проверке, без категории и с техническими ошибками. Лимит чтения карточек
поставщиков ограничивает только сетевое обогащение. В карточке можно утвердить
предложенную категорию одним нажатием. Вкладки «Товары» и «Категории» позволяют
убрать записи из каталога с подтверждением и сохранением истории.
[Чтение карточек поставщиков](docs/ksr.md#чтение-карточек-поставщиков).
Предметная live-проверка одношаговой классификации на aistation:
`bash scripts/test.sh --classification-live`.
[Реализация и проверки 02.4](docs/reports/stage-02-4.md).
[Исправления после ревью 75e1198](docs/reports/stage-02-4-review.md).
[Сравнение с рабочим импортом AITIM-200](docs/reports/stage-02-4-aitim-followup.md).

Проверка идентичности, opt-in benchmark и операции `merge-products` описаны
в [инструкции по объединению](docs/product-matching.md).
[Результаты этапа 03.5](docs/reports/stage-03-5-identity.md).

[Операции, транзакции и восстановление](docs/import.md) ·
[ТЗ](docs/technical-assignment.md) · [Матрица тестов](docs/test-matrix.md) ·
[Файлы и контракты](docs/files-changed.md) · [Результаты этапа 02](docs/reports/stage-02.md).
