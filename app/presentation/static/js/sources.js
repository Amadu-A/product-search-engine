// app/presentation/static/js/sources.js
// Восстанавливает состояние источника из сохранённых заданий и отображает реальные результаты.
import {api, element} from './api.js';
import {fail, listen, notice} from './workspace-ui.js';

const $ = selector => document.querySelector(selector);
const isTrusted = document.body.dataset.page === 'trusted';
const sources = {rows: [], adapters: []};
let selectedId = new URLSearchParams(location.search).get('source');
let editing = null;
let busy = false;
let poll;
let groupCursor = '';
let issueCursor = '';
let panelKey = '';
let taxonomy = [];
const labels = {
  queued: 'В очереди', running: 'Выполняется', cancel_requested: 'Останавливается',
  checked: 'Подключение проверено', accepted: 'Прайс разобран', unchanged: 'Прайс не изменился',
  download_error: 'Ошибка получения', format_error: 'Ошибка формата',
  storage_error: 'Ошибка сохранения', canceled: 'Остановлено',
  confirmation_required: 'Прайс требует подтверждения полноты',
  published: 'Публикация завершена', groups_analyzed: 'План сопоставления подготовлен',
};
const stats = {
  product_rows: 'Товарных строк', unique_ens: 'Уникальных ЕНС', repeat_rows: 'Повторных строк',
  on_request: 'Позиций «По запросу»', directions: 'Направлений', categories: 'Категорий',
  subcategory_paths: 'Путей подкатегорий', errors: 'Ошибок парсинга',
};
const publicationStats = {
  price_events: 'Наблюдений цены', changed_goods: 'Изменились сведения', changed_groups: 'Изменилось размещение',
  identity_reviews: 'Спорных совпадений', article_differences: 'Различий при сопоставлении по артикулу',
  review: 'На проверке', conflict: 'Конфликтов', error: 'Ошибок публикации',
  vlm_requests: 'Запросов VLM', search_calls: 'Поисков кандидатов по группам',
};
const count = value => value == null ? '—' : value.toLocaleString('ru');
const publicationBlocks = {
  goods: {
    unique_positions: 'Уникальных позиций', published: 'Распределено в этой операции',
    new_products: 'Создано карточек', matched_products: 'Сопоставлено с карточками',
    merged_products: 'Объединено карточек', unique_products: 'Уникальных карточек в каталоге',
    article_grouped_positions: 'Позиций в группах артикулов', article_groups: 'Групп артикулов',
    without_article: 'Самостоятельных товаров без артикула', unallocated: 'Без категории',
  },
  categories: {
    groups: 'Исходных групп', mapped_groups: 'Сопоставлено групп',
    reused_categories: 'Использовано категорий', new_categories: 'Создано категорий',
    positions_with_category: 'Позиций с категорией в каталоге',
  },
  prices: {
    new_offers: 'Создано предложений', active_offers: 'Предложений в каталоге',
    changed_prices: 'Цен обновлено', unchanged_prices: 'Цен сохранено',
    disappeared: 'Исчезло позиций', restored: 'Восстановлено позиций', on_request: 'Цен «По запросу»',
  },
};
const time = value => value ? new Date(value).toLocaleString('ru') : '—';
const runTime = value => value ? new Date(value).toLocaleString('ru', {timeZone:'Europe/Riga', timeZoneName:'short'}) : '—';
const day = value => value ? value.split('-').reverse().join('.') : '—';
const current = () => sources.rows.find(row => row.id === selectedId);
const active = row => ['queued', 'running', 'cancel_requested'].includes(row?.last_job?.status);
function state(row) {
  if (!row.enabled) return 'Отключён';
  const result = row.last_run?.counters || {};
  if (active(row)) {
    if (row.last_job.status !== 'running') return labels[row.last_job.status];
    if (result.publication_phase === 'missing') return 'Проверяется доступность предложений';
    if (result.publication_phase === 'offers') return 'Сопоставление и публикация товаров и цен';
    if (result.publication_snapshot_id) return 'Сопоставление групп поставщика';
    if (row.last_job.status === 'running' && result.download_url && !result.sha256) return 'Ссылка на прайс найдена';
    return labels[row.last_job.status];
  }
  if (result.reason?.startsWith('robots.txt')) return 'Получение ограничено robots.txt';
  if (result.result === 'published' && row.last_job?.status === 'completed_with_issues') {
    return 'Обработка завершена с ошибками';
  }
  return labels[result.result] || 'Не проверено';
}

