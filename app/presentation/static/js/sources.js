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
const labels = {
  queued: 'В очереди', running: 'Выполняется', cancel_requested: 'Останавливается',
  checked: 'Подключение проверено', accepted: 'Прайс разобран', unchanged: 'Прайс не изменился',
  download_error: 'Ошибка получения', format_error: 'Ошибка формата',
  storage_error: 'Ошибка сохранения', canceled: 'Остановлено',
};
const stats = {
  product_rows: 'Товарных строк', unique_ens: 'Уникальных ЕНС', repeat_rows: 'Повторных строк',
  on_request: 'Позиций «По запросу»', directions: 'Направлений', categories: 'Категорий',
  subcategory_paths: 'Путей подкатегорий', errors: 'Ошибок',
};
const count = value => value == null ? '—' : value.toLocaleString('ru');
const time = value => value ? new Date(value).toLocaleString('ru') : '—';
const day = value => value ? value.split('-').reverse().join('.') : '—';
const current = () => sources.rows.find(row => row.id === selectedId);
const active = row => ['queued', 'running', 'cancel_requested'].includes(row?.last_job?.status);
const state = row => !row.enabled ? 'Отключён' :
  labels[active(row) ? row.last_job.status : row.last_run?.counters?.result] || 'Не проверено';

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
    ['Способ доступа', 'Публичный'], ['Последняя проверка', time(row.last_run?.finished_at)],
    ['Последний принятый прайс', time(row.last_snapshot?.downloaded_at)],
    ['Найденная ссылка на Excel', link(counters.download_url || row.last_snapshot?.download_url)],
    ['Последняя ошибка', counters.reason || '—'],
  ];
  $('#source-fields').replaceChildren(...entries.map(([label, value]) => {
    const group = document.createElement('div');
    const definition = document.createElement('dd');
    definition.append(value);
    group.append(element('dt', label), definition);
    return group;
  }));
}

async function progress(row) {
  const job = row.last_job;
  $('#source-start').disabled = busy || !row.enabled || active(row);
  $('#source-stop').disabled = busy || !['running', 'queued'].includes(job?.status);
  $('#source-progress-label').textContent = state(row);
  $('#source-progress').value = job?.processed_count || 0;
  const href = job ? '/supplier-jobs/' + job.id : null;
  $('#source-report').hidden = !href;
  if (href) $('#source-report').href = '/api/v1' + href;
  const details = href ? await api(href) : null;
  if (row.id !== selectedId) return;
  const counters = details?.run.counters || {};
  $('#source-file').textContent = counters.file_name ||
    (counters.bytes ? (counters.bytes / 1048576).toFixed(1) + ' МиБ' : '');
  const data = counters.statistics;
  $('#source-stats').replaceChildren(...(data ? Object.entries(stats).map(([key, label]) => {
    const row = document.createElement('div');
    row.append(element('dt', label), element('dd', count(data[key])));
    return row;
  }) : []));
  $('#source-events').replaceChildren(...(details?.events || []).map(event => element('li', event.message)));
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
  const trigger = $(mode === 'check' ? '#source-check' : '#source-start');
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
  $('#source-form-status').textContent = '';
  $('#source-form-title').textContent = editing ? 'Редактировать источник' : 'Добавить источник';
  $('#source-dialog').showModal();
}

function formValues() {
  const form = $('#source-form');
  return {...Object.fromEntries(new FormData(form)), enabled:form.elements.enabled.checked};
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
  listen('#source-stop', 'click', async event => {
    event.currentTarget.disabled = true;
    const job = current()?.last_job;
    if (job) await api('/supplier-jobs/' + job.id + '/cancel', {method:'POST'});
    await refresh();
  });
}
refresh().catch(fail);
