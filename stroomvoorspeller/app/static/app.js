(() => {
  'use strict';
  const $ = (id) => document.getElementById(id);
  const state = { settings: null, dashboard: null, activeView: 'dashboard', timer: null, promptedConfig: false, chartScrollInitialized: false };
  const prefs = window.stroomvoorspellerPreferences;
  const analysis = window.priceAnalysis;
  const openSettings = options => prefs.openSettings(options);
  const storageBytes = n => prefs.formatBytes(n);
  const TZ = 'Europe/Amsterdam';
  const statusNames = { known: 'Bekend', predicted: 'Voorspeld', missing: 'Ontbreekt' };
  const fmtDate = new Intl.DateTimeFormat('nl-NL', { timeZone: TZ, weekday: 'short', day: 'numeric', month: 'short' });
  const fmtTime = new Intl.DateTimeFormat('nl-NL', { timeZone: TZ, hour: '2-digit', minute: '2-digit', timeZoneName: 'short' });
  const fmtDateTime = new Intl.DateTimeFormat('nl-NL', { timeZone: TZ, day: 'numeric', month: 'short', hour: '2-digit', minute: '2-digit' });
  const fmtWindowDateTime = new Intl.DateTimeFormat('nl-NL', { timeZone: TZ, weekday: 'short', day: 'numeric', month: 'short', hour: '2-digit', minute: '2-digit' });
  const fmtNumber = new Intl.NumberFormat('nl-NL', { minimumFractionDigits: 3, maximumFractionDigits: 5 });
  const fmtDateKey = new Intl.DateTimeFormat('en-CA', { timeZone: TZ, year: 'numeric', month: '2-digit', day: '2-digit' });
  const fmtHour = new Intl.DateTimeFormat('nl-NL', { timeZone: TZ, hour: '2-digit' });
  const fmtFullDateTime = new Intl.DateTimeFormat('nl-NL', { timeZone: TZ, weekday: 'long', day: 'numeric', month: 'long', hour: '2-digit', minute: '2-digit' });
  function setText(id, value, fallback = '—') { const e = $(id); if (e) e.textContent = value == null || value === '' ? fallback : String(value); }
  function show(id, visible) { const e = $(id); if (e) e.hidden = !visible; }
  function describePriceSource(source = {}) {
    if (source.price_source === 'energy_charts_nl') {
      const choice = source.price_choice === 'all_in' ? 'all-in afnameprijs' : 'kale beursprijs';
      const supplier = source.price_choice === 'all_in' && source.supplier ? ` · ${source.supplier}` : '';
      return `Energy-Charts Nederland · ${choice}${supplier}`;
    }
    return source.tariff_entity || state.settings?.tariff_entity || 'Niet ingesteld';
  }
  function safeDate(value) { const d = new Date(value); return Number.isNaN(d.getTime()) ? null : d; }
  function dateKey(d) { return fmtDateKey.format(d); }
  function fmtPrice(value, unit) { if (value == null || value === '') return '—'; const n = Number(value); return Number.isFinite(n) ? `${fmtNumber.format(n)} ${unit || ''}`.trim() : '—'; }
  function humanTime(value, withDate = false) { const d = safeDate(value); return d ? (withDate ? fmtDateTime : fmtTime).format(d) : '—'; }
  function windowTime(value) { const d = safeDate(value); if (!d) return '—'; const text = fmtWindowDateTime.format(d); return text.charAt(0).toUpperCase() + text.slice(1); }
  function setConnection(online, text) { const e = $('connection-status'); e.classList.toggle('offline', !online); e.innerHTML = `<i></i> ${online ? 'Lokaal verbonden' : 'Niet verbonden'}`; if (text) e.title = text; }
  async function api(path, options = {}) {
    const response = await fetch(new URL(path.replace(/^\//, ''), document.baseURI), { cache: 'no-store', credentials: 'same-origin', ...options, headers: { Accept: 'application/json', ...(options.body ? { 'Content-Type': 'application/json' } : {}), ...(options.headers || {}) } });
    const type = response.headers.get('content-type') || '';
    if (!response.ok) { let message = `Aanvraag mislukt (${response.status})`; if (type.includes('json')) { const body = await response.json().catch(() => ({})); message = body.error || body.message || message; } throw new Error(message); }
    if (!type.includes('json')) throw new Error('De lokale app gaf geen JSON-antwoord.');
    return response.json();
  }
  function reportErrors(errors = []) {
    const relevant = Array.isArray(errors) ? errors : [];
    if (relevant.length) { $('notice').textContent = relevant.map(e => e.message || e.source || 'Bronfout').join(' · '); show('notice', true); }
    else show('notice', false);
  }
  function metricText(metrics) {
    if (!metrics || !metrics.n) return '';
    const unit = state.settings?.tariff_unit || '';
    return `Gemiddelde prijsafwijking: ${fmtPrice(metrics.mae, unit)} over ${metrics.n} kwartieren.`;
  }
  function updateStatus(data) {
    const configured = !!data.configured;
    setConnection(true);
    reportErrors(data.errors);
    renderMethods(data.method_status || {});
    const q = data.quality || {};
    const label = q.label || 'Voorlopig';
    setText('quality-tag', label); $('quality-tag').className = `tag ${/goed|volwassen|ready/i.test(label) ? 'tag-good' : 'tag-provisional'}`;
    setText('quality-title', /voorlopig/i.test(label) ? 'Opstartfase' : `Kwaliteit: ${label}`);
    setText('quality-reason', [(q.reasons || []).join(' · ') || (data.stale ? 'Brongegevens zijn verouderd.' : 'De prognose is adviserend.'), metricText(q.maturity?.metrics)].filter(Boolean).join(' '));
    const archive = data.archive || {};
    setText('coverage', archive.coverage_days != null ? `${fmtNumber.format(Number(archive.coverage_days))} dagen · ${archive.quarter_count ?? 0} kwartieren` : 'Nog geen kwartierarchief');
    setText('model-version', data.model_version || '—');
    const check = (stamp,changed) => stamp ? 'Gecontroleerd ' + humanTime(stamp,true) +
      (changed ? ' · Gewijzigd ' + humanTime(changed,true) : '') : 'Nog geen update';
    setText('price-update', check(data.last_price_update,data.price_changed_at));
    setText('weather-update', check(data.last_weather_update,data.weather_changed_at));
    setText('model-update', data.last_model_update ? `Berekend ${humanTime(data.last_model_update, true)}` : 'Nog geen update');
    setText('calculation-cadence', `Automatisch: elke ${data.calculation_interval_minutes || 5} min`);
    setText('price-source-state', data.stale ? 'Verouderd' : (data.last_price_update ? 'Actueel' : 'Wacht'));
    setText('weather-source-state', data.last_weather_update ? 'Beschikbaar' : 'Wacht');
    setText('model-source-state', data.last_model_update ? 'Gereed' : 'Wacht');
    setText('detail-price-source', describePriceSource(data.sources || {}));
    setText('detail-weather-source', data.sources?.weather_source || state.settings?.weather_source || 'Niet ingesteld');
    setText('detail-model-update', data.last_model_update ? humanTime(data.last_model_update, true) : 'Nog geen berekening');
    setText('missing-inputs', (q.missing_inputs || []).join(', ') || 'Geen gemeld');
    setText('provisional-detail', (q.reasons || []).join(' · ') || `Archiefdekking: ${archive.coverage_days ?? 0} dagen. De kwaliteit wordt lokaal opgebouwd.`);
    if (!configured) {
      if (!state.promptedConfig) { state.promptedConfig = true; void openSettings(); }
      show('notice', true); $('notice').textContent = 'Kies eerst een tariefbron om de prijsprognose te starten.';
    }
  }
  function normalizeSlots(input) {
    if (!Array.isArray(input)) return [];
    return input.map((s) => ({ ...s, startDate: safeDate(s.start), endDate: safeDate(s.end), value: s.price == null ? NaN : Number(s.price), status: ['known', 'predicted', 'missing'].includes(s.status) ? s.status : (s.price == null ? 'missing' : 'known') }))
      .filter(s => s.startDate && s.endDate && s.endDate > s.startDate).sort((a, b) => a.startDate - b.startDate);
  }
  function fillGaps(slots) {
    const result = [];
    for (let i = 0; i < slots.length; i++) {
      const current = slots[i]; result.push(current);
      const next = slots[i + 1]; if (!next) continue;
      for (let t = current.endDate.getTime(); t + 1 < next.startDate.getTime(); t += 900000) {
        const end = Math.min(t + 900000, next.startDate.getTime());
        if (end > t) result.push({ startDate: new Date(t), endDate: new Date(end), status: 'missing', value: NaN, source: 'Geen gegevens' });
        if (result.length > 1100) break;
      }
    }
    return result;
  }
  function renderChart(slots) {
    const svg = $('price-chart'), axis = $('chart-axis'), scroll = svg.parentElement, tooltip = $('chart-tooltip');
    const oldScroll = scroll.scrollLeft;
    svg.replaceChildren(); axis.replaceChildren(); show('chart-tooltip', false);
    let end = slots.length;
    while (end && (slots[end - 1].status === 'missing' || !Number.isFinite(slots[end - 1].value))) end--;
    const data = fillGaps(slots.slice(0, end));
    const boundary = data.find(s => s.status === 'predicted' && Number.isFinite(s.value));
    setText('forecast-boundary', boundary ? `Voorspelling vanaf ${humanTime(boundary.startDate, true)}.` : 'Er is nog geen voorspelling.');
    setText('chart-unit', data.find(s => s.unit)?.unit || state.settings?.tariff_unit || '');
    show('chart-empty', !data.length); svg.hidden = !data.length;
    if (!data.length) return;
    const compact = window.matchMedia('(max-width: 620px)').matches;
    const step = 11, height = compact ? 190 : 265;
    const pad = { l: 52, r: 18, t: compact ? 12 : 18, b: compact ? 34 : 43 }, width = Math.max(scroll.clientWidth, pad.l + data.length * step + pad.r), plotH = height - pad.t - pad.b;
    svg.style.width = `${width}px`;
    svg.setAttribute('viewBox', `0 0 ${width} ${height}`);
    const values = data.flatMap(s => [s.value, Number(s.lower), Number(s.upper)]).filter(Number.isFinite);
    const low = Math.min(0, ...values), high = Math.max(0, ...values);
    const span = Math.max(.05, high - low), min = low < 0 ? low - span * .07 : 0, max = high + span * .12;
    const el = (tag, attrs = {}, parent = svg) => { const n = document.createElementNS('http://www.w3.org/2000/svg', tag); for (const [k, v] of Object.entries(attrs)) n.setAttribute(k, String(v)); parent.append(n); return n; };
    const y = v => pad.t + (max - v) / (max - min) * plotH;
    axis.setAttribute('viewBox', `0 0 ${pad.l} ${height}`);
    for (let i = 0; i <= 4; i++) { const value = min + (max - min) * i / 4, yy = y(value); el('line', { x1: pad.l, x2: width - pad.r, y1: yy, y2: yy, stroke: Math.abs(value) < .0001 ? '#9ab1ac' : '#e8efed', 'stroke-width': 1 }); const label = el('text', { x: pad.l - 7, y: yy + 3, 'text-anchor': 'end', fill: '#647c7a', 'font-size': 9 }, axis); label.textContent = fmtNumber.format(value); }
    if (min < 0) el('line', { x1: pad.l, x2: width - pad.r, y1: y(0), y2: y(0), stroke: '#8da9a2', 'stroke-width': 1.4 });
    const count = data.length, barW = 7; let firstPredX = null, previousDay = '';
    const showTooltip = (slot, x) => {
      const unit = slot.unit || state.settings?.tariff_unit || 'EUR/kWh';
      const lines = [fmtFullDateTime.format(slot.startDate), ...(slot.status === 'predicted' ? [methodName(state.dashboard?.method?.id || state.settings?.active_method, state.dashboard?.model_version, state.dashboard?.method?.timestral_model)] : []), `${statusNames[slot.status]} · ${fmtPrice(slot.value, unit)}`];
      if (slot.status === 'predicted' && Number.isFinite(Number(slot.lower)) && Number.isFinite(Number(slot.upper)) && slot.lower != null && slot.upper != null) lines.push(`Indicatieve marge: ${fmtPrice(slot.lower, unit)} tot ${fmtPrice(slot.upper, unit)}`);
      tooltip.textContent = lines.join('\n'); show('chart-tooltip', true);
      tooltip.style.left = `${Math.max(4, Math.min(scroll.clientWidth - tooltip.offsetWidth - 4, x - scroll.scrollLeft + 12))}px`;
      tooltip.style.top = '12px';
    };
    data.forEach((s, i) => {
      const x = pad.l + i * step + (step - barW) / 2, center = x + barW / 2;
      const c = s.status === 'known' ? '#13866f' : s.status === 'predicted' ? '#df963f' : '#dce5e3';
      const day = dateKey(s.startDate);
      if (day !== previousDay) { if (i) el('line', { x1: pad.l + i * step, x2: pad.l + i * step, y1: pad.t, y2: pad.t + plotH, stroke: '#b7c9c5', 'stroke-dasharray': '3 4' }); const label = el('text', { x: center + 3, y: height - 7, fill: '#526b69', 'font-size': 10, 'font-weight': 700 }); label.textContent = fmtDate.format(s.startDate); previousDay = day; }
      if (s.status === 'predicted' && firstPredX === null) firstPredX = center;
      if (s.status === 'predicted' && s.lower != null && s.upper != null && Number.isFinite(Number(s.lower)) && Number.isFinite(Number(s.upper))) {
        const top = y(Number(s.upper)), bottom = y(Number(s.lower));
        el('rect', { x: x - 1, y: top, width: barW + 2, height: Math.max(1, bottom - top), fill: '#df963f', opacity: .16 });
        el('line', { x1: center, x2: center, y1: top, y2: bottom, stroke: '#bf7624', 'stroke-width': 1 });
        for (const yy of [top, bottom]) el('line', { x1: x - 1, x2: x + barW + 1, y1: yy, y2: yy, stroke: '#bf7624', 'stroke-width': 1 });
      }
      if (Number.isFinite(s.value)) { const yy = y(s.value), zero = y(0); el('rect', { x, y: Math.min(yy, zero), width: barW, height: Math.max(2, Math.abs(zero - yy)), rx: Math.min(2, barW / 2), fill: c, opacity: s.status === 'predicted' ? .7 : .92 }); }
      else el('rect', { x, y: y(0) - 2, width: barW, height: 3, rx: 1, fill: c });
      if (s.startDate.getMinutes() === 0 && s.startDate.getHours() % 3 === 0) { const tick = el('text', { x: center, y: height - 24, 'text-anchor': 'middle', fill: '#758689', 'font-size': 9 }); tick.textContent = fmtHour.format(s.startDate); }
      const hit = el('rect', { x: pad.l + i * step, y: pad.t, width: step, height: plotH, fill: 'transparent', tabindex: 0, role: 'button', 'aria-label': `${fmtFullDateTime.format(s.startDate)}, ${statusNames[s.status]}, ${fmtPrice(s.value, s.unit)}` });
      hit.addEventListener('pointerenter', () => showTooltip(s, center));
      hit.addEventListener('focus', () => showTooltip(s, center));
      hit.addEventListener('pointerleave', () => show('chart-tooltip', false));
      hit.addEventListener('blur', () => show('chart-tooltip', false));
      hit.addEventListener('click', () => showTooltip(s, center));
      hit.addEventListener('keydown', event => { if (event.key === 'Enter' || event.key === ' ') { event.preventDefault(); showTooltip(s, center); } });
    });
    if (firstPredX !== null) { el('line', { x1: firstPredX, x2: firstPredX, y1: pad.t, y2: pad.t + plotH, stroke: '#c67925', 'stroke-width': 1.3, 'stroke-dasharray': '4 4' }); const t = el('text', { x: firstPredX + 5, y: pad.t + 10, fill: '#a86922', 'font-size': 9 }); t.textContent = 'prognose start'; }
    const now = new Date();
    const current = data.findIndex(s => s.startDate <= now && now < s.endDate);
    if (current >= 0) {
      const fraction = (now - data[current].startDate) / (data[current].endDate - data[current].startDate);
      const nowX = pad.l + (current + fraction) * step;
      el('line', { x1: nowX, x2: nowX, y1: pad.t, y2: pad.t + plotH, stroke: '#bb4e36', 'stroke-width': 2, 'stroke-dasharray': '5 4', 'pointer-events': 'none' });
      const label = el('text', { x: nowX + 4, y: pad.t + 10, fill: '#a4402c', 'font-size': 10, 'font-weight': 800, 'pointer-events': 'none' });
      label.textContent = 'NU';
    }
    if (!state.chartScrollInitialized) { const next = data.findIndex(s => s.endDate > now), nextIndex = next < 0 ? 0 : next; scroll.scrollLeft = compact ? Math.max(0, pad.l + nextIndex * step - scroll.clientWidth / 2) : Math.max(0, nextIndex * step - 110); state.chartScrollInitialized = true; }
    else scroll.scrollLeft = oldScroll;
  }
  function renderWindows(windows, unit) {
    const root = $('window-groups'); root.replaceChildren();
    const groups = [['Bekend', windows?.known || []], ['Met prognose', windows?.mixed || []]];
    let shown = 0;
    for (const [title, entries] of groups) {
      if (!entries.length) continue;
      const section = document.createElement('section'); section.className = 'window-group'; const h = document.createElement('div'); h.className = 'group-title'; h.textContent = title; section.append(h);
      entries.slice(0, 2).forEach((w, i) => { const row = document.createElement('div'); row.className = 'window-item'; const rank = document.createElement('span'); rank.className = 'window-rank'; rank.textContent = String(i + 1); const desc = document.createElement('span'); const start = windowTime(w.start), end = windowTime(w.end); const strong = document.createElement('strong'); strong.textContent = `${start} – ${end}`; const small = document.createElement('small'); small.textContent = `${w.slots ?? ''}${w.slots != null ? ' kwartieren · ' : ''}${title === 'Bekend' ? 'volledig bekend' : 'bevat prognose'}`; desc.append(strong, small); const price = document.createElement('span'); price.className = 'window-price'; price.textContent = fmtPrice(w.average_price, unit); row.append(rank, desc, price); section.append(row); shown++; }); root.append(section);
    }
    if (!shown) { const empty = document.createElement('div'); empty.className = 'empty-state'; empty.textContent = 'Geen compleet, aaneengesloten venster gevonden voor deze duur.'; root.append(empty); }
  }
  function renderDashboard(data) {
    const method = data.method?.id || state.settings?.active_method;
    const shown = methodName(method, data.model_version, data.method?.timestral_model);
    const enabled = data.method?.enabled ?? state.settings?.forecast_methods?.[method];
    setText('shown-model', shown);
    setText('shown-quality', data.quality?.label || 'Voorlopig');
    setText('shown-model-state', enabled === false ? 'Je ziet alleen bekende prijzen.' : data.updated_at ? '' : 'Wacht op de eerste voorspelling.');
    setText('shown-model-issued', data.updated_at ? `Uitgegeven ${humanTime(data.updated_at, true)}${data.method?.weather_region ? ' · Weergebied: ' + ({local:'lokaal',nl:'Nederland (4 punten)',europe:'Nederland en buurlanden (10 punten)'}[data.method.weather_region] || data.method.weather_region) : ''}` : 'Bekende tarieven blijven zichtbaar zonder modelberekening.');
    setText('chart-model', data.updated_at ? `Prognose: ${shown}` : enabled === false ? 'Alleen bekende tarieven' : `Geselecteerd: ${shown} · wacht op prognose`);
    state.dashboard = data; const slots = normalizeSlots(data.slots); const current = data.current || {};
    setText('current-price', current.price == null ? '—' : fmtNumber.format(Number(current.price))); setText('current-unit', current.unit || ''); setText('current-entity', current.entity || describePriceSource(data.source || {})); setText('current-time', current.start ? `Start ${humanTime(current.start, true)}` : 'Geen huidig kwartier'); setText('current-origin', data.source?.price_source === 'energy_charts_nl' && current.status === 'known' ? 'Bekende marktprijs' : current.status === 'known' ? 'Bekend tarief' : current.status === 'predicted' ? 'Modelprognose' : 'Geen actuele waarde'); setText('current-state', statusNames[current.status] || 'Onbekend');
    const q = data.quality || {}; setText('uncertainty', q.band_calibrated ? 'Marge gebaseerd op eerdere voorspellingen' : 'Marge geschat door het model'); setText('band-note', 'De gekleurde band geeft aan hoeveel de verwachte prijs kan schommelen. De werkelijke prijs kan ook buiten die band vallen.'); $('forecast-legend').lastChild.textContent = ' Voorspeld'; setText('missing-inputs', (q.missing_inputs || []).join(', ') || 'Geen gemeld'); setText('provisional-detail', [(q.reasons || []).join(' · ') || 'Deze kwartierprognose is indicatief; bandbreedte is niet gekalibreerd.', metricText(q.maturity?.metrics)].filter(Boolean).join(' '));
    const noteTitle = document.querySelector('.provisional-note strong');
    if (noteTitle) noteTitle.textContent = q.maturity?.ready ? 'Lokaal geëvalueerde prognose' : 'Voorlopige prognose';
    const unit = current.unit || slots.find(s => s.unit)?.unit || ''; renderChart(slots); renderWindows(data.windows, unit); setText('last-refresh', `Laatst bijgewerkt: ${data.updated_at ? humanTime(data.updated_at, true) : '—'}`);
  }
  async function loadDashboard() {
    const request = Symbol();
    state.dashboardRequest = request;
    show('load-error', false);
    try {
      const hours = Number($('window-duration').value) || 1;
      const data = await api(`api/timeline?window_hours=${hours}`);
      if (state.dashboardRequest !== request) return;
      renderDashboard(data);
      setConnection(true);
    } catch (error) {
      if (state.dashboardRequest !== request) return;
      setConnection(false, error.message);
      setText('load-error-text', error.message);
      show('load-error', true);
    }
  }
  function usageText(u) {
    return u.elapsed_s + ' s verstreken · ' + u.cpu_s + ' s processortijd · maximaal ' + u.peak_mib + ' MiB geheugen';
  }

  function renderMethods(methods) {
    const time = stamp => stamp ? humanTime(stamp, true) : 'nog geen';
    const errors = [];
    $('method-status').replaceChildren();
    for (const [id, info] of Object.entries(methods)) {
      const row = document.createElement('p');
      const name = methodName(id);
      row.textContent = name + ' · Laatste succes ' + time(info.last_success) + ' · Laatste poging ' + time(info.last_attempt);
      if (info.usage?.peak_mib) row.textContent += ' · ' + usageText(info.usage);
      if (info.weather_observed) row.textContent += ' · Weer opgehaald ' + time(info.weather_observed);
      if (info.reused_model) row.textContent += ' · Eerdere training hergebruikt';
      if (info.error) {
        const warning = name + ' kon niet voorspellen. ' + info.error + (info.retry_after ? ' Nieuwe poging mogelijk vanaf ' + time(info.retry_after) + '.' : '');
        errors.push(warning);
        row.textContent += ' · ' + warning;
      }
      $('method-status').append(row);
    }
    show('method-details', !!Object.keys(methods).length);
    show('epex-actions', !!methods.epex);
    show('method-alert', !!errors.length);
    setText('method-alert', errors.join(' ') + ' Bekijk de status hieronder.');
  }

  async function checkEpex() {
    $('epex-check').disabled = true;
    setText('epex-result', 'Bronbestanden controleren…');
    try {
      const data = await api('api/epex/diagnose', {method:'POST'});
      const states = {missing:'nog niet aanwezig', corrupt:'beschadigd', unavailable:'niet leesbaar', ready:'in orde', recovered:'hersteld'};
      $('epex-result').replaceChildren();
      for (const src of data.sources) {
        const p = document.createElement('p');
        p.textContent = [src.source, states[src.state] || 'onbekend', src.rows != null && src.rows + ' regels',
          src.bytes != null && storageBytes(src.bytes), src.last && 'tot ' + humanTime(src.last, true),
          src.updated_at && 'gewijzigd ' + humanTime(src.updated_at, true)].filter(Boolean).join(' · ');
        $('epex-result').append(p);
      }
      return Array.from($('epex-result').children, p => p.textContent);
    } catch (e) { setText('epex-result', e.message); return [e.message]; }
    finally { $('epex-check').disabled = false; }
  }

  function activateView(view, focus = false) {
    state.activeView = view;
    for (const id of ['dashboard', 'analysis', 'data']) {
      const active = id === view;
      $(id + '-panel').hidden = !active;
      $(id + '-tab').classList.toggle('is-active', active);
      $(id + '-tab').setAttribute('aria-selected', String(active));
      $(id + '-tab').tabIndex = active ? 0 : -1;
    }
    if (focus) $(view + '-tab').focus();
    analysis.show(view === 'analysis');
    document.querySelector('.intro-row').hidden = view !== 'dashboard';
    if (view === 'data') void prefs.loadStorage();
  }
  function toast(message) { const t = $('toast'); t.textContent = message; show('toast', true); setTimeout(() => show('toast', false), 3600); }
  async function calculateNow() {
    const button = $('calculate-now'); button.disabled = true; button.textContent = 'Bezig…';
    try {
      const result = await api('api/calculate', {method:'POST'});
      await loadAll();
      toast(!$('method-alert').hidden ? 'Een model is uitgevallen. Bekijk de status.' : 'Berekening gereed · ' + (result.points ?? 0) + ' prognosekwartieren.');
    }
    catch (error) { show('notice', true); $('notice').textContent = `Berekenen mislukt: ${error.message}`; }
    finally { button.disabled = false; button.textContent = '↻ Bereken nu'; }
  }
  function methodName(method, version, size) {
    if (method === 'timestral') return ('Timestral ' + (size || state.settings?.timestral_model || '')).trim() + (version?.includes(':solar-wind-correction-1') ? ' · zon en wind' : '');
    if (method === 'local' && version?.startsWith('local-v4-')) return 'Lokale v4 (oude berekening)';
    if (method === 'local') return /adaptive-quarter-(\d+)/.test(version || '') ? `Lokaal adaptief v${version.match(/adaptive-quarter-(\d+)/)[1]}` : 'Lokaal adaptief';
    return {v4: 'Oorspronkelijke v4', epex: 'EpexPredictor NL'}[method] || 'Nog niet gekozen';
  }
  async function loadAll() {
    const dashboard = loadDashboard();
    try { state.settings = await api('api/settings?location=0'); } catch (_) { state.settings = null; }
    try { updateStatus(await api('api/status')); }
    catch (error) { reportErrors([{message: error.message}]); }
    await dashboard;
    if (state.activeView === 'analysis') await analysis.refresh();
  }
  function init() {
    analysis.init({api, openSettings, humanTime, storageBytes, settings: () => state.settings, toast});
    prefs.init({api, toast, onSettingsSaved: loadAll, openData: () => activateView('data', true),
      checkEpex, repairEpex: calculateNow, loadComparisons: analysis.list, deleteComparison: analysis.remove});
    $('settings-open').addEventListener('click', () => openSettings());
    $('calculate-now').addEventListener('click', calculateNow);
    $('retry').addEventListener('click', loadAll);
    $('window-duration').addEventListener('change', loadDashboard);
    $('epex-check').addEventListener('click', checkEpex);
    $('epex-retry').addEventListener('click', async () => {
      if ($('calculate-now').disabled) return;
      $('epex-retry').disabled = true;
      setText('epex-result', 'Bezig met opnieuw berekenen…');
      try { await calculateNow(); await checkEpex(); }
      finally { $('epex-retry').disabled = false; }
    });
    $('dashboard-tab').addEventListener('click', () => activateView('dashboard')); $('analysis-tab').addEventListener('click', () => activateView('analysis')); $('data-tab').addEventListener('click', () => activateView('data'));
    for (const [index, view] of ['dashboard', 'analysis', 'data'].entries()) $(view + '-tab').addEventListener('keydown', event => {
      if (event.key === 'ArrowLeft' || event.key === 'ArrowRight') { event.preventDefault(); const views = ['dashboard', 'analysis', 'data']; activateView(views[(index + (event.key === 'ArrowRight' ? 1 : 2)) % 3], true); }
    });
    window.addEventListener('resize', () => { if (state.dashboard) renderChart(normalizeSlots(state.dashboard.slots)); });
    loadAll(); state.timer = setInterval(() => { if (!document.hidden) void loadAll(); }, 60000);
    document.addEventListener('visibilitychange', () => { if (!document.hidden) void loadAll(); });
  }
  document.addEventListener('DOMContentLoaded', init);
})();