function select(id) {
  selectedId = id;
  const url = new URL(location.href);
  url.searchParams.set('source', id);
  history.replaceState(null, '', url);
}

function link(url) {
  if (!url) return document.createTextNode('—');
  const address = new URL(url);
  if (address.protocol !== 'https:' || address.username || address.password) return document.createTextNode('—');
  const node = element('a', url);
  node.href = address.href;
  node.target = '_blank';
  node.rel = 'noopener noreferrer';
  return node;
}

function summary() {
  const body = $('#source-list');
  const rows = sources.rows.map(row => {
    const tr = document.createElement('tr');
    const cell = document.createElement('td');
    const button = element('button', row.name);
    button.type = 'button';
    button.setAttribute('aria-pressed', String(row.id === selectedId));
    button.addEventListener('click', () => { select(row.id); refresh().catch(fail); });
    button.disabled = !isTrusted && !row.enabled;
    cell.append(button);
    const snapshot = row.last_snapshot;
    tr.append(cell, ...['Excel-прайс', state(row), day(snapshot?.price_date),
      count(snapshot?.statistics.product_rows), count(snapshot?.statistics.unique_ens)]
      .map(value => element('td', value)));
    return tr;
  });
  if (rows.length) body.replaceChildren(...rows);
  else {
    const row = document.createElement('tr');
    const empty = element('td', 'Источников пока нет');
    empty.colSpan = 6;
    row.append(empty);
    body.replaceChildren(row);
  }
}

function fields(row) {
  const counters = row.last_run?.counters || {};
  $('#source-title').textContent = row.name + ' — подключение';
  $('#source-update').href = '/update?source=' + row.id;
  $('#source-check').disabled = busy || !row.enabled || active(row);
  $('#source-edit').disabled = busy || active(row);
  const entries = [
    ['Сайт', link(row.base_url)], ['Страница публикации прайса', link(row.publication_url)],
    ['Адаптер', sources.adapters.find(entry => entry.key === row.adapter_key)?.name || row.adapter_key],
    ['Способ доступа', 'Публичный'],
    ['robots.txt', row.respect_robots_txt ? 'Учитывается' : 'Индивидуальное исключение'],
    ['Последняя успешная проверка', time(row.last_successful_check)],
    ['Последний принятый прайс', day(row.last_snapshot?.price_date)],
    ['Последний опубликованный прайс', day(row.published_price_date)],
    ['Последняя публикация', time(row.published_at)],
    ['Расписание', row.schedule_enabled ? 'Включено' : 'Выключено'],
    ['Следующий запуск в Риге', runTime(row.schedule_next_at)],
    ['Позиций в прайсе', count(row.last_snapshot?.statistics.unique_ens)],
    ['Опубликовано', count(row.publication_summary.published)],
    ['Требуют проверки', count((row.publication_summary.review || 0) +
      (row.publication_summary.conflict || 0) + (row.publication_summary.error || 0))],
    ['Найденная ссылка на Excel', link(counters.download_url || row.last_snapshot?.download_url)],
    ['Последняя ошибка', row.last_error || '—'],
  ];
  definitions($('#source-fields'), entries);
}

function definitions(target, entries) {
  target.replaceChildren(...entries.map(([label, value]) => {
    const group = document.createElement('div');
    const definition = document.createElement('dd');
    definition.append(value);
    group.append(element('dt', label), definition);
    return group;
  }));
}

