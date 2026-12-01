// app/presentation/static/js/navigation.js
// Общая навигация, состояние сворачивания и информационный диалог.
const sidebar = document.querySelector('.sidebar');
const toggle = document.querySelector('[data-sidebar-toggle]');
const menu = document.querySelector('#sidebar-menu');
const narrow = matchMedia('(max-width: 760px)');
const storageKey = 'pse-sidebar-collapsed';
let collapsed = localStorage.getItem(storageKey) === 'true';
let mobileOpen = false;

function render() {
  const expanded = narrow.matches ? mobileOpen : !collapsed;
  document.body.toggleAttribute('data-sidebar-collapsed', !narrow.matches && collapsed);
  menu.hidden = narrow.matches && !mobileOpen;
  toggle.setAttribute('aria-expanded', String(expanded));
  const label = expanded ? 'Свернуть меню' : 'Развернуть меню';
  toggle.setAttribute('aria-label', label);
  toggle.title = label;
}

toggle.hidden = false;
toggle.addEventListener('click', () => {
  if (narrow.matches) mobileOpen = !mobileOpen;
  else {
    collapsed = !collapsed;
    localStorage.setItem(storageKey, String(collapsed));
  }
  render();
});
narrow.addEventListener('change', () => {
  mobileOpen = false;
  if (narrow.matches && menu.contains(document.activeElement)) toggle.focus();
  render();
});
sidebar.addEventListener('keydown', event => {
  if (event.key === 'Escape' && narrow.matches && mobileOpen) {
    mobileOpen = false;
    render();
    toggle.focus();
  }
});
document.querySelector('[data-about]').addEventListener('click', () => {
  document.querySelector('#about-dialog').showModal();
});
render();
