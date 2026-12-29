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
