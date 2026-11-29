/* EasyFix toasts (owner's choice, Nov 2026): every message shows as a small toast in the corner
   instead of a box pushed into the page.
   - Server messages: rendered hidden in #ef-messages by templates/_toasts.html, shown here.
   - Messages that page scripts insert later as Bootstrap alerts (dismissible or floating) are
     caught as they appear and turned into toasts too, so no page code had to change.
   - window.efToast(text, type) is there for new code. type: success | info | warning | danger | error */
(function () {
  if (window.efToast) return;

  var LEVELS = { success: 'success', info: 'info', warning: 'warning', danger: 'danger', error: 'danger', primary: 'info', secondary: 'info', debug: 'info' };
  var ICONS = { success: 'fa-circle-check', info: 'fa-circle-info', warning: 'fa-triangle-exclamation', danger: 'fa-circle-exclamation' };
  var stack;

  function level(tags) {
    var words = String(tags || '').toLowerCase().split(/[\s-]+/);
    for (var i = 0; i < words.length; i++) if (LEVELS[words[i]]) return LEVELS[words[i]];
    return 'info';
  }

  function ensureStack() {
    if (stack && document.body.contains(stack)) return stack;
    stack = document.createElement('div');
    stack.className = 'ef-toasts';
    stack.setAttribute('aria-live', 'polite');
    document.body.appendChild(stack);
    return stack;
  }

  function close(t) {
    if (!t || t.dataset.closing) return;
    t.dataset.closing = '1';
    t.classList.remove('ef-in');
    setTimeout(function () { t.remove(); }, 200);
  }

  /** Show a toast. `html` is trusted only when it came from the server (already escaped there). */
  function show(content, type, isHtml) {
    var kind = level(type);
    var t = document.createElement('div');
    t.className = 'ef-toast ef-' + kind;
    t.setAttribute('role', kind === 'danger' || kind === 'warning' ? 'alert' : 'status');
    var icon = document.createElement('i');
    icon.className = 'fa-solid ' + ICONS[kind] + ' ef-toast-icon';
    icon.setAttribute('aria-hidden', 'true');
    var body = document.createElement('div');
    body.className = 'ef-toast-body';
    if (isHtml) body.innerHTML = content; else body.textContent = content;
    var x = document.createElement('button');
    x.type = 'button';
    x.className = 'ef-toast-close';
    x.setAttribute('aria-label', 'Close');
    x.innerHTML = '&times;';
    x.addEventListener('click', function () { close(t); });
    t.appendChild(icon); t.appendChild(body); t.appendChild(x);
    ensureStack().appendChild(t);
    requestAnimationFrame(function () { t.classList.add('ef-in'); });
    var wait = kind === 'danger' || kind === 'warning' ? 9000 : 5000;
    var timer = setTimeout(function () { close(t); }, wait);
    t.addEventListener('mouseenter', function () { clearTimeout(timer); });
    t.addEventListener('mouseleave', function () { timer = setTimeout(function () { close(t); }, 2500); });
    return t;
  }

  window.efToast = function (text, type) { return show(String(text == null ? '' : text), type, false); };

  // A Bootstrap alert a page script just inserted -> toast.
  function fromAlert(el) {
    if (!el.classList || !el.classList.contains('alert') || el.dataset.efKeep !== undefined) return;
    if (!(el.classList.contains('alert-dismissible') || el.classList.contains('position-fixed') || el.classList.contains('alert-custom'))) return;
    var type = (el.className.match(/\balert-(success|info|warning|danger|error|primary|secondary)\b/) || [])[1] || 'info';
    var copy = el.cloneNode(true);
    copy.querySelectorAll('.btn-close, button[data-bs-dismiss]').forEach(function (b) { b.remove(); });
    var text = (copy.innerText || copy.textContent || '').trim();
    el.remove();
    if (text) show(text, type, false);
  }

  function start() {
    var box = document.getElementById('ef-messages');
    if (box) {
      Array.prototype.forEach.call(box.children, function (m) { show(m.innerHTML.trim(), m.getAttribute('data-type'), true); });
      box.remove();
    }
    new MutationObserver(function (records) {
      records.forEach(function (r) {
        r.addedNodes.forEach(function (n) {
          if (n.nodeType !== 1 || (stack && stack.contains(n))) return;
          fromAlert(n);
          if (n.querySelectorAll) n.querySelectorAll('.alert').forEach(fromAlert);
        });
      });
    }).observe(document.body, { childList: true, subtree: true });
  }

  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', start); else start();
})();
