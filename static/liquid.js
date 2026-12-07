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

  // Chunked, resumable upload shared by the forum and the FFmpeg studio.
  // Small files are copied into memory first (phone gallery files can vanish mid-upload otherwise);
  // big files are read piece by piece. Dropped connections and rate limits are retried automatically.
  const sleep = ms => new Promise(r => setTimeout(r, ms));
  async function jfetch(path, opts) {
    const r = await fetch(path, Object.assign({ credentials: 'same-origin' }, opts));
    const d = await r.json().catch(() => ({}));
    if (!r.ok) {
      const e = new Error(d.error || 'Request failed (' + r.status + ')');
      e.status = r.status; e.retry = d.retry_after; e.received = d.received; throw e;
    }
    return d;
  }
  window.Uploader = {
    // ctl: optional {cancelled:false}; set ctl.cancelled = true to abort.  Resolves to the upload id.
    async upload(file, onProg, purpose, ctl) {
      ctl = ctl || {};
      let buf = null;
      if (file.size <= 25 * 1024 * 1024) {
        try { buf = await file.arrayBuffer(); }
        catch (e) { throw new Error("Couldn't read that file. Pick it again, or choose it from the Files app instead of Photos."); }
      }
      const size = buf ? buf.byteLength : file.size;
      const init = await jfetch('/api/upload/init', { method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ size, name: file.name, purpose: purpose || 'post' }) });
      let off = 0, fails = 0;
      while (off < size) {
        if (ctl.cancelled) throw new Error('Cancelled');
        const end = Math.min(off + init.chunk, size);
        try {
          const part = buf ? buf.slice(off, end) : await file.slice(off, end).arrayBuffer();
          const d = await jfetch('/api/upload/' + init.upload_id + '?offset=' + off, {
            method: 'PUT', headers: { 'Content-Type': 'application/octet-stream' }, body: part });
          off = d.received; fails = 0; if (onProg) onProg(off / size);
        } catch (e) {
          if (e.status === 429) { await sleep(Math.max(1, e.retry || 1) * 1000); continue; }   // rate limited: just wait
          if (e.status && e.status < 500 && e.status !== 409) throw e;                       // a real refusal
          if (++fails > 8) throw new Error('The connection kept dropping during the upload. Try again, or use a smaller file.');
          if (e.received != null) off = e.received;                                           // server says where to resume
          await sleep(600 * fails);
        }
      }
      return init.upload_id;
    }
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
