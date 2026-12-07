/* First-visit splash: preloads the site behind a logo that fills up left -> right,
   then confetti + welcome message + sound. Runs once per browser session. */
(function () {
  var KEY = 'liquid_splash_v1', seen = false;
  try { seen = sessionStorage.getItem(KEY) === '1'; } catch (e) {}
  if (seen || /[?&]nosplash/.test(location.search)) return;

  var reduce = window.matchMedia && matchMedia('(prefers-reduced-motion: reduce)').matches;
  var root = document.documentElement;
  root.classList.add('splash-on');
  var failsafe = setTimeout(function () { root.classList.remove('splash-on'); }, 15000);

  var LOGO = '/static/roblo-no-bg.png';
  var ASSETS = ['/static/liquid.css', '/static/liquid.js', '/static/splash.js', LOGO,
                '/', '/downloader', '/studio', '/tetris', '/forum', '/login', '/register', '/terms', '/privacy'];
  var total = ASSETS.length + 2, done = 0, username = null, gate = false;
  var step = function () { done++; };

  function boot() {
    var el = document.createElement('div');
    el.id = 'splash';
    el.innerHTML = '<div class="sp-logo" id="spLogo"><img class="base" alt="" src="' + LOGO + '">' +
      '<img class="fill" alt="Roblo! Studio" src="' + LOGO + '"></div>' +
      '<div class="sp-text" id="spText"></div><div class="sp-hint" id="spHint">🔊 Tap anywhere for sound</div>' +
      '<canvas id="spConfetti"></canvas>';
    document.body.append(el);
    var logo = document.getElementById('spLogo'), text = document.getElementById('spText'),
        hint = document.getElementById('spHint'), cv = document.getElementById('spConfetti');
    // "Loading..." label (animated dots) until the logo is full
    text.classList.add('loading', 'show'); text.append('Loading');
    var dots = document.createElement('span'); dots.className = 'dots'; dots.textContent = '...'; text.append(dots);

    // ---- sound (browsers only allow audio after a tap, so we try, then ask) ----
    if (window.SFX) SFX.prime();
    var hintTimer = setTimeout(function () {
      if (window.SFX && SFX.enabled && !SFX.unlocked) hint.classList.add('show');
    }, 500);
    el.addEventListener('pointerdown', function () {
      if (!window.SFX) return;
      SFX.prime(); hint.classList.remove('show');
      setTimeout(function () { SFX.play('pop'); }, 30);
    }, { passive: true });

    // ---- real preloading: everything is fetched into the browser cache while the logo fills ----
    ASSETS.forEach(function (u) { fetch(u, { credentials: 'same-origin' }).then(step, step); });
    fetch('/api/me', { credentials: 'same-origin' }).then(function (r) { return r.json(); })
      .then(function (d) { if (d && d.user) username = d.user.username; }).catch(function () {}).then(step);
    var img = new Image(); img.onload = img.onerror = step; img.src = LOGO;
    if (document.readyState === 'complete') step(); else addEventListener('load', step);

    // ---- animation loop ----
    var MIN = reduce ? 700 : 2800, MAX = 9000, t0 = performance.now(), shown = 0, lastTick = 0, finished = false;
    function frame(now) {
      var elapsed = now - t0;
      var real = elapsed > MAX ? 1 : Math.min(1, done / total);
      var target = Math.min(real, elapsed / MIN);
      shown += (target - shown) * 0.1;
      if (target >= 1 && shown > 0.985) shown = 1;
      logo.style.setProperty('--p', (shown * 100).toFixed(2));
      var tick = Math.floor(shown * 12);
      if (tick > lastTick && shown < 1 && window.SFX && SFX.unlocked) {
        lastTick = tick; SFX.tone(280 + shown * 520, 360 + shown * 560, 0.07, 0.28);
      }
      if (shown >= 1 && !finished) { finished = true; finish(); return; }
      requestAnimationFrame(frame);
    }
    requestAnimationFrame(frame);

    function finish() {
      clearTimeout(hintTimer);
      text.classList.remove('show');            // fade "Loading..." out, then fade the welcome message in
      setTimeout(function () {
        text.classList.remove('loading');
        text.textContent = username ? 'Welcome back, ' + username + '!' : 'Welcome to Liquid Utility Website';
        text.classList.add('show');
      }, 260);
      if (window.SFX && SFX.unlocked) SFX.arp([523, 659, 784, 1047, 1319], 0.09, 0.34, 0.5);
      if (!reduce) confetti(cv);
      setTimeout(leave, reduce ? 500 : 2300);
    }
    function leave() {
      el.classList.add('out');
      root.classList.remove('splash-on');
      clearTimeout(failsafe);
      try { sessionStorage.setItem(KEY, '1'); } catch (e) {}
      setTimeout(function () { el.remove(); }, 800);
    }
  }

  function confetti(cv) {
    var ctx = cv.getContext('2d'), dpr = Math.min(window.devicePixelRatio || 1, 2);
    function size() { cv.width = innerWidth * dpr; cv.height = innerHeight * dpr; }
    size();
    var colors = ['#38bdf8', '#7dd3fc', '#ffffff', '#facc15', '#4ade80', '#f87171', '#c084fc', '#fb923c'];
    var parts = [], N = innerWidth < 600 ? 110 : 190;
    for (var i = 0; i < N; i++) {
      var a = Math.random() * Math.PI * 2, sp = (6 + Math.random() * 11) * dpr;
      parts.push({ x: cv.width / 2, y: cv.height * 0.42, vx: Math.cos(a) * sp, vy: Math.sin(a) * sp - 6 * dpr,
                   w: (6 + Math.random() * 7) * dpr, h: (4 + Math.random() * 6) * dpr, r: Math.random() * 6.28,
                   vr: (Math.random() - 0.5) * 0.45, c: colors[(Math.random() * colors.length) | 0] });
    }
    var start = performance.now();
    (function loop(now) {
      var age = now - start;
      ctx.clearRect(0, 0, cv.width, cv.height);
      parts.forEach(function (p) {
        p.vy += 0.28 * dpr; p.vx *= 0.992; p.x += p.vx; p.y += p.vy; p.r += p.vr;
        ctx.save(); ctx.globalAlpha = Math.max(0, 1 - age / 3200);
        ctx.translate(p.x, p.y); ctx.rotate(p.r); ctx.fillStyle = p.c;
        ctx.fillRect(-p.w / 2, -p.h / 2, p.w, p.h); ctx.restore();
      });
      if (age < 3200) requestAnimationFrame(loop); else ctx.clearRect(0, 0, cv.width, cv.height);
    })(start);
  }

  try {
    if (document.body) boot(); else document.addEventListener('DOMContentLoaded', boot);
  } catch (e) { root.classList.remove('splash-on'); }
})();
