// Reload every 10 seconds so new approvals show up, but never while a person is
// in the middle of something: typing, a field filled in, a box ticked, a step
// opened, or the tab hidden. The scroll position is kept across the reload.
//
// The Content-Security-Policy allows this script, and no other, by its hash.
(function () {
  var main = document.querySelector('main');
  var key = 'agw-scroll';
  try {
    var saved = sessionStorage.getItem(key);
    if (main && saved) main.scrollTop = +saved;
    sessionStorage.removeItem(key);
  } catch (e) {}

  function busy() {
    var active = document.activeElement;
    if (active && /^(INPUT|TEXTAREA|SELECT|BUTTON)$/.test(active.tagName)) return true;
    if (document.querySelector('details[open],input[type=checkbox]:checked')) return true;
    var fields = document.querySelectorAll('input[type=text]');
    for (var i = 0; i < fields.length; i++) {
      if (fields[i].value) return true;
    }
    return false;
  }

  setInterval(function () {
    if (document.hidden || busy()) return;
    try {
      if (main) sessionStorage.setItem(key, String(main.scrollTop));
    } catch (e) {}
    location.reload();
  }, 10000);
})();
