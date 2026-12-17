(() => {
  'use strict';
  const $ = id => document.getElementById(id);
  const el = (tag, text, cls) => {
    const node = document.createElement(tag);
    if (text != null) node.textContent = text;
    if (cls) node.className = cls;
    return node;
  };
  const button = (text, fn) => Object.assign(el('button', text, 'button button-quiet'), {onclick: fn});
  const fmt = n => Number.isFinite(n) ? n.toLocaleString('nl-NL', {maximumFractionDigits: 2}) : '—';
  const cent = (n,u) => Number.isFinite(n) ? n * (u === 'EUR/MWh' ? .1 : 100) : null;
  const price = (n,u) => n == null ? '—' : fmt(cent(n,u)) + ' ct/kWh';
  const name = m => ({archive:'Epex achteraf',epex:'EpexPredictor',actual:'Werkelijke prijs',prediction:'Mijn voorspelling',timestral:'Timestral'})[m] || 'Timestral ' + m;
  const local = {timeZone:'Europe/Amsterdam'};
  const date = d => new Date(d).toLocaleDateString('nl-NL', {...local,day:'numeric', month:'short',year:'numeric'});
  const iso = d => new Date(d).toLocaleDateString('sv-SE', local);
  const colors = ['#253a50','#05836b','#b65b0b','#5b55c8','#0072af','#b62769'];
  const options = (id,values,label,selected) => {
    $(id).replaceChildren(...values.map(v => new Option(label(v),v)));
    if (values.includes(selected)) $(id).value = selected;
  };
  function tiles(id, data) {
    $(id).replaceChildren(...data.map(([label, value, note]) => {
      const tile = el('div',null,'card');
      tile.append(el('span',label),el('strong',value),el('small',note));
      return tile;
    }));
  }
  function table(id, headings, rows) {
    const t = el('table');
    const header = t.createTHead().insertRow();
    headings.forEach(h => header.append(el('th',h)));
    const body = t.createTBody();
    for (const row of rows) {
      const tr = body.insertRow();
      for (const cell of row) tr.insertCell().append(cell ?? '—');
    }
    $(id).replaceChildren(t);
  }
  let ctx, visible = false, comparing = false, review, reviewSeq = 0, daySeq = 0;
  function graph(id, rows, models, unit, mode = 'prices') {
    const root = $(id);
    root.replaceChildren();
    if (!rows.length) { root.textContent = 'Geen meetpunten beschikbaar.'; return; }
    const daily = mode === 'daily';
    const label = r => daily ? date(r.date) : mode === 'prices' ? ctx.humanTime(r.start, true) : r.label;
    const value = (r,m) => m === 'actual' ? r.actual : r.predictions[m];
    const legend = el('div',null,'ins-actions'), frame = el('div',null,'ins-plot');
    const slider = Object.assign(el('input'),{type:'range',min:0,max:rows.length-1,value:0});
    slider.setAttribute('aria-label','Meetpunt kiezen');
    const info = el('div',null,'ins-readout'), cursor = el('i');
    const enabled = new Set(models);
    root.append(legend,frame,slider,info);
    const color = m => colors[(models.indexOf(m)+(models.includes('actual') ? 0 : 1)) % colors.length];
    const pos = i => rows.length === 1 ? .5 : i/(rows.length-1);
    function inspect(i) {
      const r = rows[i];
      slider.value = i;
      cursor.style.left = pos(i)*100 + '%';
      info.replaceChildren(el('strong',label(r)));
      for (const m of enabled) {
        const v = value(r,m);
        const err = m !== 'actual' && v != null && r.actual != null ? ' (verschil ' + price(v-r.actual,unit) + ')' : '';
        const item = el('span', name(m) + ' ' + price(v,unit) + err);
        item.style.color = color(m);
        info.append(item);
      }
      if (r.issued_at) info.append(el('small','Voorspeld op ' + ctx.humanTime(r.issued_at,true)));
      slider.setAttribute('aria-valuetext',Array.from(info.children,n=>n.textContent).join(', '));
    }
    function draw() {
      const points = rows.flatMap(r => [...enabled].map(m => value(r,m))).filter(Number.isFinite);
      const low = points.length ? Math.min(...points) : 0;
      const high = points.length ? Math.max(...points) : 1;
      const svg = document.createElementNS('http://www.w3.org/2000/svg','svg');
      svg.setAttribute('viewBox','0 0 900 240');
      svg.setAttribute('preserveAspectRatio','none');
      frame.replaceChildren(svg,cursor);
      for (const m of enabled) {
        let path = '', gap = true;
        rows.forEach((r,i) => {
          const v = value(r,m);
          if (!Number.isFinite(v)) { gap = true; return; }
          if (i && r.start && Date.parse(r.start)-Date.parse(rows[i-1].start)>900000) gap = true;
          if (i && daily && Date.parse(r.date)-Date.parse(rows[i-1].date)>86400000) gap = true;
          const y = high===low ? 120 : 228-216*(v-low)/(high-low);
          path += (gap ? 'M' : 'L') + pos(i)*900 + ' ' + y + (gap ? 'h.1' : '');
          gap = false;
        });
        const line = document.createElementNS(svg.namespaceURI,'path');
        line.setAttribute('d',path);
        line.setAttribute('stroke',color(m));
        svg.append(line);
      }
      [high,low].forEach((v,i) => frame.append(el('small',price(v,unit),i?'ins-low':'ins-high')));
      frame.append(el('span',label(rows[0])),el('span',label(rows.at(-1))));
      inspect(Number(slider.value));
    }
    for (const m of models) {
      const toggle = button(name(m), () => {
        if (enabled.has(m) && enabled.size===1) return;
        if (!enabled.delete(m)) enabled.add(m);
        toggle.setAttribute('aria-pressed',String(enabled.has(m)));
        draw();
      });
      toggle.style.color = color(m);
      toggle.setAttribute('aria-pressed','true');
      legend.append(toggle);
    }
    frame.onpointermove = frame.onpointerdown = e => {
      const rect = frame.getBoundingClientRect();
      inspect(Math.round(Math.min(1,Math.max(0,(e.clientX-rect.left)/rect.width))*(rows.length-1)));
    };
    slider.oninput = () => inspect(Number(slider.value));
    draw();
  }
  async function day() {
    const token = ++daySeq, picker = $('review-date'), key = picker.value;
    $('day-prev').disabled = picker.selectedIndex <= 0;
    $('day-next').disabled = picker.selectedIndex >= picker.length-1;
    const bars = $('review-chart');
    for (const b of bars.children) b.setAttribute('aria-pressed',String(b.value===key));
    const selected = bars.children[picker.selectedIndex];
    if (selected) bars.scrollLeft = selected.offsetLeft - bars.clientWidth/2;
    $('review-line').textContent = 'Kwartierprijzen ophalen…';
    try {
      const data = await ctx.api('api/forecast-review/day?date='+key+'&days='+$('review-days').value);
      if (token !== daySeq) return;
      graph('review-line',data.quarters.map(r=>({...r,predictions:{prediction:r.prediction}})),['actual','prediction'],data.unit);
    } catch (e) { if (token===daySeq) $('review-line').textContent = e.message; }
  }
  async function reviewData(force=false) {
    const token = ++reviewSeq;
    $('review-loading').textContent = 'Voorspellingen bekijken…';
    try {
      const data = await ctx.api('api/forecast-review?days='+$('review-days').value+'&hours='+$('review-hours').value);
      if (token !== reviewSeq) return;
      $('review-loading').textContent = '';
      if (!force && JSON.stringify(data) === JSON.stringify(review)) return;
      review = data;
      const {summary:s,blocks:b,unit:u,status} = data;
      const historical = data.model_version && data.model_version !== data.configured_model_version;
      const size = data.model_version?.match(/^timestral-local-(\d+m)-/i)?.[1].toUpperCase();
      $('review-meta').textContent = name(data.method) + (data.method==='timestral' ? ' '+(size || ctx.settings()?.timestral_model || '') : '') +
        (historical ? ' · Eerdere versie, nog geen ochtendvoorspelling met de nieuwe instellingen' : '') +
        (status.last_success ? ' · Laatst berekend op '+ctx.humanTime(status.last_success,true) : '');
      $('review-alert').hidden = !!s.pairs && !status.error;
      $('review-alert').firstElementChild.textContent = [status.error, !s.pairs && 'Nog geen ochtendvoorspellingen met bekende prijzen voor deze methode en periode.'].filter(Boolean).join(' ');
      $('review-content').hidden = !s.pairs;
      if (!s.pairs) return;
      tiles('review-tiles', [
        ['Gemiddelde afwijking',price(s.mae,u),'Lager is beter'],
        ['Eerste 24 uur',price(s.mae_24h,u),'Vanaf het voorspelmoment'],
        ['Beoordeelde kwartieren',fmt(s.targets),s.issues===1?'1 ochtendvoorspelling':fmt(s.issues)+' ochtendvoorspellingen']
      ]);
      const valid = data.daily.filter(r=>r.pairs).map(r=>r.date);
      const max = Math.max(...data.daily.map(r=>r.mae)) || 1;
      $('review-chart').replaceChildren(...data.daily.map(r=>{
        const bar = button('',()=>{$('review-date').value=r.date; day();});
        bar.value = r.date;
        bar.disabled = !r.pairs;
        bar.className = '';
        bar.title = date(r.date)+' · '+price(r.mae,u);
        bar.setAttribute('aria-label',bar.title);
        const fill = el('i');
        fill.style.height = (r.pairs ? Math.max(2,100*r.mae/max) : 0)+'%';
        bar.append(el('small',fmt(cent(r.mae,u))),fill,el('span',date(r.date).slice(0,-5)));
        return bar;
      }));
      options('review-date',valid,date,valid.includes($('review-date').value) ? $('review-date').value : valid.at(-1));
      table('review-horizons',['Vooruit','Afwijking','Kwartieren'],data.horizons.filter(r=>r.pairs).map(r=>[r.horizon,price(r.mae,u),fmt(r.targets)]));
      $('review-cost').textContent = price(b.extra_cost,u);
      $('review-cost-info').textContent = b.days ? 'Gemiddelde meerprijs per kWh bij gebruik op het voorspelde moment. Gebaseerd op '+(b.days===1?'1 volledige dag.':b.days+' volledige dagen.') : 'Nog geen volledige dagen om het goedkoopste moment te beoordelen.';
      await day();
    } catch (e) { if (token===reviewSeq) $('review-loading').textContent=e.message; }
  }

  const base = 'api/comparisons';
  const post = (url,body) => ctx.api(url,{method:'POST',body:JSON.stringify(body)});
  const states = {queued:'In de wacht',running:'Bezig',paused:'Gepauzeerd',completed:'Klaar',
    completed_with_errors:'Deels mislukt',cancelled:'Gestopt'};
  const working = j => ['queued','running'].includes(j.state);
  const title = j => ctx.humanTime(j.created_at,true)+' · '+j.config.models.join(' / ')+' · '+states[j.state];
  const list = async () => (await ctx.api(base)).jobs.map(j=>({id:j.id,label:title(j),active:working(j)}));
  const remove = id => ctx.api(base+'/'+id,{method:'DELETE'});
  let prepared, previewToken=0, refreshToken=0, resultToken=0, busy=false, starting=false;
  let timer, result, group, lastKey;
  function message(text='') {
    $('bench-error').hidden = !text;
    $('bench-error').textContent = text;
  }
  function allowStart() {
    $('bench-start').disabled = !!(busy || starting || !prepared || (prepared.needs_confirmation && !$('bench-license').checked));
  }
  async function preview() {
    const token = ++previewToken;
    prepared = null;
    $('bench-license').checked = false;
    $('bench-consent').hidden = true;
    allowStart();
    const box = $('bench-preview');
    const custom = $('bench-days').value === 'custom';
    for (const id of ['bench-from','bench-to']) $(id).parentNode.hidden = !custom;
    const models = Array.from($('model-choices').querySelectorAll('input:checked'),n=>n.value);
    $('archive-choice').hidden = !models.includes('epex');
    if (models.length<2) { box.textContent='Kies minstens twee modellen.'; return; }
    const config = {models,days:custom?7:+$('bench-days').value,horizon_hours:+$('bench-hours').value,
      include_epex_reconstruction:models.includes('epex') && $('bench-archive').checked};
    if (custom) {
      config.start_date=$('bench-from').value;
      config.end_date=$('bench-to').value;
      if (!config.start_date || !config.end_date) { box.textContent='Kies een begin- en einddatum.'; return; }
    }
    box.textContent='Opgeslagen gegevens controleren…';
    try {
      const p = await post(base+'/preview',config);
      if (token!==previewToken) return;
      const epex = p.models.find(m=>m.id==='epex');
      const lines = [p.usable_days ? (p.usable_days===1 ? '1 bruikbare ochtend op '+date(p.dates[0].date) :
        p.usable_days+' bruikbare ochtenden van '+date(p.dates[0].date)+' t/m '+date(p.dates.at(-1).date))+
        (p.partial_days ? ' · '+p.partial_days+' met onvolledige prijzen.' : '.') : 'Geen bruikbare ochtenden gevonden. Kies een andere periode of kortere voorspeltermijn.'];
      if (epex) lines.push(epex.saved_cases+' gelijktijdige Epex-voorspellingen bewaard.' +
        (config.include_epex_reconstruction ? ' We proberen ontbrekende dagen apart na te rekenen met weer uit het archief.' : ' Alleen die dagen tellen mee voor Epex.'));
      if (p.usable_days) lines.push('Geschatte rekentijd '+Math.ceil(p.estimated_seconds/60)+' min. '+p.ram_warning);
      if (p.needs_confirmation) {
        const downloads = p.models.filter(m=>!m.ready);
        lines.push('Te downloaden voor '+downloads.map(m=>name(m.id)).join(', ')+' · '+ctx.storageBytes(p.download_bytes)+' nodig · '+ctx.storageBytes(p.free_bytes)+' vrij.');
        $('bench-consent').querySelector('a').href='https://huggingface.co/mistralai/Timestral-'+downloads[0].id+'/blob/main/LICENSE';
        if (!p.enough_space) lines.push('Onvoldoende vrije ruimte.');
      }
      box.replaceChildren(...lines.map(s=>el('div',s)));
      if (p.usable_days && p.enough_space && !(epex && !epex.saved_cases && models.length===2 && !config.include_epex_reconstruction)) {
        prepared=p;
        $('bench-consent').hidden=!p.needs_confirmation;
        allowStart();
      } else if (p.usable_days && epex && !epex.saved_cases && p.enough_space) box.append(el('div','Kies een extra Timestral-model of zet achteraf berekenen aan.'));
    } catch (e) { if (token===previewToken) box.textContent=e.message; }
  }
  async function choices() {
    const {models} = await ctx.api('api/models');
    const active = ctx.settings()?.timestral_model;
    const current = Array.from($('model-choices').querySelectorAll('input:checked'),n=>n.value);
    const chosen = current.length ? current : [active,ctx.settings()?.forecast_methods?.epex?'epex':models.find(m=>m.size!==active)?.size];
    $('model-choices').replaceChildren(...[...models,{size:'epex'}].map(m=>{
      const label = el('label'), id=m.size;
      const input = Object.assign(el('input'),{type:'checkbox',value:id,checked:chosen.includes(id)});
      label.append(input,el('strong',name(id)),el('small',id==='epex'?'Bewaarde voorspellingen':m.ready?'Beschikbaar':'Download '+ctx.storageBytes(m.download_bytes)));
      return label;
    }));
    await preview();
  }
  async function action(command,id) {
    message();
    try {
      if (command==='delete' || command==='restart' || command==='cancel') {
        if (!confirm(({delete:'Deze vergelijking definitief verwijderen?',restart:'Opnieuw starten en de resultaten van deze vergelijking vervangen?',cancel:'Deze berekening stoppen?'})[command])) return;
      }
      if (command==='delete') await remove(id);
      else {
        const body = {};
        if (['restart','resume'].includes(command)) {
          const {models} = await ctx.api('api/models');
          const missing = models.filter(m=>!m.ready && currentJob.config.models.includes(m.size));
          if (missing.length) {
            if (!confirm('Ontbrekende modellen opnieuw downloaden? '+missing.map(m=>name(m.size)+' '+ctx.storageBytes(m.download_bytes)).join(', '))) return;
            body.confirmed=true;
          }
        }
        await post(base+'/'+id+'/'+command,body);
      }
      await jobs();
    } catch(e) { message(e.message); }
  }
  let currentJob;
  async function start() {
    if ($('bench-start').disabled) return;
    starting=true;
    allowStart();
    message();
    try {
      const job = await post(base,{...prepared.config,confirmed:$('bench-license').checked});
      $('compare-setup').open=false;
      $('bench-license').checked=false;
      await jobs(job.id);
    } catch(e) { message(e.message); }
    finally { starting=false; allowStart(); }
  }
  async function jobs(selected=$('bench-jobs').value) {
    const token=++refreshToken;
    clearTimeout(timer);
    try {
      const data=await ctx.api(base);
      if (token!==refreshToken) return;
      busy=!!data.current;
      allowStart();
      const j=currentJob=data.jobs.find(j=>j.id===selected)||data.current||data.jobs[0];
      $('bench-library').hidden=!j;
      if (!j) { $('bench-result').hidden=true; lastKey=null; ++resultToken; return; }
      options('bench-jobs',data.jobs.map(j=>j.id),id=>title(data.jobs.find(j=>j.id===id)),j.id);
      const progress=Object.assign(el('progress'),{max:j.total||1,value:j.done});
      $('bench-progress').replaceChildren(progress,el('p',[states[j.state],j.done+' van '+j.total,j.stage,j.message,
        j.skipped && j.skipped+' overgeslagen',j.errors && j.errors+' mislukt'].filter(Boolean).join(' · ')));
      const actions=$('bench-actions');
      actions.replaceChildren();
      const add=(text,cmd)=>actions.append(button(text,()=>action(cmd,j.id)));
      if (working(j)) add('Pauzeren','pause');
      if (!busy && j.state==='paused') add('Hervatten','resume');
      if (working(j)||j.state==='paused') add('Stoppen','cancel');
      if (!working(j)) {
        if (!busy) add('Opnieuw starten','restart');
        for (const type of ['csv','json']) actions.append(Object.assign(el('a','Download '+type.toUpperCase()),{href:base+'/'+j.id+'/'+type,download:''}));
        add('Verwijderen','delete');
      }
      const key=[j.id,j.state,j.done,j.updated_at].join(':');
      if (key!==lastKey) {
        ++resultToken;
        $('bench-result').hidden=true;
        if (!working(j) && j.done) await details(j.id);
        if (token===refreshToken) lastKey=key;
      }
    } catch(e) { if (token===refreshToken) message(e.message); }
    finally {
      if (token===refreshToken && visible && comparing && busy && !document.hidden) timer=setTimeout(()=>jobs(),3500);
    }
  }

  async function details(id,issue) {
    const token=++resultToken;
    const job=await ctx.api(base+'/'+id+(issue?'?issue='+encodeURIComponent(issue):''));
    if (token!==resultToken) return;
    result=job.results;
    const {groups,skipped}=result;
    const notes=el('details');
    notes.append(el('summary',skipped.length+' overgeslagen of mislukte berekeningen'));
    for (const r of skipped) notes.append(el('p',date(r.issue)+' · '+name(r.model)+' · '+r.message));
    $('bench-progress').querySelector('details')?.remove();
    if (skipped.length) $('bench-progress').append(notes);
    if (!groups.length) {
      $('bench-progress').append(el('p','Geen gemeenschappelijke kwartieren om te beoordelen.'));
      return;
    }
    $('bench-result').hidden=false;
    const labels={timestral:'Alleen Timestral',epex:'Met bewaarde Epex',archive:'Met Epex achteraf'};
    $('bench-groups').replaceChildren(...groups.map(g=>button(labels[g.kind],()=>select(g))));
    $('bench-groups').hidden=groups.length<2;
    select((issue && groups.find(g=>g.kind===group?.kind)) || groups.find(g=>g.kind==='epex') || groups.find(g=>g.kind==='archive') || groups[0]);
  }
  function select(g) {
    group=g;
    Array.from($('bench-groups').children).forEach((b,i)=>b.setAttribute('aria-pressed',String(result.groups[i]===g)));
    $('bench-info').textContent = (g.issues.length===1?'1 ochtend':g.issues.length+' ochtenden')+' · '+fmt(g.targets)+' unieke kwartieren · '+fmt(g.scores[0].n)+' gelijke meetpunten per model. '+
      (g.kind==='archive'?'Epex is achteraf berekend met archiefweer. Deze uitkomst staat apart van de bewaarde voorspellingen. ':'')+
      (g.models.length===1?'Voor deze groep is geen tweede model beschikbaar.':'');
    const best=(label,key,format)=>{
      const scores=g.scores;
      if (scores.length<2 || scores.some(r=>r[key]==null)) return [label,'—','Onvoldoende metingen'];
      const low=Math.min(...scores.map(s=>s[key]));
      const winners=scores.filter(s=>s[key]===low);
      return [label,winners.length===1?name(winners[0].model):'Gedeelde plaats',format(low)];
    };
    tiles('bench-tiles',[best('Kleinste afwijking','mae',n=>price(n,result.unit)),
      best('Snelste berekening','seconds',n=>fmt(n)+' s gemiddeld'),best('Minste piekgeheugen','memory',n=>fmt(n)+' MiB')]);
    options('bench-issue',g.issues,v=>ctx.humanTime(v,true),g.issue);
    const dates=[...new Set(g.series.map(r=>iso(r.start)))];
    options('bench-date',dates,date,$('bench-date').value);
    scores();
    chart();
  }
  function scores() {
    const key=$('bench-order').value;
    const rows=[...group.scores].sort((a,b)=>(a[key]??Infinity)-(b[key]??Infinity));
    const format=v=>price(v,result.unit);
    table('bench-table',['Model','Afwijking','0–24 uur','24–48 uur','Meerprijs 2 uur','Tijd (s)','Piek (MiB)',''],rows.map(r=>[
      name(r.model),format(r.mae),format(r.horizons[0]),format(r.horizons[1]),format(r.block),fmt(r.seconds),fmt(r.memory),
      button('Instellen',()=>ctx.openSettings(['epex','archive'].includes(r.model)?{method:'epex'}:{method:'timestral',model:r.model}))
    ]));
    table('bench-tech',['Model','CPU (s)','Tijdmetingen','Volledige dagvensters','Buiten vergelijking','Versie','Herkomst'],
      rows.map(r=>[name(r.model),fmt(r.cpu),r.measured,r.block_count,r.excluded,r.versions.join(', '),r.origins.join(', ')]));
    $('bench-tech').prepend(el('p','Tijd en CPU zijn gemiddelden van gemeten berekeningen. Voor hergebruikte resultaten kan een meting ontbreken.'));
  }
  function chart() {
    const view=$('bench-view').value, g=group, u=result.unit;
    $('bench-pickers').hidden=view!=='prices';
    $('bench-matrix').hidden=view!=='horizon';
    if (view==='prices') {
      graph('bench-line',g.series.filter(r=>iso(r.start)===$('bench-date').value),['actual',...g.models],u);
    } else if (view==='daily') graph('bench-line',g.daily,g.models,u,view);
    else {
      const rows=g.scores[0].horizons.map((_,i)=>({label:i*24+'–'+(i+1)*24+' uur',
        predictions:Object.fromEntries(g.scores.map(s=>[s.model,s.horizons[i]]))})).filter(r=>Object.values(r.predictions).some(Number.isFinite));
      graph('bench-line',rows,g.models,u,view);
      table('bench-matrix',['Vooruit',...g.models.map(name)],rows.map(r=>{
        const values=Object.values(r.predictions), low=Math.min(...values.filter(Number.isFinite));
        return [r.label,...g.models.map(m=>el(r.predictions[m]===low?'strong':'span',price(r.predictions[m],u)))];
      }));
    }
  }
  async function refresh() {
    if (!visible || document.hidden) return;
    if (comparing) await jobs();
    else await reviewData();
  }
  function show(active) {
    visible=active;
    clearTimeout(timer);
    if (!active) return;
    $('review-tab').setAttribute('aria-pressed',String(!comparing));
    $('models-tab').setAttribute('aria-pressed',String(comparing));
    $('review-pane').hidden=comparing;
    $('models-pane').hidden=!comparing;
    if (comparing) choices().catch(e=>message(e.message));
    refresh();
  }
  function init(context) {
    ctx=context;
    $('review-tab').onclick=()=>{comparing=false;show(true);};
    $('models-tab').onclick=()=>{comparing=true;show(true);};
    $('review-reload').onclick=()=>reviewData(true);
    $('review-settings').onclick=()=>ctx.openSettings({section:'forecast'});
    $('review-days').onchange=$('review-hours').onchange=()=>reviewData(true);
    $('review-date').onchange=day;
    for (const dir of ['prev','next']) $('day-'+dir).onclick=()=>{
      $('review-date').selectedIndex+=dir==='prev'?-1:1;
      day();
    };
    $('compare-setup').onchange=e=>e.target.id==='bench-license'?allowStart():preview();
    $('bench-start').onclick=start;
    $('bench-jobs').onchange=()=>jobs();
    $('bench-order').onchange=scores;
    $('bench-view').onchange=$('bench-date').onchange=chart;
    $('bench-issue').onchange=()=>details($('bench-jobs').value,$('bench-issue').value).catch(e=>message(e.message));
  }
  window.priceAnalysis={init,show,refresh,list,remove};
})();
