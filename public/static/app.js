for (const form of document.querySelectorAll('form[data-busy]'))
  form.addEventListener('submit', (event) => {
    if (form.dataset.confirm && !confirm(form.dataset.confirm)) return event.preventDefault();
    if (form.dataset.undo) return sendWithUndo(event, form);
    for (const button of document.querySelectorAll('form[data-busy] button')) button.disabled = true;
    form.querySelector('button').textContent = form.dataset.busy;
  });

document.getElementById('add-member')?.addEventListener('click', () => {
  const template = document.getElementById('member-row-template');
  document.getElementById('member-fields').append(template.content.cloneNode(true));
});

document.getElementById('member-fields')?.addEventListener('click', (event) => {
  if (event.target.closest('.remove-member')) {
    const rows = document.querySelectorAll('#member-fields .member-row');
    if (rows.length > 1) event.target.closest('.member-row').remove();
    else for (const input of rows[0].querySelectorAll('input')) input.value = '';
  }
});

// Copy the formatted mail while Gmail opens. execCommand also works on http:// office addresses,
// where the newer navigator.clipboard is unavailable.
document.getElementById('send')?.addEventListener('click', (event) => {
  const link = event.currentTarget;
  const mail = document.getElementById('mail');
  let copied = false;
  document.addEventListener('copy', (event) => {
    event.clipboardData.setData('text/html', mail.innerHTML);
    event.clipboardData.setData('text/plain', mail.innerText);
    event.preventDefault();
    copied = true;
  }, { once: true });
  getSelection().selectAllChildren(mail);
  document.execCommand('copy');
  getSelection().removeAllRanges();
  // If copying failed, Gmail opens with the plain-text mail instead of an empty message.
  if (copied && !link.href.includes('copied=1')) link.href += '&copied=1';
});

// The server waits before it really sends. Meanwhile the page offers Undo, which posts the undo form
// normally; the waiting send then finds the mail undone and stops.
function sendWithUndo(event, form) {
  event.preventDefault();
  const undo = document.getElementById('undo');
  const count = document.getElementById('countdown');
  const sent = fetch(form.action, { method: 'POST', body: new FormData(form) });
  form.hidden = true;
  undo.hidden = false;
  setTimeout(() => { undo.querySelector('button').disabled = false; }, 1000);  // the send is registered by then
  let left = Number(form.dataset.undo);
  const timer = setInterval(() => {
    left -= 1;
    if (left > 0) return (count.textContent = left);
    clearInterval(timer);
    undo.textContent = 'Sending…';
  }, 1000);
  sent.finally(() => location.reload());
}

// The box for a new task opens only from its button.
const taskButton = document.getElementById('add-task');
const taskForm = document.getElementById('add-task-form');
function showTask(open) {
  taskForm.hidden = !open;
  taskButton.setAttribute('aria-expanded', String(open));
  (open ? document.getElementById('new-task') : taskButton).focus();
}
taskButton?.addEventListener('click', () => showTask(taskForm.hidden));
document.getElementById('cancel-task')?.addEventListener('click', () => showTask(false));

// Edit the mail in place. Only the marked texts can be typed in, and they are saved as plain text.
const editForm = document.getElementById('edit-form');
if (editForm) {
  const email = document.querySelector('.email');
  const fields = [...email.querySelectorAll('[data-field]')];
  // Sending while editing would send the old text, so Send is hidden until the changes are saved or cancelled.
  const send = document.querySelector('form[data-undo]') || document.getElementById('send');
  let before = [];
  const setEditing = (on) => {
    email.classList.toggle('editing', on);
    for (const field of fields) {
      if (!on) field.removeAttribute('contenteditable');
      else try { field.contentEditable = 'plaintext-only'; } catch (e) { field.contentEditable = 'true'; }
    }
    document.getElementById('edit-mail').hidden = on;
    for (const id of ['save-mail', 'cancel-edit', 'edit-help']) document.getElementById(id).hidden = !on;
    if (send) send.hidden = on;
    for (const form of document.querySelectorAll('.mail-reset')) form.hidden = on;
  };
  document.getElementById('edit-mail').addEventListener('click', () => {
    before = fields.map((field) => field.innerHTML);
    setEditing(true);
    (fields.find((field) => field.dataset.field.startsWith('work-')) || fields[0]).focus();
  });
  document.getElementById('cancel-edit').addEventListener('click', () => {
    fields.forEach((field, i) => { field.innerHTML = before[i]; });
    setEditing(false);
  });
  editForm.addEventListener('submit', () => {
    for (const field of fields) {
      const input = document.createElement('input');
      input.type = 'hidden';
      input.name = field.dataset.field;
      input.value = field.innerText;
      editForm.append(input);
    }
  });
}

// Light or dark theme. theme.js already applied the saved one before the page was drawn.
const themeButton = document.getElementById('theme');
function showTheme() {
  const dark = document.documentElement.dataset.theme === 'dark';
  themeButton?.setAttribute('aria-pressed', String(dark));
}
themeButton?.addEventListener('click', () => {
  const next = document.documentElement.dataset.theme === 'dark' ? 'light' : 'dark';
  document.documentElement.dataset.theme = next;
  try { localStorage.setItem('theme', next); } catch (e) { /* storage blocked: the choice lasts for this page */ }
  showTheme();
});
showTheme();
