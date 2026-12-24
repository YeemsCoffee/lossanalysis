// Shared behaviours, attached here because the content security policy blocks
// inline handlers.
//   data-href="/path"      clicking the row opens it
//   data-confirm="Sure?"   ask before submitting the form
document.addEventListener('click', e => {
  const row = e.target.closest('[data-href]');
  if (row && !e.target.closest('a, button, input, select')) {
    window.location = row.dataset.href;
  }
});
document.addEventListener('submit', e => {
  const message = e.target.dataset.confirm;
  if (message && !window.confirm(message)) e.preventDefault();
});