async function progress(row) {
  const href = row.last_job ? '/supplier-jobs/' + row.last_job.id : null;
  const details = href ? await api(href) : null;
  if (row.id !== selectedId || row.last_job?.id !== current()?.last_job?.id) return;
  const job = details?.job;
  const operation = {...row, last_job: job, last_run: details?.run};
  const status = state(operation);
  $('#source-start').disabled = busy || !row.enabled || active(operation);
  $('#source-upload').disabled = $('#source-start').disabled;
  const canPublish = !$('#source-start').disabled && !row.interrupted_job;
  $('#source-analyze').disabled = !canPublish || !row.last_snapshot;
  $('#source-publish').disabled = $('#source-analyze').disabled;
  $('#source-refresh').disabled = !canPublish;
  $('#source-stop').disabled = busy || !['running', 'queued'].includes(job?.status);
  $('#source-resume').disabled = busy || active(operation) || !(row.interrupted_job ||
    (['canceled', 'failed'].includes(job?.status) && details?.run.counters.result !== 'confirmation_required'));
  $('#source-progress').max = job?.operation_total || 4;
  $('#source-progress').value = job?.processed_count || 0;
  $('#source-report').hidden = !href;
  if (href) $('#source-report').href = '/api/v1' + href;
  const counters = details?.run.counters || {};
  $('#source-file').textContent = [counters.original_filename || counters.file_name,
    counters.bytes && (counters.bytes / 1048576).toFixed(1) + ' МиБ'].filter(Boolean).join(' · ');
  const acquisition = ['publish', 'analyze'].includes(counters.mode) ? 'Из принятого снимка' :
    counters.acquisition === 'manual' ? 'Ручная загрузка' : 'Автоматическое скачивание';
  const elapsed = job?.started_at && job.finished_at ?
    Math.round((new Date(job.finished_at) - new Date(job.started_at)) / 1000) + ' с' : '—';
  definitions($('#source-result-meta'), job ? [
    ['Способ получения', acquisition], ['Дата прайса', day(counters.price_date)],
    ['SHA-256', counters.sha256 || '—'], ['Время операции', elapsed],
    ['Результат проверки', counters.reason || status],
  ] : []);
  const needsConfirmation = counters.result === 'confirmation_required' && job?.status === 'completed_with_issues';
  $('#source-confirmation').hidden = !needsConfirmation;
  $('#source-confirm').disabled = busy || !row.enabled;
  $('#source-discard').disabled = busy;
  const comparison = counters.completeness || {};
  $('#source-comparison').replaceChildren(...(needsConfirmation ? [
    ...(comparison.reasons || []),
    `Товарные строки — ${count(comparison.previous_rows)} → ${count(comparison.current_rows)}.`,
    `ЕНС — ${count(comparison.previous_ens)} → ${count(comparison.current_ens)}.`,
  ].map(reason => element('li', reason)) : []));
  const data = counters.statistics;
  const published = {...counters.group_plan, ...counters.publication};
  const finished = counters.result === 'published';
  $('#source-publication').hidden = !counters.publication && !counters.group_plan;
  for (const [block, fields] of Object.entries(publicationBlocks)) {
    definitions($('#source-' + block), Object.entries(fields).map(([key, label]) => [
      label, count(published[key] ?? 0),
    ]));
  }
  $('#source-publication-result').textContent = !finished ? '' :
    !published.unallocated && !published.conflict && !published.error && !published.review ?
      `Обработка завершена. Все ${count(published.positions_with_category)} позиций поставщика распределены по категориям.` :
      `Обработка завершена. Распределено ${count(published.published)} из ${count(published.unique_positions ?? job.operation_total)}. Причины отказов доступны в отчёте.`;
  const labelsForCounters = counters.group_plan || counters.publication ? {...stats, ...publicationStats} : stats;
  $('#source-stats').replaceChildren(...(data ? Object.entries(labelsForCounters).map(([key, label]) => {
    const row = document.createElement('div');
    row.append(element('dt', label), element('dd', count(data[key] ?? published[key] ?? 0)));
    return row;
  }) : []));
  $('#source-events').replaceChildren(...(details?.events || []).map(event => element('li', event.message)));
  $('#source-progress-label').textContent = job && counters.publication_snapshot_id ?
    `${status} · ${count(job.processed_count)} / ${count(job.operation_total)}` : status;
  $('#source-issues').hidden = !counters.snapshot_id ||
    !(published.review || published.conflict || published.error);
  const nextKey = row.id + ':' + (job?.id || '');
  if (panelKey !== nextKey) {
    panelKey = nextKey;
    $('#source-plan').open = false;
    $('#source-issues').open = false;
  }
}

