/* Pre-paint theme (classic script in <head>): see core/theme.js. */
(function () {
  var pref = 'auto'
  try { var v = localStorage.getItem('smr-theme'); if (v === 'light' || v === 'dark') pref = v } catch (e) {}
  var dark = pref === 'dark' || (pref === 'auto' && window.matchMedia && matchMedia('(prefers-color-scheme: dark)').matches)
  var root = document.documentElement
  root.setAttribute('data-bs-theme', dark ? 'dark' : 'light')
  root.setAttribute('data-theme-pref', pref)
  try { if (localStorage.getItem('smr-privacy') === 'on') root.setAttribute('data-privacy', 'on') } catch (e) {}
})()
