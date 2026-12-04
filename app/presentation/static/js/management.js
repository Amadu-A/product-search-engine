// app/presentation/static/js/management.js
// Таблицы управления товарами, деревом категорий и историей заданий.
import {api, element} from './api.js';
import {
  bindArchiveDialog, bindCategoryDialog, fail, indexStatus, isAssignable,
  jobOperation, jobStatus, listen, notice, updateCategoryParents,
} from './workspace-ui.js';

const $ = selector => document.querySelector(selector);
const dateTime = new Intl.DateTimeFormat('ru', {dateStyle: 'short', timeStyle: 'short'});
const number = new Intl.NumberFormat('ru');
const actionButton = (label, action) => {
  const button = element('button', label);
  button.type = 'button';
  button.addEventListener('click', action);
  return button;
};

function pagination(prefix, offset, pageSize, total) {
  $(`#${prefix}-page`).textContent = total ? `${Math.floor(offset / pageSize) + 1} / ${Math.ceil(total / pageSize)}` : '';
  $(`#${prefix}-previous`).disabled = offset === 0;
  $(`#${prefix}-next`).disabled = offset + pageSize >= total;
}

function products() {
  const archive = bindArchiveDialog();
  const size = 25;
  let offset = 0;
  let token = 0;

  function productRow(product) {
    const name = element('th');
    name.scope = 'row';
    const open = element('a', product.canonical_name);
    open.href = `/?product=${encodeURIComponent(product.id)}`;
    name.append(open);
    const remove = actionButton('Удалить товар', () => {
      archive(`Удалить «${product.canonical_name}» и скрыть его предложения? Исходные записи и ручные решения останутся в истории.`, async () => {
        const result = await api(`/products/${product.id}/archive`, {method: 'POST', body: JSON.stringify({confirm: true})});
        await load();
        notice(`Товар удалён из каталога. Скрыто предложений: ${result.offers_archived}.`);
      });
    });
    const action = element('td');
    action.append(remove);
    const row = element('tr');
    row.append(name, element('td', product.mpn || '—'),
      element('td', product.manufacturer_name || '—'),
      element('td', product.category_name || 'Без категории'),
      element('td', number.format(product.seller_count)),
      element('td', dateTime.format(new Date(product.updated_at))), action);
    return row;
  }

  async function load() {
    const current = ++token;
    $('#product-count').textContent = 'Загрузка товаров…';
    pagination('products', 0, size, 0);
    const params = new URLSearchParams({q: $('#product-search').value.trim(), offset, limit: size});
    try {
      const result = await api(`/products?${params}`);
      if (current !== token) return;
      if (offset && offset >= result.total) {
        offset = Math.max(0, Math.ceil(result.total / size) - 1) * size;
        return load();
      }
      $('#product-count').textContent = result.total ? `Найдено товаров: ${number.format(result.total)}` : 'Товары не найдены';
      $('#products').replaceChildren(...result.items.map(productRow));
      pagination('products', offset, size, result.total);
    } catch (error) {
      if (current !== token) return;
      $('#product-count').textContent = 'Не удалось загрузить товары.';
      $('#products').replaceChildren();
      fail(error);
    }
  }

  listen('#product-search-form', 'submit', event => { event.preventDefault(); offset = 0; return load(); });
  listen('#products-previous', 'click', () => { offset = Math.max(0, offset - size); return load(); });
  listen('#products-next', 'click', () => { offset += size; return load(); });
  return load();
}

function history() {
  const size = 20;
  const status = $('#history-status');
  let jobs = [];
  let offset = 0;

  function render() {
    const operation = $('#history-operation').value;
    const days = Number($('#history-period').value);
    const start = Date.now() - days * 86400000;
    const filtered = jobs.filter(job => (!operation || job.operation === operation) &&
      (!status.value || job.status === status.value) && (!days || Date.parse(job.created_at) >= start));
    $('#history-result').textContent = filtered.length ? `Заданий: ${number.format(filtered.length)}` : 'Задания не найдены';
    $('#history').replaceChildren(...filtered.slice(offset, offset + size).map(job => {
      const state = element('span', jobStatus[job.status] || job.status, 'status-label');
      state.dataset.status = job.status;
      const statusCell = element('td');
      statusCell.append(state);
      const link = element('a', 'Открыть');
      link.href = `/admin/import?job=${encodeURIComponent(job.id)}`;
      link.setAttribute('aria-label', `Открыть задание от ${dateTime.format(new Date(job.created_at))}`);
      const action = element('td');
      action.append(link);
      const row = element('tr');
      row.append(element('td', dateTime.format(new Date(job.created_at))),
        element('td', jobOperation[job.operation] || jobOperation.import),
        element('td', number.format(job.operation_total ?? job.total_count)),
        element('td', number.format(job.operation_processed ?? job.processed_count)),
        statusCell, action);
      return row;
    }));
    pagination('history', offset, size, filtered.length);
  }

  for (const selector of ['#history-operation', '#history-status', '#history-period']) {
    listen(selector, 'change', () => { offset = 0; render(); });
  }
  listen('#history-previous', 'click', () => { offset = Math.max(0, offset - size); render(); });
  listen('#history-next', 'click', () => { offset += size; render(); });
  return api('/import-jobs').then(data => {
    jobs = data;
    for (const value of new Set(jobs.map(job => job.status))) {
      status.add(new Option(jobStatus[value] || value, value));
    }
    render();
  }).catch(error => {
    $('#history-result').textContent = 'Не удалось загрузить историю.';
    fail(error);
  });
}

