/* Shared: one AudioContext for every sound (loud + mobile-safe) and CSS-driven sliding switches */
(function () {
  const AC = window.AudioContext || window.webkitAudioContext;
  let ctx = null, on = true;
  try { on = localStorage.getItem('sfx') !== 'off'; } catch (e) {}

  function audio() {
    if (!AC) return null;
    if (!ctx) ctx = new AC();
    if (ctx.state === 'suspended') ctx.resume();
    return ctx;
  }
  function tone(f0, f1, dur, vol) {
    if (!on) return;
    const c = audio(); if (!c) return;
    const t = c.currentTime, o = c.createOscillator(), g = c.createGain();
    o.type = 'sine';
    o.frequency.setValueAtTime(f0, t);
    o.frequency.exponentialRampToValueAtTime(f1, t + dur);
    g.gain.setValueAtTime(0.0001, t);
    g.gain.linearRampToValueAtTime(vol, t + 0.006);
    g.gain.exponentialRampToValueAtTime(0.0001, t + dur);
    o.connect(g); g.connect(c.destination);
    o.start(t); o.stop(t + dur + 0.02);
  }
  // [startHz, endHz, seconds, volume]  (volumes are ~4x the old ones)
  const P = {
    hover: [420, 760, .09, .30], click: [300, 980, .16, .60], pop: [620, 990, .10, .50],
    move: [380, 510, .05, .40], rotate: [520, 700, .06, .45], land: [260, 350, .07, .55],
    clear: [680, 920, .16, .60], over: [400, 120, .50, .60]
  };
  window.SFX = {
    play(n) { const p = P[n]; if (p) tone(p[0], p[1], p[2], p[3]); },
    tone,
    arp(notes, step, dur, vol) { notes.forEach((f, i) => setTimeout(() => tone(f, f * 1.02, dur, vol), i * step * 1000)); },
    prime() { audio(); },
    get unlocked() { return !!ctx && ctx.state === 'running'; },
    get enabled() { return on; },
    toggle() { on = !on; try { localStorage.setItem('sfx', on ? 'on' : 'off'); } catch (e) {} return on; }
  };

  const SEL = 'button,a.liquid-btn,.switch-opt';
  addEventListener('pointerdown', e => {
    audio(); // unlocks audio on the first touch (required on mobile)
    const t = e.target.closest && e.target.closest(SEL);
    if (t && !t.disabled && !t.closest('[data-nosfx]')) SFX.play('click');
  }, { passive: true });
  addEventListener('pointerover', e => {
    if (e.pointerType !== 'mouse') return; // no hover sounds on touch screens
    const t = e.target.closest && e.target.closest(SEL);
    if (!t || t.closest('[data-nosfx]')) return;
    if (e.relatedTarget && t.contains(e.relatedTarget)) return;
    SFX.play('hover');
  }, { passive: true });

  // Small toast message used by several pages
  let toastTimer;
  window.toast = function (msg) {
    let t = document.getElementById('toast');
    if (!t) { t = document.createElement('div'); t.id = 'toast'; document.body.append(t); }
    t.textContent = msg; t.classList.add('show');
    clearTimeout(toastTimer); toastTimer = setTimeout(() => t.classList.remove('show'), 3200);
  };

  // Sliding pill switch. The pill is positioned purely with CSS variables (--n, --i), no resize logic needed.
  window.Switch = {
    init(box, onChange) {
      const opts = [...box.querySelectorAll('.switch-opt')];
      box.style.setProperty('--n', opts.length);
      const set = i => {
        box.style.setProperty('--i', i);
        opts.forEach((o, j) => o.classList.toggle('active', j === i));
      };
      set(Math.max(0, opts.findIndex(o => o.classList.contains('active'))));
      opts.forEach((o, i) => o.addEventListener('click', () => { set(i); if (onChange) onChange(o.dataset.val); }));
    }
  };
})();
