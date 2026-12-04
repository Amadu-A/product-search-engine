#!/usr/bin/env bash
# scripts/test.sh
# Ruff и все тесты в отдельном Docker stack с временной PostgreSQL, без production данных.
set -euo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")/.."
mkdir -p .tmp/{reports,coverage,logs,temp,pycache,browser}
dc=(docker compose -f compose.test.yaml)
mode="${1:-}"
if [[ "$mode" == '--live' || "$mode" == '--classification-live' || "$mode" == '--ksr-live' ||
      "$mode" == '--supplier-live' || "$mode" == '--source-groups-live' ]]; then
    if [[ "$mode" == '--live' ]]; then
        test -f examples/aitim_200_raw.json && test -f data/fixtures/categories_fixture.dump || { echo 'LIVE требует AITIM-200 и approved fixture dump'; exit 1; }
    fi
    docker network inspect ai-shared >/dev/null
    test_project=product-search-engine-live-tests
    if [[ "$mode" == '--supplier-live' ]]; then
        test_project=product-search-engine-supplier-live
    elif [[ "$mode" == '--source-groups-live' ]]; then
        test_project=product-search-engine-source-groups-live
    fi
    dc=(docker compose -p "$test_project" -f compose.test.yaml -f compose.live-test.yaml)
elif [[ "$mode" == '--identity-load' ]]; then
    test -r .env || { echo 'Для AMQP нужен .env существующего проекта'; exit 1; }
    docker network inspect ai-shared >/dev/null
    suffix="$(tr -d '-' < /proc/sys/kernel/random/uuid)"
    overlay=".tmp/temp/identity-load-$suffix.yaml"
    cat > "$overlay" <<YAML
services:
  tests:
    env_file: [./.env]
    environment:
      JOB_TRANSPORT: rabbitmq
      CATALOG_IDENTITY_LOAD_TEST: '1'
      RABBITMQ_QUEUE: product-search-engine.identity-test.$suffix
    networks: [test, shared]
networks:
  shared:
    external: true
    name: ai-shared
YAML
    dc=(docker compose -p "product-search-engine-identity-$suffix" -f compose.test.yaml -f "$overlay")
elif [[ $# -gt 0 && "$mode" != '--catalog-load' && "$mode" != '--supplier-load' ]]; then
    echo 'Используйте bash scripts/test.sh [--live|--classification-live|--ksr-live|--supplier-live|--source-groups-live|--catalog-load|--supplier-load|--identity-load]' >&2; exit 1
fi
test_network_overlay=''
configure_test_subnet() {
    local subnet="$1"
    if [[ ! "$subnet" =~ ^([0-9]{1,3}\.){3}[0-9]{1,3}/[0-9]{1,2}$ ]]; then
        echo 'PRODUCT_SEARCH_TEST_SUBNET должен содержать свободную подсеть IPv4 в формате CIDR' >&2
        exit 1
    fi
    test_network_overlay="$(mktemp .tmp/temp/test-network-XXXXXXXX.yaml)"
    cat > "$test_network_overlay" <<YAML
networks:
  test:
    ipam:
      config:
        - subnet: "$subnet"
YAML
    dc+=(-f "$test_network_overlay")
}
check_test_subnet() {
    python3 - "$1" <<'PY'
import ipaddress
import json
import subprocess
import sys

subnet = ipaddress.ip_network(sys.argv[1])
network_ids = subprocess.check_output(["docker", "network", "ls", "-q"], text=True).split()
docker_networks = json.loads(subprocess.check_output(["docker", "network", "inspect", *network_ids]))
routes = json.loads(subprocess.check_output(["ip", "-j", "-4", "route", "show", "table", "all"]))
addresses = [entry["Subnet"] for item in docker_networks for entry in item["IPAM"]["Config"] or []]
addresses += [entry["dst"] for entry in routes if entry.get("dst") not in (None, "default")]
for address in addresses:
    network = ipaddress.ip_network(address, strict=False)
    if network.version == 4 and subnet.overlaps(network):
        sys.exit(f"Тестовая подсеть {subnet} пересекается с {network}")
PY
}
if [[ -n "${PRODUCT_SEARCH_TEST_SUBNET:-}" ]]; then
    configure_test_subnet "$PRODUCT_SEARCH_TEST_SUBNET"
fi
cleanup() {
    # Удаляются только временные контейнеры этого test project; volumes не используются.
    "${dc[@]}" down || return
    if [[ -n "$test_network_overlay" ]]; then
        rm -f -- "$test_network_overlay"
    fi
}
trap cleanup EXIT
"${dc[@]}" config --quiet
"${dc[@]}" build tests
test_start_log="$(mktemp .tmp/logs/test-start-XXXXXXXX.log)"
test_services=(up -d --wait --wait-timeout 120 test-postgres test-qdrant)
if ! "${dc[@]}" --progress plain "${test_services[@]}" 2>&1 | tee "$test_start_log"; then
    if [[ -n "${PRODUCT_SEARCH_TEST_SUBNET:-}" ]] ||
        ! grep -Fq 'all predefined address pools have been fully subnetted' "$test_start_log"; then
        exit 1
    fi
    fallback_subnet=172.16.237.0/28
    if ! check_test_subnet "$fallback_subnet"; then
        echo 'Укажите свободную тестовую подсеть хоста в PRODUCT_SEARCH_TEST_SUBNET.' >&2
        exit 1
    fi
    printf 'Стандартный пул Docker исчерпан. Тестовая сеть: %s\n' "$fallback_subnet"
    configure_test_subnet "$fallback_subnet"
    "${dc[@]}" "${test_services[@]}"
fi
"${dc[@]}" run --rm --no-deps tests -m ruff check app tests migrations
"${dc[@]}" run --rm --no-deps tests -m ruff format --check app tests migrations
if [[ "$mode" == '--classification-live' ]]; then
    "${dc[@]}" run --rm --no-deps tests -m pytest tests/test_classification_live.py -s -ra
elif [[ "$mode" == '--ksr-live' ]]; then
    "${dc[@]}" run --rm --no-deps tests -m pytest tests/test_ksr.py::test_ksr_live_smoke -s -ra
elif [[ "$mode" == '--supplier-live' ]]; then
    "${dc[@]}" run --rm --no-deps tests -m pytest tests/test_supplier_enrichment.py::test_three_supplier_pages_and_shared_models -s -ra
elif [[ "$mode" == '--source-groups-live' ]]; then
    "${dc[@]}" run --rm --no-deps tests -m pytest tests/test_source_publication.py::test_supplier_groups_live -s -ra
elif [[ "$mode" == '--live' ]]; then
    "${dc[@]}" run --rm --no-deps tests -m pytest tests/test_catalog_live.py tests/test_catalog_browser.py::test_aitim200_browser_sql_qdrant --junitxml=.tmp/reports/pytest-live-browser.xml -ra
elif [[ "$mode" == '--catalog-load' ]]; then
    "${dc[@]}" run --rm --no-deps -e CATALOG_LOAD_TEST=1 tests -m pytest tests/test_catalog_load.py -s -ra
elif [[ "$mode" == '--supplier-load' ]]; then
    "${dc[@]}" run --rm --no-deps -e CATALOG_LOAD_TEST=1 tests -m pytest tests/test_supplier_load.py -s -ra
elif [[ "$mode" == '--identity-load' ]]; then
    "${dc[@]}" run --rm --no-deps tests -m pytest tests/test_catalog_load.py::test_identity_25000_rows -s -ra
else
    "${dc[@]}" run --rm --no-deps tests
fi
git diff --check
