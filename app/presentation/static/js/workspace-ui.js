// app/presentation/static/js/workspace-ui.js
// Общие уведомления, подписи состояний и диалоги управления.
import {api} from './api.js';

const $ = selector => document.querySelector(selector);

export const jobStatus = {
  uploaded: 'Загружено', validating: 'Проверяется', preview_ready: 'Готов preview',
  queued: 'В очереди', running: 'Обработка', cancel_requested: 'Остановка',
  canceled: 'Остановлено', failed: 'Ошибка', completed: 'Завершено',
  completed_with_issues: 'Завершено с замечаниями',
};

export const jobOperation = {
  import: 'Импорт номенклатуры', reclassify: 'Повторная классификация', ksr: 'Определение КСР',
};

export function notice(message, error = false) {
  const output = $('#notice');
  output.textContent = message;
  output.classList.toggle('notice--error', error);
}

export function fail(error) {
  notice(error.message || String(error), true);
}

export function listen(selector, event, callback) {
  $(selector).addEventListener(event, input => {
    try {
      Promise.resolve(callback(input)).catch(fail);
    } catch (error) {
      fail(error);
    }
  });
}

export function isAssignable(category) {
  return category.is_active && category.is_assignable && category.ancestors_active &&
    category.review_status !== 'deprecated';
}

export async function indexStatus() {
  const result = await api('/taxonomy/index-status');
  const states = {
    ready: 'готов', stale: 'ожидает синхронизации', syncing: 'синхронизируется',
    error: 'ошибка', uninitialized: 'не создан',
  };
  $('#index-status').textContent = `Индекс: ${states[result.status] || result.status} · событий в очереди: ${result.pending_events}`;
}

export function updateCategoryParents(categories) {
  const select = $('#category-parent');
  select.replaceChildren(new Option('Корневая категория', ''));
  categories
    .filter(category => category.is_active && category.ancestors_active && category.review_status !== 'deprecated')
    .map(category => ({id: category.id, path: category.path_names.join(' → ')}))
    .sort((a, b) => a.path.localeCompare(b.path, 'ru'))
    .forEach(category => select.add(new Option(category.path, category.id)));
}

export function bindCategoryDialog(onCreated, getParent = () => '') {
  const dialog = $('#category-dialog');
  listen('#new-category', 'click', () => {
    $('#category-parent').value = getParent() || '';
    dialog.showModal();
  });
  listen('#close-dialog', 'click', () => dialog.close());
  listen('#category-form', 'submit', async event => {
    event.preventDefault();
    const button = $('#category-form button[type="submit"]');
    button.disabled = true;
    try {
      const result = await api('/categories', {method: 'POST', body: JSON.stringify({
        name: $('#category-name').value,
        parent_id: $('#category-parent').value || null,
        is_assignable: $('#category-assignable').checked,
        description: $('#category-description').value || null,
        purpose: $('#category-purpose').value || null,
        exclusions: $('#category-exclusions').value || null,
        reason: $('#category-reason').value,
      })});
      dialog.close();
      $('#category-form').reset();
      await onCreated(result);
      notice('Категория создана. Индекс ожидает синхронизации.');
    } finally {
      button.disabled = false;
    }
  });
}

export function bindArchiveDialog() {
  const dialog = $('#archive-dialog');
  const button = $('#archive-confirm');
  let action;
  listen('#archive-cancel', 'click', () => dialog.close());
  listen('#archive-confirm', 'click', async () => {
    button.disabled = true;
    dialog.close();
    try {
      await action();
    } finally {
      button.disabled = false;
    }
  });
  return (description, callback) => {
    action = callback;
    $('#archive-description').textContent = description;
    dialog.showModal();
  };
}
