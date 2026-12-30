// Runs before the page is drawn, so the saved theme, or else the computer's, shows without a flash.
(() => {
  let saved = null;
  try { saved = localStorage.getItem('theme'); } catch (e) { /* storage blocked: follow the computer */ }
  const dark = saved ? saved === 'dark' : matchMedia('(prefers-color-scheme: dark)').matches;
  document.documentElement.dataset.theme = dark ? 'dark' : 'light';
})();
