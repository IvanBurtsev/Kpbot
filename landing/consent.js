(function () {
  var KEY = 'kpbot_cookie_consent_v1';
  var loaded = false;

  function loadMetrika() {
    if (loaded || document.querySelector('script[data-metrika]')) {
      return;
    }
    loaded = true;
    var script = document.createElement('script');
    script.src = 'metrika.js?v=1';
    script.async = true;
    script.setAttribute('data-metrika', '1');
    document.head.appendChild(script);
  }

  var choice = null;
  try {
    choice = localStorage.getItem(KEY);
  } catch (error) {
    choice = null;
  }

  var banner = document.getElementById('cookie-banner');
  if (choice === 'accepted') {
    if (banner) { banner.hidden = true; }
    loadMetrika();
    return;
  }
  if (choice === 'declined') {
    if (banner) { banner.hidden = true; }
    return;
  }

  if (banner) { banner.hidden = false; }
  var accept = document.getElementById('cookie-accept');
  var decline = document.getElementById('cookie-decline');
  if (accept) {
    accept.addEventListener('click', function () {
      try { localStorage.setItem(KEY, 'accepted'); } catch (error) {}
      if (banner) { banner.hidden = true; }
      loadMetrika();
    });
  }
  if (decline) {
    decline.addEventListener('click', function () {
      try { localStorage.setItem(KEY, 'declined'); } catch (error) {}
      if (banner) { banner.hidden = true; }
    });
  }
})();