let categoryRows = [];
const expanded = new Set();
const categoryOrigin = {ksr: 'Автоматически по КСР', automatic: 'Автоматическая',
  supplier: 'Каталог поставщика', manual: 'Вручную', petrovich: 'Исходная'};

function renderCategories() {
  const query = $('#manage-category-search').value.trim().toLocaleLowerCase('ru');
  const automatic = $('#manage-category-auto').checked;
  const flat = query || automatic;
  const active = categoryRows.filter(category => category.is_active)
    .sort((a, b) => a.sort_order - b.sort_order || a.name.localeCompare(b.name, 'ru'));
  const children = new Map();
  for (const category of active) {
    const siblings = children.get(category.parent_id) || [];
    siblings.push(category);
    children.set(category.parent_id, siblings);
  }
  const ids = new Set(active.map(category => category.id));
  const filtered = active.filter(category => (!automatic || ['automatic', 'ksr', 'supplier'].includes(category.category_origin)) &&
    category.path_names.join(' → ').toLocaleLowerCase('ru').includes(query));
  const visible = [];
  function appendBranch(category) {
    visible.push(category);
    if (expanded.has(category.id)) {
      for (const child of children.get(category.id) || []) appendBranch(child);
    }
  }
  if (flat) visible.push(...filtered.sort((a, b) => a.path_names.join(' → ').localeCompare(b.path_names.join(' → '), 'ru')));
  else for (const category of active.filter(node => !ids.has(node.parent_id))) appendBranch(category);
  $('#category-list-count').textContent = flat ?
    (filtered.length ? `Найдено: ${number.format(filtered.length)}` : 'Категории не найдены') :
    `Категорий: ${number.format(active.length)}`;
  $('#all-categories').replaceChildren(...visible.map(category => {
    const label = element('th');
    label.scope = 'row';
    const name = element('div', undefined, 'record-table__branch');
    if (!flat) {
      name.style.setProperty('--branch-depth', Math.min(category.path_names.length - 1, 10));
      if (children.has(category.id)) {
        const toggle = actionButton(expanded.has(category.id) ? '▾' : '▸', () => {
          if (expanded.has(category.id)) expanded.delete(category.id);
          else expanded.add(category.id);
          renderCategories();
          $('#all-categories').querySelector(`[data-category-toggle="${CSS.escape(category.id)}"]`)?.focus();
        });
        toggle.dataset.categoryToggle = category.id;
        toggle.className = 'record-table__toggle';
        toggle.setAttribute('aria-label', `Подкатегории: ${category.name}`);
        toggle.setAttribute('aria-expanded', String(expanded.has(category.id)));
        name.append(toggle);
      }
    }
    name.append(element('span', flat ? category.path_names.join(' → ') : category.name));
    if (category.ksr_code) name.append(element('small', `КСР ${category.ksr_code}`, 'muted'));
    label.append(name);
    if (category.origin_reason) label.append(element('small', category.origin_reason, 'muted'));
    const actions = element('div', undefined, 'record-table__actions');
    for (const [action, {short, label}] of Object.entries(categoryActions)) {
      const button = actionButton(short, () => openCategoryArchive(category, action));
      button.setAttribute('aria-label', label);
      actions.append(button);
    }
    const controls = element('td');
    controls.append(actions);
    const row = element('tr');
    row.append(label, element('td', number.format(category.product_count)),
      element('td', category.path_names.length),
      element('td', category.origin_created_at ? dateTime.format(new Date(category.origin_created_at)) : '—'),
      element('td', categoryOrigin[category.category_origin] || 'Исходная'), controls);
    return row;
  }));
}

async function loadCategories() {
  categoryRows = await api('/categories/tree');
  updateCategoryParents(categoryRows);
  renderCategories();
}

let archivedCategory;
let categoryArchivePlan;