async function groupPage(after = '') {
  const row = current();
  if (!row) return;
  const path = '/supplier-sources/' + row.id + '/groups';
  const data = await api(path + '?after=' + encodeURIComponent(after));
  if (current()?.id !== row.id) return;
  groupCursor = data.after;
  $('#source-group-next').hidden = !groupCursor;
  if (!data.items.length) {
    $('#source-group-items').replaceChildren(element('li', 'Сохранённых соответствий пока нет'));
    return;
  }
  if (!taxonomy.length) taxonomy = await api('/categories/tree');
  const byId = new Map(taxonomy.filter(category => category.is_active && category.is_assignable)
    .map(category => [category.id, category]));
  $('#source-group-items').replaceChildren(...data.items.map(mapping => {
    const {evidence} = mapping;
    const li = element('li');
    li.append(element('strong', evidence.goods_type || 'Товарная группа'),
      element('p', [...(evidence.source_path || []), count(evidence.positions) + ' поз.'].join(' · ')),
      element('p', (evidence.examples || []).join(' · '), 'muted'),
      element('p', byId.get(mapping.category_id)?.path_names.join(' → ') || 'Категория недоступна'));
    const options = new Set([mapping.category_id, evidence.suggested_id, ...(evidence.candidate_ids || []),
      ...(evidence.inference?.candidates || [])]);
    const selectCategory = element('select');
    selectCategory.setAttribute('aria-label', 'Категория для ' + evidence.goods_type);
    const search = element('input');
    search.type = 'search';
    search.placeholder = 'Поиск категории';
    search.setAttribute('aria-label', 'Поиск категории для ' + evidence.goods_type);
    const approve = element('button', 'Изменить соответствие');
    approve.title = 'Сохранить выбранную категорию для группы источника';
    approve.type = 'button';
    function categoryOptions() {
      const query = search.value.trim().toLocaleLowerCase('ru');
      const matches = Array.from(byId.values()).filter(category =>
        query ? category.path_names.join(' → ').toLocaleLowerCase('ru').includes(query) :
          options.has(category.id)).slice(0, 25);
      selectCategory.replaceChildren(new Option('Выберите категорию', ''),
        ...matches.map(category => new Option(category.path_names.join(' → '), category.id)));
      approve.disabled = true;
    }
    categoryOptions();
    search.addEventListener('input', categoryOptions);
    selectCategory.addEventListener('change', () => { approve.disabled = !selectCategory.value; });
    async function apply(body) {
      await api(path + '/' + mapping.id + '/approve', {method:'POST', body:JSON.stringify(body)});
      notice('Соответствие сохранено. Оно применяется при следующей публикации.');
      await groupPage(after);
    }
    approve.addEventListener('click', () => apply({category_id:selectCategory.value}).catch(fail));
    const toolbar = element('div', undefined, 'toolbar');
    toolbar.append(search, selectCategory, approve);
    li.append(toolbar);
    if (evidence.proposal) {
      const create = element('button', 'Создать ' + evidence.proposal.path.join(' → '));
      create.type = 'button';
      create.addEventListener('click', () => {
        if (window.confirm(create.textContent + '?')) apply({create:true}).catch(fail);
      });
      li.append(element('p', evidence.proposal.reason, 'muted'), create);
    }
    return li;
  }));
}

