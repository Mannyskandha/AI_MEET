for (const form of document.querySelectorAll('form[data-busy]'))
  form.addEventListener('submit', (event) => {
    if (form.dataset.confirm && !confirm(form.dataset.confirm)) return event.preventDefault();
    for (const button of document.querySelectorAll('form[data-busy] button')) button.disabled = true;
    form.querySelector('button').textContent = form.dataset.busy;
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