function resetCategoryArchivePlan() {
  categoryArchivePlan = null;
  $('#archive-category-impact').textContent = '';
  $('#archive-category-confirm').hidden = true;
  $('#archive-category-preview').hidden = false;
}
const categoryActions = {
  deactivate: {short: 'Удалить', label: 'Удалить категорию'},
  rename: {short: 'Переименовать', label: 'Переименовать категорию'},
  move: {short: 'Перенести', label: 'Перенести категорию'},
  merge: {short: 'Объединить', label: 'Объединить категории'},
};
function openCategoryArchive(category, action = 'deactivate') {
  archivedCategory = {...category,action};
  $('#archive-category-title').textContent = categoryActions[action].label;
  $('#archive-category-confirm').textContent = categoryActions[action].label;
  $('#archive-category-path').textContent = category.path_names.join(' → ');
  const target = $('#archive-category-target');
  $('#archive-category-target-label').hidden = action === 'rename';
  $('#archive-category-target-label span').textContent = action === 'move' ? 'Новая родительская категория' : 'Перенести связанные записи';
  $('#archive-category-name-label').hidden = action !== 'rename';
  $('#archive-category-name').value = action === 'rename' ? category.name : '';
  target.replaceChildren(new Option({move:'В корень каталога',merge:'Выберите категорию'}[action] || 'Без переноса', ''));
  categoryRows.filter(c => (action === 'move' ? c.is_active && c.ancestors_active : isAssignable(c)) && !c.path_ids.includes(category.id))
    .sort((a,b) => a.path_names.join(' / ').localeCompare(b.path_names.join(' / '), 'ru'))
    .forEach(c => target.add(new Option(c.path_names.join(' → '), c.id)));
  resetCategoryArchivePlan();
  $('#archive-category-dialog').showModal();
}

function categories() {
  bindCategoryDialog(async result => {
    await loadCategories();
    const category = categoryRows.find(row => row.id === result.id);
    category?.path_ids.slice(0, -1).forEach(id => expanded.add(id));
    renderCategories();
  });
  listen('#manage-category-search', 'input', renderCategories);
  listen('#manage-category-auto', 'change', renderCategories);
  listen('#archive-category-cancel','click',() => $('#archive-category-dialog').close());
  listen('#archive-category-target','change',resetCategoryArchivePlan);
  listen('#archive-category-name','input',resetCategoryArchivePlan);
  listen('#archive-category-preview','click',async event => {
    const button = event.currentTarget;
    const target = $('#archive-category-target');
    const category = archivedCategory;
    const targetId = target.value;
    const name = $('#archive-category-name');
    const newName = name.value.trim();
    button.disabled = target.disabled = name.disabled = true;
    try {
      const proposal = await api('/taxonomy/change-sets', {method:'POST',body:JSON.stringify({
        action:category.action,category_id:category.id,target_category_id:targetId || null,
        new_name:newName || null,reason:categoryActions[category.action].label
      })});
      if (!$('#archive-category-dialog').open || archivedCategory !== category || target.value !== targetId) return;
      categoryArchivePlan = proposal;
      const plan = categoryArchivePlan.preview;
      const referenceCount = Object.values(plan.references).reduce((sum,count) => sum + count, 0);
      const impact = category.action === 'rename' ? `Новое название «${newName}».` :
        category.action === 'move' ? `Новый родитель «${target.selectedOptions[0].text}».` :
        target.value ? `Связи будут перенаправлены в «${target.selectedOptions[0].text}».` : 'Исторические связи сохранятся.';
      $('#archive-category-impact').textContent = `Активных товаров: ${plan.active_products}. Связей: ${referenceCount}. ${impact}`;
      $('#archive-category-confirm').hidden = false;
      button.hidden = true;
    } catch (error) {
      if (archivedCategory === category) $('#archive-category-impact').textContent = error.message;
    } finally {
      button.disabled = target.disabled = name.disabled = false;
    }
  });
  listen('#archive-category-confirm','click',async event => {
    const button = event.currentTarget;
    button.disabled = true;
    try {
      const plan = categoryArchivePlan;
      await api(`/taxonomy/change-sets/${plan.id}/apply`, {method:'POST',body:JSON.stringify({expected_sha256:plan.preview_sha256})});
      $('#archive-category-dialog').close();
      await loadCategories();
      await indexStatus();
      notice(plan.action === 'deactivate' ? 'Категория удалена из каталога. Индекс синхронизируется.' :
        'Изменение категории сохранено. Индекс синхронизируется.');
    } catch (error) {
      resetCategoryArchivePlan();
      $('#archive-category-impact').textContent = error.message;
      fail(error);
    } finally {
      button.disabled = false;
    }
  });
  listen('#reindex-button','click',async () => { await api('/taxonomy/reindex',{method:'POST'}); notice('Запрошена синхронизация индекса'); await indexStatus(); });
  setInterval(() => indexStatus().catch(fail), 5000);
  return Promise.all([loadCategories(), indexStatus()]);
}

const page = document.body.dataset.page;
const pages = {products, categories, history};
pages[page]().catch(fail);