async function issuePage(after = '') {
  const id = current()?.last_run?.counters?.snapshot_id;
  if (!id) return;
  const data = await api('/supplier-snapshots/' + id + '/issues?after=' + encodeURIComponent(after));
  issueCursor = data.after;
  $('#source-issue-next').hidden = !issueCursor;
  const rows = data.items.map(row => element('li',
    [`ЕНС ${row.ens_number}`, row.name, row.evidence.reason].filter(Boolean).join(' · ')));
  $('#source-issue-items').replaceChildren(...(rows.length ? rows : [element('li', 'Открытых замечаний нет')]));
}

async function refresh() {
  clearTimeout(poll);
  try {
    const data = await api('/supplier-sources');
    sources.rows = data.sources;
    sources.adapters = data.adapters;
    if (!current()) selectedId = sources.rows.find(row => row.enabled)?.id || sources.rows[0]?.id;
    const row = current();
    summary();
    $('#source-details').hidden = !row;
    if (isTrusted) {
      $('#source-add').disabled = !sources.adapters.length;
      if (row) fields(row);
    } else {
      const list = $('#source-select');
      list.replaceChildren(...sources.rows.filter(source => source.enabled).map(source => {
        const option = element('option', source.name);
        option.value = source.id;
        return option;
      }));
      list.disabled = !list.options.length;
      list.value = selectedId;
      if (row) await progress(row);
    }
  } finally {
    if (sources.rows.some(active)) poll = setTimeout(() => refresh().catch(fail), 1800);
  }
}

async function submit(mode) {
  const row = current();
  if (!row || busy) return;
  busy = true;
  const trigger = $({check:'#source-check', import:'#source-start', analyze:'#source-analyze',
    publish:'#source-publish', update:'#source-refresh'}[mode]);
  trigger.disabled = true;
  try {
    await api('/supplier-sources/' + row.id + '/jobs?mode=' + mode, {method:'POST'});
    notice('Задание поставщика сохранено');
  } finally {
    busy = false;
    await refresh();
  }
}

function openForm(row) {
  editing = row?.id || null;
  const form = $('#source-form');
  form.reset();
  form.elements.adapter_key.replaceChildren(...sources.adapters.map(adapter => {
    const option = element('option', adapter.name + ' (' + adapter.key + ')');
    option.value = adapter.key;
    return option;
  }));
  if (row) for (const name of ['name', 'base_url', 'publication_url', 'kind', 'adapter_key']) {
    form.elements[name].value = row[name];
  }
  form.elements.enabled.checked = row?.enabled ?? true;
  form.elements.respect_robots_txt.checked = row?.respect_robots_txt ?? true;
  form.elements.schedule_enabled.checked = row?.schedule_enabled || false;
  if (row) {
    form.elements.schedule_period.value = row.schedule_period;
    form.elements.schedule_weekday.value = row.schedule_weekday;
    const minutes = row.schedule_minute_utc;
    form.elements.schedule_time.value = [Math.floor(minutes / 60), minutes % 60]
      .map(part => String(part).padStart(2, '0')).join(':');
  }
  $('#source-form-status').textContent = '';
  $('#source-form-title').textContent = editing ? 'Редактировать источник' : 'Добавить источник';
  $('#source-dialog').showModal();
}

function formValues() {
  const form = $('#source-form');
  const [hour, minute] = form.elements.schedule_time.value.split(':').map(Number);
  const {schedule_time, ...fields} = Object.fromEntries(new FormData(form));
  return {
    ...fields,
    enabled: form.elements.enabled.checked,
    respect_robots_txt: form.elements.respect_robots_txt.checked,
    schedule_enabled: form.elements.schedule_enabled.checked,
    schedule_weekday: Number(form.elements.schedule_weekday.value),
    schedule_minute_utc: hour * 60 + minute,
  };
}

