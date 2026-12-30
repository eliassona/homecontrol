/* HomeControl compact UI. Loaded after the main script; reuses its render functions and element ids. */
(function () {
  const $ = id => document.getElementById(id);
  const main = document.querySelector('main');
  if (!main) return;

  // remove duplicated blocks that older versions of index.html contain
  ['phase-modal', 'room-sensors-section'].forEach(id => {
    const n = document.querySelectorAll('[id="' + id + '"]');
    for (let i = 1; i < n.length; i++) n[i].remove();
  });

  // give id-less sections an id (found by their label)
  const BY_LABEL = {Power: 'sec-power', Outside: 'sec-weather', Electricity: 'sec-price', Mining: 'sec-miner',
                    Automation: 'sec-automation', 'Coming soon': 'sec-soon'};
  Array.from(main.children).forEach(c => {
    const l = c.querySelector(':scope > .section-label');
    if (l && !c.id) {
      const k = Object.keys(BY_LABEL).find(k => l.textContent.trim().startsWith(k));
      if (k) c.id = BY_LABEL[k];
    }
  });
  const soon = $('sec-soon'); if (soon) soon.remove();

  // id, title, order on the page (most important first)
  const SECS = [['sec-power', 'Power', 1], ['sec-price', 'Electricity', 2], ['sec-tesla', 'Tesla', 3], ['heatpump-section', 'Heating', 4], ['tuya-section', 'Tuya', 5], ['sec-weather', 'Outside', 6],
    ['verisure-section', 'Alarm', 7], ['cameras-section', 'Cameras', 8], ['laundry-section', 'Laundry', 9], ['appliances-section', 'Kitchen', 10],
    ['vacuum-section', 'Robot vacuum', 11], ['lights-section', 'Lights', 12], ['room-sensors-section', 'Rooms', 13],
    ['sec-automation', 'Automation', 14], ['sec-miner', 'Miner', 15], ['markets-section', 'Bitcoin', 16], ['mail-section', 'Mail', 17]];
  const GLANCE = ['sec-power', 'sec-price', 'sec-weather', 'sec-tesla', 'heatpump-section', 'verisure-section', 'cameras-section', 'sec-miner'];

  let saved = {};
  try { saved = JSON.parse(localStorage.getItem('hc_open') || '{}'); } catch (e) {}
  const persist = () => { try { localStorage.setItem('hc_open', JSON.stringify(saved)); } catch (e) {} };

  // canvases can't be drawn while hidden, so redraw them when a section opens
  function redraw() {
    const t = (f) => { try { f(); } catch (e) {} };
    t(() => drawSparkline());
    t(() => { if (_priceSchedule.length) drawPriceChart(_priceSchedule, _priceAvg, _priceCurrentTime); });
    t(() => { if (_tomorrowSchedule.length) drawTomorrowChart(_tomorrowSchedule, _tomorrowAvg); });
    t(() => { if (_chHistory) drawChargeChart(_chHistory); });
    t(() => { if (_ccData) renderChargeCosts(); });
    t(() => { if (_hcData) drawHouseChart(-1); });
    t(() => { if (window._lastDevices) renderCameras(window._lastDevices); });
  }
  function setOpen(s, open, skip) {
    s.classList.toggle('open', open);
    saved[s.id] = open;
    if (!skip) persist();
    if (open) setTimeout(redraw, 30);
  }
  function mk(tag, cls, text) {
    const n = document.createElement(tag);
    if (cls) n.className = cls;
    if (text != null) n.textContent = text;
    return n;
  }

  // ── Tesla group: car + plan, wall connector, today, cost as tabs of ONE card ──
  const TABS = [['tesla-car-section', 'Car & plan'], ['tesla-section', 'Charger'],
                ['charge-history-section', 'Today'], ['charge-cost-section', 'Cost']];
  let tabState = 'tesla-car-section';
  try { tabState = localStorage.getItem('hc_tesla_tab') || tabState; } catch (e) {}
  const tg = mk('div'); tg.id = 'sec-tesla';
  const tbar = mk('div', 'ttabs');
  const tbtn = {};
  function showTab(id, skip) {
    tabState = id;
    if (!skip) { try { localStorage.setItem('hc_tesla_tab', id); } catch (e) {} }
    TABS.forEach(([pid]) => { const pn = $(pid); if (pn) pn.classList.toggle('active', pid === id); tbtn[pid].classList.toggle('on', pid === id); });
    setTimeout(redraw, 30);
  }
  TABS.forEach(([pid, label]) => {
    const b = mk('button', 'ttab', label); b.type = 'button';
    b.addEventListener('click', () => showTab(pid));
    tbar.appendChild(b); tbtn[pid] = b;
  });
  tg.appendChild(tbar);
  const firstPane = $('tesla-car-section') || $('tesla-section');
  if (firstPane) {
    main.insertBefore(tg, firstPane);
    TABS.forEach(([pid]) => { const pn = $(pid); if (pn) { pn.classList.add('tpane'); tg.appendChild(pn); } });
  }

  SECS.forEach(([id, title, order]) => {
    const s = $(id); if (!s) return;
    s.classList.add('sec'); s.style.order = order;
    const kids = Array.from(s.childNodes);
    const head = mk('div', 'sec-head');
    const l = mk('div', 'sec-l');
    l.appendChild(mk('div', 'sec-t', title));
    l.appendChild(mk('div', 'sec-sub'));
    head.appendChild(l);
    head.appendChild(mk('div', 'sec-v muted', '—'));
    head.appendChild(mk('span', 'chev', '›'));
    const body = mk('div', 'sec-body');
    kids.forEach(k => body.appendChild(k));
    s.appendChild(head); s.appendChild(body);
    head.addEventListener('click', () => setOpen(s, !s.classList.contains('open')));
    setOpen(s, !!saved[id], true);
  });

  if (firstPane) showTab(tabState, true);

  // glance strip
  const glance = mk('div', 'glance'); glance.id = 'glance';
  main.insertBefore(glance, main.firstChild);
  const tiles = {};
  GLANCE.forEach(id => {
    const name = SECS.find(x => x[0] === id)[1];
    const b = mk('button', 'tile'); b.type = 'button'; b.hidden = true;
    b.appendChild(mk('span', 'sec-t', name));
    b.appendChild(mk('span', 'sec-v', '—'));
    b.appendChild(mk('span', 'sec-sub'));
    b.addEventListener('click', () => {
      const s = $(id); if (!s) return;
      setOpen(s, true);
      s.scrollIntoView({behavior: 'smooth', block: 'start'});
    });
    glance.appendChild(b); tiles[id] = b;
  });

  // expand / collapse all
  const hdr = document.querySelector('header');
  if (hdr) {
    const btn = mk('button', 'hbtn', 'Expand all'); btn.type = 'button';
    btn.addEventListener('click', () => {
      const secs = SECS.map(x => $(x[0])).filter(Boolean);
      const open = btn.textContent === 'Expand all';
      secs.forEach(s => setOpen(s, open, true)); persist();
      btn.textContent = open ? 'Collapse all' : 'Expand all';
    });
    hdr.insertBefore(btn, $('last-updated'));
  }

  // ── summaries ────────────────────────────────────────────────────────────
  const fk = w => Math.abs(w) >= 1000 ? (Math.abs(w) / 1000).toFixed(2) + ' kW' : Math.round(Math.abs(w)) + ' W';
  const vals = (d, f) => Object.entries(d).filter(([, x]) => x && f(x)).map(([id, x]) => ({id, ...x}));

  function compute(d) {
    const M = {};
    const m = d.smart_meter;
    if (m && m.online) {
      const n = m.net_power_w || 0;
      M['sec-power'] = {v: fk(n), sub: n < 0 ? 'exporting to grid' : 'from grid', t: n < 0 ? 'good' : ''};
      if (typeof _hcData !== 'undefined' && _hcData && _hcData.totals && _hcData.totals.today.days)
        M['sec-power'].sub += ' · ' + _hcData.totals.today.kwh.toFixed(1) + ' kWh / ' + _hcData.totals.today.cost_total_sek.toFixed(0) + ' SEK today';
    }
    const p = d.electricity_price;
    if (p && p.online) {
      const r = p.today_max_ore > p.today_min_ore ? (p.price_now_ore - p.today_min_ore) / (p.today_max_ore - p.today_min_ore) : .5;
      M['sec-price'] = {v: Math.round(p.price_now_ore) + ' öre', sub: 'avg ' + Math.round(p.today_avg_ore) + ' · min ' + Math.round(p.today_min_ore),
        t: r < .33 ? 'good' : r > .66 ? 'bad' : 'warn'};
    }
    const w = d.outside_weather;
    if (w && w.online && w.temperature_c != null) M['sec-weather'] = {v: w.temperature_c.toFixed(1) + '°C', sub: w.weather_desc || ''};
    const c = d.tesla_car, wc = d.tesla_charger;
    const planTxt = ($('plan-badge') || {}).textContent;
    if (c && c.online) {
      M['sec-tesla'] = {v: Math.round(c.battery_pct) + '%', sub: [c.charge_state, planTxt && planTxt !== '—' ? planTxt.toLowerCase() : null].filter(Boolean).join(' · '),
        t: c.charging ? 'good' : c.battery_pct < 30 ? 'bad' : ''};
    } else if (wc && wc.online) {
      M['sec-tesla'] = {v: wc.charging ? fk(wc.power_w) : (wc.evse_state_str || '—'), sub: wc.vehicle_connected ? 'plugged in' : 'not connected', t: wc.charging ? 'good' : ''};
    }
    if (M['sec-tesla'] && typeof _chHistory !== 'undefined' && _chHistory && _chHistory.totals && _chHistory.totals.kwh > 0)
      M['sec-tesla'].sub += ' · ' + _chHistory.totals.kwh.toFixed(1) + ' kWh today';
    const mn = d.s9_miner;
    if (mn && mn.online) M['sec-miner'] = {v: mn.mining_active ? (mn.hashrate_5s_gh || 0).toFixed(0) + ' GH/s' : 'Paused',
      sub: mn.mining_active ? 'mining' : 'idle', t: mn.mining_active ? 'good' : 'muted'};
    const bt = d.bitcoin_market;
    if (bt && bt.online && bt.btc_price_sek != null) M['markets-section'] = {v: Math.round(bt.btc_price_sek).toLocaleString('sv-SE') + ' SEK',
      sub: (bt.btc_change_24h_pct >= 0 ? '+' : '') + bt.btc_change_24h_pct + '% 24h', t: bt.btc_change_24h_pct >= 0 ? 'good' : 'bad'};
    const rs = $('rule-state');
    if (rs) M['sec-automation'] = {v: rs.textContent || '—', sub: ($('rule-reason') || {}).textContent || '',
      t: /run/.test(rs.className) ? 'good' : /pause/.test(rs.className) ? 'bad' : 'muted'};
    const v = d.verisure;
    if (v && v.online) {
      const lbl = {ARMED_AWAY: 'Armed away', ARMED_HOME: 'Armed home', DISARMED: 'Disarmed'}[v.alarm_state] || v.alarm_state;
      M['verisure-section'] = {v: lbl, sub: v.open_doors > 0 ? v.open_doors + ' open' : 'all closed', t: v.open_doors > 0 ? 'bad' : 'good'};
    }
    const tuya = vals(d, x => x.device_type === 'tuya');
    if (tuya.length) {
      const t = tuya[0], plugs = t.timed_plugs || [], lights = t.motion_lights || [];
      const on = plugs.filter(p => p.on), subs = [];
      lights.forEach(l => { if (l.light_on) subs.push(l.name + ' light on'); else if (l.motion) subs.push(l.name + ': motion'); });
      const left = p => { if (!p.off_at) return ''; const m = Math.max(0, Math.ceil((new Date(p.off_at) - Date.now()) / 60000)); return ' ' + (m >= 60 ? Math.floor(m / 60) + ' h ' + (m % 60) + ' min' : m + ' min'); };
      M['tuya-section'] = {v: on.length ? on.map(p => p.name + left(p)).join(' · ') : (plugs.length ? plugs.map(p => p.name).join(' · ') + ' off' : '—'),
        sub: subs.join(' · '), t: on.length ? 'warn' : ''};
      if (!t.online) M['tuya-section'] = {v: 'Offline', sub: '', t: 'bad'};
    }
    const hps = vals(d, x => x.device_type === 'heatpump');
    if (hps.length) {
      const h = hps[0], a = (window._autoStatus || {})['heatpump_' + h.id] || {};
      if (!h.online || !h.available) M['heatpump-section'] = {v: 'Offline', sub: '', t: 'bad'};
      else {
        const subs = [];
        if (h.target_temp_c != null) subs.push('set ' + h.target_temp_c + '°C' + (a.enabled && a.offset ? ' (' + (a.offset > 0 ? '+' : '') + a.offset + ' price)' : ''));
        if (a.state === 'hold') subs.push('manual hold');
        const rt = a.room_temp != null ? a.room_temp : h.current_temp_c;
        if (a.room_temp != null) subs.unshift('living room');
        M['heatpump-section'] = {v: rt != null ? rt.toFixed(1) + '°C' : '—', sub: subs.join(' · '),
          t: h.hvac_action === 'heating' ? 'warn' : a.state === 'hold' ? 'warn' : ''};
      }
    }
    const hubs = vals(d, x => x.device_type === 'camera_hub');
    if (hubs.length) {
      const hub = hubs[0], cams = hub.cameras || [];
      if (!hub.online) M['cameras-section'] = {v: 'Offline', sub: '', t: 'bad'};
      else {
        const act = cams.filter(x => x.active && x.active.length), off = cams.filter(x => !x.online);
        const bats = cams.map(x => x.battery_pct).filter(x => x != null);
        const lastEv = cams.map(x => x.last_event).filter(Boolean).sort((a, b) => b.at < a.at ? -1 : 1)[0];
        const subs = [];
        if (act.length) subs.push(act.map(x => x.name).join(', '));
        else if (lastEv) { const mins = Math.round((Date.now() - new Date(lastEv.at).getTime()) / 60000);
          subs.push('last: ' + lastEv.label.toLowerCase() + ' ' + (mins < 60 ? mins + ' min ago' : Math.floor(mins / 60) + ' h ago')); }
        const so = hub.siren_on_event;
        if (so && so.count) subs.push(so.arming_at ? 'siren arms ' + new Date(so.arming_at).toLocaleTimeString([], {hour: '2-digit', minute: '2-digit'}) : so.on ? 'siren armed' : 'siren off');
        if (bats.length) subs.push('battery ≥ ' + Math.round(Math.min(...bats)) + '%');
        M['cameras-section'] = {
          v: act.length ? act.flatMap(x => x.active).filter((x, i, a) => a.indexOf(x) === i).join(' · ') : off.length ? off.length + ' offline' : 'Quiet',
          sub: subs.join(' · ') || cams.length + ' cameras',
          t: act.length ? 'bad' : off.length || (bats.length && Math.min(...bats) < 20) ? 'warn' : 'good'};
      }
    }
    if (hubs.some(h => h.panic && h.panic.active))
      M['cameras-section'] = {v: 'ALARM ON', sub: 'siren + lights on · PIN needed to stop', t: 'bad'};
    const ml = window._mail;
    if (ml && ml.status && ml.status.state && ml.status.state !== 'disabled') {
      const s = ml.status, last = (ml.mails || [])[0];
      let ago = 'no mail yet';
      if (last) { const mins = Math.round((Date.now() - new Date(last.received).getTime()) / 60000);
        ago = 'last: ' + (mins < 1 ? 'just now' : mins < 60 ? mins + ' min ago' : mins < 1440 ? Math.floor(mins / 60) + ' h ago' : Math.floor(mins / 1440) + ' d ago'); }
      M['mail-section'] = {v: s.state === 'listening' ? 'Listening' : s.state === 'error' ? 'Error' : 'Connecting', sub: ago,
        t: s.state === 'listening' ? 'good' : s.state === 'error' ? 'bad' : 'warn'};
    }
    const rooms = vals(d, x => x.device_type === 'room_sensor' && x.temperature != null);
    if (rooms.length) M['room-sensors-section'] = {v: (rooms.reduce((a, x) => a + x.temperature, 0) / rooms.length).toFixed(1) + '°C',
      sub: rooms.length + ' sensor' + (rooms.length > 1 ? 's' : '') + ' (avg)'};
    const lights = vals(d, x => x.device_type === 'light');
    if (lights.length) { const on = lights.filter(x => x.on).length;
      M['lights-section'] = {v: on + '/' + lights.length + ' on', sub: '', t: on ? 'warn' : 'muted'}; }
    const ha = d.home_assistant;
    if (ha && ha.online && ha.appliances) {
      const a = Object.values(ha.appliances), run = a.filter(x => x.operation_state === 'run').length;
      M['appliances-section'] = {v: run ? run + ' running' : 'Idle', sub: a.map(x => x.name).join(' · '), t: run ? 'good' : 'muted'};
    }
    const vac = vals(d, x => x.device_type === 'vacuum');
    if (vac.length) { const x = vac[0];
      M['vacuum-section'] = {v: x.online ? String(x.state || '—').replace(/_/g, ' ') : 'Offline',
        sub: x.battery_pct != null ? Math.round(x.battery_pct) + '% battery' : '', t: x.vacuum_error ? 'bad' : /clean/.test(x.state || '') ? 'good' : ''}; }
    const lau = vals(d, x => x.device_type === 'laundry');
    if (lau.length) {
      const run = lau.filter(x => { try { return laundryState(x.state)[2]; } catch (e) { return false; } });
      const left = run.filter(x => x.remaining_min != null).map(x => Math.round(x.remaining_min) + ' min left');
      M['laundry-section'] = {v: run.length ? run.length + ' running' : 'Idle', sub: left.join(' · ') || lau.map(x => x.name).join(' · '),
        t: run.length ? 'good' : 'muted'};
    }
    return M;
  }

  function update() {
    const d = window._lastDevices; if (!d) return;
    let M; try { M = compute(d); } catch (e) { return; }
    SECS.forEach(([id]) => {
      const s = $(id); if (!s) return;
      const m = M[id], v = s.querySelector('.sec-v'), sub = s.querySelector('.sec-sub');
      v.textContent = m ? m.v : '—';
      v.className = 'sec-v ' + (m ? (m.t || '') : 'muted');
      sub.textContent = m ? (m.sub || '') : '';
    });
    if (firstPane) {
      const vis = TABS.filter(([pid]) => $(pid) && $(pid).style.display !== 'none');
      TABS.forEach(([pid]) => { tbtn[pid].hidden = !vis.some(x => x[0] === pid); });
      if (vis.length && !vis.some(x => x[0] === tabState)) showTab(vis[0][0], true);
      tg.style.display = vis.length || M['sec-tesla'] ? '' : 'none';
    }
    GLANCE.forEach(id => {
      const t = tiles[id], m = M[id];
      t.hidden = !m;
      if (!m) return;
      t.querySelector('.sec-v').textContent = m.v;
      t.querySelector('.sec-v').className = 'sec-v ' + (m.t || '');
      t.querySelector('.sec-sub').textContent = m.sub || '';
    });
  }
  update();
  setInterval(update, 2000);
})();