if (isTrusted) {
  listen('#source-add', 'click', () => openForm(null));
  listen('#source-edit', 'click', () => openForm(current()));
  listen('#source-close', 'click', () => $('#source-dialog').close());
  listen('#source-check', 'click', () => submit('check'));
  listen('#source-draft-check', 'click', async event => {
    const trigger = event.currentTarget;
    if (!$('#source-form').reportValidity()) return;
    trigger.disabled = true;
    $('#source-form-status').textContent = 'Проверяю скачивание и формат прайса…';
    try {
      const result = await api('/supplier-sources/check', {method:'POST', body:JSON.stringify(formValues())});
      $('#source-form-status').textContent = 'Excel проверен. Товарных строк ' + count(result.statistics.product_rows);
    } catch (error) {
      $('#source-form-status').textContent = error.message;
    } finally {
      trigger.disabled = false;
    }
  });
  listen('#source-form', 'submit', async event => {
    event.preventDefault();
    const method = editing ? 'PUT' : 'POST';
    const path = '/supplier-sources' + (editing ? '/' + editing : '');
    const trigger = event.submitter;
    if (trigger) trigger.disabled = true;
    try {
      const row = await api(path, {method, body:JSON.stringify(formValues())});
      $('#source-dialog').close();
      select(row.id);
      await refresh();
    } finally {
      if (trigger) trigger.disabled = false;
    }
  });
} else {
  listen('#source-select', 'change', event => { select(event.target.value); return refresh(); });
  listen('#source-start', 'click', () => submit('import'));
  listen('#source-analyze', 'click', () => submit('analyze'));
  listen('#source-publish', 'click', () => submit('publish'));
  listen('#source-refresh', 'click', () => submit('update'));
  listen('#source-resume', 'click', async () => {
    const row = current();
    const job = row?.interrupted_job || row?.last_job;
    if (job) await api('/supplier-jobs/' + job.id + '/resume', {method:'POST'});
    await refresh();
  });
  listen('#source-plan', 'toggle', event => {
    if (event.currentTarget.open) return groupPage();
  });
  listen('#source-issues', 'toggle', event => {
    if (event.currentTarget.open) return issuePage();
  });
  listen('#source-group-next', 'click', () => groupPage(groupCursor));
  listen('#source-issue-next', 'click', () => issuePage(issueCursor));
  listen('#source-upload', 'click', () => $('#source-input').click());
  listen('#source-input', 'change', async event => {
    const input = event.currentTarget;
    const file = input.files[0];
    input.value = '';
    const row = current();
    if (!file || !row || busy || !row.enabled || active(row)) return;
    busy = true;
    $('#source-start').disabled = true;
    $('#source-upload').disabled = true;
    const payload = new FormData();
    payload.append('file', file);
    notice('Загружаю ' + file.name);
    try {
      await api('/supplier-sources/' + row.id + '/upload', {method:'POST', body:payload});
      notice('Прайс поставлен в очередь на проверку');
    } finally {
      busy = false;
      await refresh();
    }
  });
  listen('#source-confirm', 'click', async () => {
    const row = current();
    const sha256 = row?.last_run?.counters?.sha256;
    if (!sha256 || busy || !window.confirm('Принять прайс с указанными отклонениями?')) return;
    busy = true;
    $('#source-confirm').disabled = true;
    try {
      await api('/supplier-jobs/' + row.last_job.id + '/confirm', {method:'POST', body:JSON.stringify({sha256})});
    } finally {
      busy = false;
      await refresh();
    }
  });
  listen('#source-discard', 'click', async () => {
    const row = current();
    if (!row?.last_job || busy || !window.confirm('Отклонить этот прайс?')) return;
    await api('/supplier-jobs/' + row.last_job.id + '/cancel', {method:'POST'});
    await refresh();
  });
  listen('#source-stop', 'click', async event => {
    event.currentTarget.disabled = true;
    const job = current()?.last_job;
    if (job) await api('/supplier-jobs/' + job.id + '/cancel', {method:'POST'});
    await refresh();
  });
}
refresh().catch(fail);
