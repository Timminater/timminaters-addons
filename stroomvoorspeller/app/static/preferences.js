(() => {
  'use strict';
  const $ = id => document.getElementById(id);
  const setText = (id, value) => { $(id).textContent = value; };
  const show = (id, visible) => { $(id).hidden = !visible; };
  const humanTime = value => value ? new Date(value).toLocaleString('nl-NL', { dateStyle: 'medium', timeStyle: 'short' }) : '–';
  const count = value => Number(value || 0).toLocaleString('nl-NL');
  const label = {timestral: 'Timestral', epex: 'EpexPredictor NL'};
  const regions = {local: 'Eigen locatie · 1 locatie', nl: 'Nederland · 4 locaties', europe: 'Nederland en buurlanden · 10 locaties'};
  const sizes = {'5M': 265, '28M': 406, '123M': 1130, '209M': 1792};
  const sections = {prices:'Stroomprijzen', forecast:'Voorspelling', timestral:'Timestral', epex:'EpexPredictor', weather:'Weersverwachting', advanced:'Geavanceerd'};
  const methods = Object.keys(label);
  const researchKeys = {'ned-data-enabled':'ned_data_enabled', 'energy-research-enabled':'energy_research_enabled', 'weather-research-enabled':'weather_research_enabled', 'season-enabled':'season_enabled'};
  const state = {settings: {}, entities: [], methodStatus: {}, section:'prices'};
  let api, onSettingsSaved, toast, openData, checkEpex, repairEpex, loadComparisons, deleteComparison;

  function formatBytes(value) {
    value = Number(value || 0);
    if (value < 1024) return count(value) + ' B';
    const [unit, divisor] = value >= 2 ** 30 ? ['GiB', 2 ** 30] : value >= 2 ** 20 ? ['MiB', 2 ** 20] : ['KiB', 1024];
    return (value / divisor).toLocaleString('nl-NL', {maximumFractionDigits: 1}) + ' ' + unit;
  }

  function settingsError(message = '') {
    setText('settings-error', message);
    show('settings-error', Boolean(message));
  }

  function navigate(section, focus = false) {
    state.section = section in sections && !$('prefs-nav-' + section).hidden ? section : 'forecast';
    for (const key of Object.keys(sections)) {
      show('prefs-' + key, key === state.section);
      const button = $('prefs-nav-' + key);
      if (key === state.section) button.setAttribute('aria-current', 'page');
      else button.removeAttribute('aria-current');
    }
    setText('prefs-nav-summary', sections[state.section]);
    $('prefs-mobile-nav').open = false;
    $('prefs-content').scrollTop = 0;
    if (focus) {
      const title = $('prefs-' + state.section).querySelector('h3');
      title.tabIndex = -1;
      title.focus();
    }
    if (state.section === 'timestral') void loadTimestralStatus();
  }

  function isHomeAssistant() { return $('price-source').value === 'home_assistant'; }
  function hasPrice() { return !isHomeAssistant() || Boolean($('tariff-entity').value); }
  function optionsReady(method) { return hasPrice() && (method !== 'epex' || $('weather-enabled').checked); }

  function statusLine(status, empty) {
    if (!status || (!status.last_success && !status.error)) return empty;
    const good = status.last_success ? 'Laatste succes ' + humanTime(status.last_success) : 'Nog geen succesvolle berekening';
    return status.error ? good + '. ' + status.error : good;
  }

  function updateSourceSettings() {
    const weather = $('weather-enabled').checked;
    show('weather-options', weather);
    show('open-meteo-fields', weather && $('weather-region').value === 'local');
    const original = $('timestral-variant').value === 'original';
    show('timestral-original-options', original || !weather);
    $('timestral-variant').disabled = !weather;
    setText('timestral-variant-summary', original || !weather
      ? 'Gebruikt de oorspronkelijke instellingen onder Geavanceerd.'
      : 'Gebruikt zon, wind, maximaal 28 dagen prijshistorie en weekendinformatie.');
    setText('epex-weather-area', 'Weergebied: ' + regions[$('weather-region').value]);
    const eligible = methods.filter(method => optionsReady(method) && $('method-' + method).checked);
    const active = $('active-method');
    for (const method of methods) {
      const enabled = optionsReady(method);
      const checkbox = $('method-' + method);
      checkbox.disabled = !enabled;
      const available = !hasPrice() ? 'Kies een stroomprijsbron om dit model te gebruiken.'
        : !enabled ? 'EpexPredictor heeft de weersverwachting nodig.'
        : method === 'epex' ? 'Gebruikt de weersverwachting en Nederlandse beursprijzen.'
        : weather ? 'Gebruikt je prijsgeschiedenis en de weersverwachting.' : 'Gebruikt je prijsgeschiedenis.';
      setText(method + '-requirement', available);
      setText(method + '-latest', statusLine(state.methodStatus[method], enabled && checkbox.checked ? 'Wacht op de eerste berekening' : 'Uitgeschakeld'));
      active.querySelector('option[value="' + method + '"]').disabled = !eligible.includes(method);
      show('prefs-nav-' + method, checkbox.checked && enabled);
      $('prefs-forecast').querySelector('[data-settings-section="' + method + '"]').hidden = !(enabled && checkbox.checked);
    }
    if (eligible.length && !eligible.includes(active.value)) active.value = eligible[0];
    active.disabled = eligible.length < 2;
    show('active-method-fields', eligible.length > 1);
    setText('active-method-explanation', eligible.length ? label[active.value] + ' staat op het overzicht.' : 'Het overzicht toont alleen bekende prijzen.');
    setText('epex-availability', statusLine(state.methodStatus.epex, 'Wacht op de eerste berekening'));
    show('settings-diagnostics', eligible.includes('epex'));
    for (const method of methods) $('method-' + method).closest('article').classList.toggle('is-overview', eligible.includes(method) && method === active.value);
    if (methods.includes(state.section) && !eligible.includes(state.section)) navigate('forecast');
  }

  function updatePriceExample(suggestUnit = false) {
    const entity = state.entities.find(item => item.entity_id === $('tariff-entity').value);
    const unit = String(entity?.unit || '').toLowerCase().replace(/\s/g, '').replace('€', 'eur');
    const detected = unit === 'eur/kwh' ? 'EUR/kWh' : unit === 'eur/mwh' ? 'EUR/MWh' : null;
    if (suggestUnit && detected) $('tariff-unit').value = detected;
    $('tariff-unit').disabled = !isHomeAssistant() || Boolean(detected);
    const price = entity?.state !== '' ? Number(entity?.state) : NaN;
    const example = Number.isFinite(price) ? 'Huidige sensorwaarde ' + price.toLocaleString('nl-NL', {maximumFractionDigits:6}) + ' ' + (entity.unit || $('tariff-unit').value) + '. ' : '';
    setText('price-example', example + (detected ? 'Eenheid uit Home Assistant.' : state.entityError ||
      (entity ? 'Deze sensor geeft geen ondersteunde prijseenheid door. Kies die bij de eenheid en belasting.' : 'Kies de sensor die je kwartiertarief levert.')));
  }

  function updatePriceFields() {
    const ha = isHomeAssistant();
    show('ha-tariff-fields', ha);
    show('market-tariff-fields', !ha);
    show('epex-ha-tariff', ha);
    show('all-in-fields', !ha && $('price-choice').value === 'all_in');
    $('tariff-entity').disabled = !ha;
    updatePriceExample(true);
    updateSourceSettings();
  }

  async function loadTariffs() {
    if (state.loadingTariffs) return;
    state.loadingTariffs = true;
    try {
      const result = await api('api/entities');
      state.entities = (result.entities || []).filter(entity => entity.domain === 'sensor' || entity.entity_id.startsWith('sensor.'));
      state.entityError = result.error ? 'Home Assistant is momenteel niet bereikbaar. Je opgeslagen sensor blijft geselecteerd.' : '';
      const select = $('tariff-entity');
      const current = select.value;
      select.replaceChildren(new Option('Kies een kwartiertariefsensor', ''));
      for (const entity of state.entities) {
        select.add(new Option(entity.friendly_name && entity.friendly_name !== entity.entity_id
          ? entity.friendly_name + ' · ' + entity.entity_id : entity.entity_id, entity.entity_id));
      }
      if (current && !Array.from(select.options).some(option => option.value === current)) select.add(new Option(current, current));
      select.value = current;
    } catch (error) {
      state.entityError = error.message;
    } finally {
      state.loadingTariffs = false;
      updatePriceExample(true);
      updateSourceSettings();
    }
  }

  function updateSupplier(apply = false) {
    const key = $('supplier').value;
    const preset = state.settings.supplier_presets?.[key];
    if (apply && key !== 'custom') {
      for (const [id, value] of Object.entries({
        'energy-tax':preset?.energy_tax_eur_kwh, 'vat-percent':preset?.vat_percent, 'supplier-fee':preset?.fee_incl_vat,
        'tariff-valid-from':preset?.valid_from, 'tariff-valid-to':preset?.valid_to,
      })) if (value != null) $(id).value = value;
      $('supplier-fee-confirmed').checked = false;
    }
    if (key === 'custom') $('supplier-override').open = true;
    setText('supplier-preset-help', key === 'custom' ? 'Voer de componenten van je eigen afnamecontract in.'
      : 'Tariefvoorstel' + (preset?.as_of ? ' van ' + preset.as_of : '') + '. Controleer of het past bij je contract. Je kunt de componenten aanpassen.');
  }

  function updateEpexProfile() {
    const profile = state.settings.epex_tariff_profiles?.[$('epex-profile').value];
    show('epex-custom-tariff', !profile);
    setText('epex-profile-help', profile
      ? 'Automatische omrekening voor afname inclusief belasting en btw. Geldig van ' + profile.valid_from + ' t/m ' + profile.valid_to + '.'
      : 'EpexPredictor voorspelt de beursprijs. Controleer hoe die wordt omgerekend naar jouw stroomtarief.');
  }

  function updateTimestralModel() {
    const model = $('timestral-model').value;
    const spec = state.settings.timestral_models?.[model];
    $('timestral-consent').checked = false;
    $('timestral-download-panel').open = false;
    $('timestral-license').href = 'https://huggingface.co/mistralai/Timestral-' + model + '/blob/' + (spec?.revision || 'main') + '/LICENSE';
    setText('timestral-model-help', 'Indicatief geheugen tijdens berekenen: ' + count(sizes[model]) + ' MiB.' +
      (spec?.bytes ? ' Download: ' + formatBytes(spec.bytes) + '.' : ''));
  }

  let modelTimer;
  async function loadTimestralStatus() {
    const model = $('timestral-model').value;
    try {
      const status = await api('api/timestral?model=' + encodeURIComponent(model));
      if ($('timestral-model').value !== model || !$('settings-dialog').open) return;
      clearTimeout(modelTimer);
      const running = status.job?.state === 'running';
      const downloading = running && status.job.size === model;
      const failed = status.job?.state === 'failed' && status.job.size === model;
      const progress = $('timestral-download-progress');
      show('timestral-download-progress', downloading);
      if (downloading && status.download_bytes) {
        progress.max = status.download_bytes;
        progress.value = status.downloaded_bytes || 0;
      } else progress.removeAttribute('value');
      $('timestral-download').disabled = running;
      setText('timestral-download-label', status.ready ? 'Modeldownload controleren of herstellen' : 'Model downloaden');
      setText('timestral-download', running ? 'Download bezig…' : status.ready ? 'Controleer of herstel' : 'Download model');
      setText('timestral-download-status', downloading ? formatBytes(status.downloaded_bytes) + ' van ' + formatBytes(status.download_bytes) + ' gedownload'
        : running ? 'Een ander Timestral-model wordt gedownload.'
        : status.ready ? 'Dit model staat klaar.' : failed ? status.job.message : 'Dit model is nog niet gedownload.');
      if (running) modelTimer = setTimeout(loadTimestralStatus, 1500);
    } catch (error) { setText('timestral-download-status', error.message); }
  }

  async function downloadTimestral() {
    if (!$('timestral-consent').checked) {
      setText('timestral-download-status', 'Bevestig de download bij de modellicentie.');
      $('timestral-consent').focus();
      return;
    }
    $('timestral-download').disabled = true;
    try {
      await api('api/timestral/download', {method:'POST', body:JSON.stringify({confirmed:true, model:$('timestral-model').value})});
      await loadTimestralStatus();
    } catch (error) {
      setText('timestral-download-status', error.message);
      $('timestral-download').disabled = false;
    }
  }

  function fillSettings(s) {
    const defaults = {'price-source':s.price_source || 'home_assistant', 'tariff-unit':s.tariff_unit || 'EUR/kWh',
      'price-field':s.price_field || 'tax_included', 'price-choice':s.price_choice || 'bare', 'supplier':s.supplier || 'custom',
      'energy-tax':s.energy_tax_eur_kwh ?? .09161, 'vat-percent':s.vat_percent ?? 21,
      'supplier-fee':s.supplier_fee_eur_kwh_incl_vat ?? 0, 'tariff-valid-from':s.tariff_valid_from || '',
      'tariff-valid-to':s.tariff_valid_to || '', 'active-method':s.active_method || 'timestral',
      'ml-threads':s.ml_threads ?? 2, 'calculation-interval':s.calculation_interval_minutes ?? 5,
      'epex-training':s.epex_training_days ?? 180, 'epex-profile':s.epex_tariff_profile || 'custom',
      'epex-multiplier':s.epex_multiplier ?? 1, 'epex-offset':s.epex_offset_eur_kwh ?? 0,
      'weather-region':s.weather_region || 'nl', 'timestral-variant':s.timestral_variant || 'improved',
      'timestral-model':s.timestral_model || '28M', 'timestral-context':s.timestral_context_days ?? 28,
      'history-days':s.history_days ?? 90,
      'latitude':s.latitude ?? s.location_suggestion?.latitude ?? '', 'longitude':s.longitude ?? s.location_suggestion?.longitude ?? ''};
    $('supplier').replaceChildren(...Object.entries(s.supplier_presets || {custom:{label:'Eigen tarief'}}).map(([id, preset]) => new Option(preset.label, id)));
    $('epex-profile').replaceChildren(new Option('Eigen tarief / andere leverancier', 'custom'),
      ...Object.entries(s.epex_tariff_profiles || {}).map(([id, profile]) => new Option(profile.label, id)));
    for (const [id, value] of Object.entries(defaults)) $(id).value = value;
    const checkboxes = {'supplier-fee-confirmed':s.supplier_fee_confirmed === true, 'epex-confirmed':s.epex_tariff_confirmed === true,
      'mqtt-enabled':s.mqtt_enabled === true, 'weather-enabled':s.weather_enabled === true, 'timestral-calendar':s.timestral_calendar !== false};
    for (const [id, checked] of Object.entries(checkboxes)) $(id).checked = checked;
    const tariff = $('tariff-entity');
    if (s.tariff_entity && !Array.from(tariff.options).some(option => option.value === s.tariff_entity)) tariff.add(new Option(s.tariff_entity, s.tariff_entity));
    tariff.value = s.tariff_entity || '';
    for (const method of methods) $('method-' + method).checked = s.forecast_methods?.[method] ?? (method === 'timestral');
    setText('location-source', s.latitude != null && s.longitude != null ? 'Opgeslagen locatie.'
      : s.location_suggestion ? 'Voorstel uit Home Assistant. Wordt gebruikt nadat je opslaat.' : 'Vul de coördinaten in voor weersverwachtingen op één locatie.');
    updatePriceFields();
    updateSupplier();
    updateEpexProfile();
    updateTimestralModel();
  }

  async function openSettings({section, method, model} = {}) {
    if (state.settingsOpening || $('settings-dialog').open) return;
    state.settingsOpening = true;
    $('settings-save').disabled = true;
    settingsError();
    try {
      state.settings = await api('api/settings');
      state.methodStatus = {};
      fillSettings(state.settings);
      if (model && model in sizes) {
        $('timestral-model').value = model;
        updateTimestralModel();
      }
      if (methods.includes(method) && optionsReady(method)) {
        $('method-' + method).checked = true;
        $('active-method').querySelector('option[value="' + method + '"]').disabled = false;
        $('active-method').value = method;
      }
      updateSourceSettings();
      $('settings-dialog').showModal();
      navigate(section || (methods.includes(method) ? (optionsReady(method) ? method : 'forecast') : 'prices'), true);
      $('settings-save').disabled = false;
      if (isHomeAssistant()) void loadTariffs();
      void api('api/status').then(result => {
        if (!$('settings-dialog').open) return;
        state.methodStatus = result.methods || result.method_status || {};
        updateSourceSettings();
      }).catch(() => {});
    } catch (error) {
      if (!$('settings-dialog').open) $('settings-dialog').showModal();
      settingsError('Instellingen konden niet worden geladen. ' + error.message);
    } finally {
      state.settingsOpening = false;
    }
  }

  function weatherOptionChanged() {
    const switchingOffActiveEpex = !$('weather-enabled').checked && $('method-epex').checked && $('active-method').value === 'epex';
    if (switchingOffActiveEpex) {
      const alternative = $('method-timestral').checked && hasPrice() ? 'Timestral' : 'alleen bekende prijzen';
      if (!window.confirm('EpexPredictor heeft weer nodig. Zet de weersverwachting uit en toon ' + alternative + ' op het overzicht?')) {
        $('weather-enabled').checked = true;
      }
    }
    updateSourceSettings();
  }

  function bodyForSettings() {
    const textFields = {'tariff_entity':'tariff-entity', 'price_source':'price-source', 'price_choice':'price-choice', supplier:'supplier',
      tariff_valid_from:'tariff-valid-from', tariff_valid_to:'tariff-valid-to', tariff_unit:'tariff-unit', price_field:'price-field',
      epex_tariff_profile:'epex-profile', weather_region:'weather-region', timestral_variant:'timestral-variant', timestral_model:'timestral-model'};
    const numericFields = {energy_tax_eur_kwh:'energy-tax', vat_percent:'vat-percent', supplier_fee_eur_kwh_incl_vat:'supplier-fee',
      calculation_interval_minutes:'calculation-interval', ml_threads:'ml-threads', epex_training_days:'epex-training',
      epex_multiplier:'epex-multiplier', epex_offset_eur_kwh:'epex-offset', timestral_context_days:'timestral-context', history_days:'history-days'};
    const switches = {supplier_fee_confirmed:'supplier-fee-confirmed', mqtt_enabled:'mqtt-enabled', epex_tariff_confirmed:'epex-confirmed',
      weather_enabled:'weather-enabled', timestral_calendar:'timestral-calendar'};
    const body = {
      ...Object.fromEntries(Object.entries(textFields).map(([key,id]) => [key,$(id).value])),
      ...Object.fromEntries(Object.entries(numericFields).map(([key,id]) => [key,Number($(id).value)])),
      ...Object.fromEntries(Object.entries(switches).map(([key,id]) => [key,$(id).checked])),
      weather_source:'open_meteo', latitude:$('latitude').value === '' ? null : Number($('latitude').value),
      longitude:$('longitude').value === '' ? null : Number($('longitude').value), active_method:$('active-method').value,
      forecast_methods:Object.fromEntries(methods.map(method => [method,$('method-' + method).checked && optionsReady(method)])),
    };
    if (isHomeAssistant()) {
      for (const [key, fallback] of Object.entries({
        price_choice:'bare', supplier:'custom', energy_tax_eur_kwh:.09161, vat_percent:21,
        supplier_fee_eur_kwh_incl_vat:0, tariff_valid_from:'', tariff_valid_to:'',
        supplier_fee_confirmed:false,
      })) body[key] = state.settings[key] ?? fallback;
    }
    if (body.weather_region !== 'local' || !body.weather_enabled) {
      body.latitude = state.settings.latitude ?? null;
      body.longitude = state.settings.longitude ?? null;
    }
    return body;
  }

  function savedInputError(section, message) {
    navigate(section);
    settingsError(message);
  }

  async function saveSettings(event) {
    event.preventDefault();
    settingsError();
    if ($('settings-save').disabled) return;
    const body = bodyForSettings();
    if (!hasPrice()) { savedInputError('prices', 'Kies je Home Assistant-sensor voor kwartierprijzen.'); return; }
    if (body.price_source === 'energy_charts_nl' && body.price_choice === 'all_in' &&
        (!body.tariff_valid_from || !body.tariff_valid_to || body.tariff_valid_to < body.tariff_valid_from || $('supplier-fee').value === '' ||
         (body.supplier === 'tibber' && !body.supplier_fee_confirmed))) {
      $('supplier-override').open = true;
      savedInputError('prices', 'Vul de tariefcomponenten en hun geldigheidsperiode in. Bevestig de vergoeding voor Tibber.');
      return;
    }
    if (body.weather_enabled && body.weather_region === 'local' && (body.latitude === null || body.longitude === null)) {
      savedInputError('weather', 'Vul breedtegraad en lengtegraad in voor één lokale locatie.');
      return;
    }
    if (body.forecast_methods.epex && isHomeAssistant() && body.epex_tariff_profile === 'custom' && !body.epex_tariff_confirmed) {
      savedInputError('epex', 'Bevestig de omrekening van de beursprijs naar je stroomtarief.');
      return;
    }
    for (const input of $('settings-form').querySelectorAll('input[type="number"]')) {
      if (!input.validity.valid && input.value !== '' &&
          !(isHomeAssistant() && input.closest('#market-tariff-fields'))) {
        savedInputError(input.closest('#prefs-content > section').id.replace('prefs-', ''), input.validationMessage);
        input.focus();
        return;
      }
    }
    const button = $('settings-save');
    button.disabled = true;
    button.textContent = 'Opslaan…';
    try {
      state.settings = await api('api/settings', {method:'PUT', body:JSON.stringify(body)});
      $('settings-dialog').close();
      toast('Instellingen opgeslagen.');
      await onSettingsSaved?.();
    } catch (error) {
      settingsError(error.message);
    } finally {
      button.disabled = false;
      button.textContent = 'Opslaan';
    }
  }

  function insertList(id, entries) {
    $(id).replaceChildren(...entries.map(text => {
      const row = document.createElement('li');
      row.textContent = text;
      return row;
    }));
  }

  function showResearch(report, fill = false) {
    state.research = report;
    if (fill) {
      for (const [id, key] of Object.entries(researchKeys)) $(id).checked = Boolean(report[key]);
      $('ned-api-key').value = '';
      $('ned-api-key').placeholder = report.ned_key_configured ? 'Sleutel ingesteld · leeg laten om te behouden' : 'Plak je NED API-sleutel';
      show('ned-data-settings', $('ned-data-enabled').checked);
    }
    const source = report.sources || {};
    const off = 'Verzamelen staat uit';
    const available = 'Nog geen gegevens opgeslagen';
    setText('ned-status', !report.ned_data_enabled ? off : statusLine(source.ned_residual_load, available));
    const metrics = [['load','Vraag'], ['solar','Zon'], ['wind_onshore','Wind op land'], ['wind_offshore','Wind op zee']];
    insertList('energy-research-status', report.energy_research_enabled
      ? metrics.map(([key, name]) => name + ' · ' + statusLine(source['energy_charts_nl_forecast:' + key], available))
      : [off]);
    setText('weather-research-status', !report.weather_research_enabled ? off : statusLine(source.weather_by_location, available));
    setText('season-status', !report.season_enabled ? off : statusLine(source.season || source['research:season'], 'Wacht op de volgende leveringsdag.'));
  }

  async function loadResearch() {
    try {
      const data = await api('api/research-settings');
      showResearch(data, !state.researchDirty);
      $('research-save').disabled = false;
    } catch (error) {
      setText('research-message', error.message);
    }
  }

  async function saveResearch(event) {
    event.preventDefault();
    const body = Object.fromEntries(Object.entries(researchKeys).map(([id,key]) => [key,$(id).checked]));
    const nedKey = $('ned-api-key').value.trim();
    if (body.ned_data_enabled && nedKey) body.ned_api_key = nedKey;
    if (!body.season_enabled && state.research?.season_enabled &&
        !window.confirm('Seizoensvergelijking uitzetten en alle bewaarde dagscores verwijderen?')) return;
    if (body.ned_data_enabled && !nedKey && !state.research?.ned_key_configured) {
      setText('research-message', 'Vul een NED API-sleutel in.');
      $('ned-api-key').focus();
      return;
    }
    $('research-save').disabled = true;
    setText('research-message', 'Opslaan…');
    try {
      const report = await api('api/research-settings', {method:'PUT', body:JSON.stringify(body)});
      state.researchDirty = false;
      showResearch(report, true);
      setText('research-message', 'Verzamelinstellingen opgeslagen.');
    } catch (error) { setText('research-message', error.message); }
    finally { $('research-save').disabled = false; }
  }

  async function testNed() {
    const key = $('ned-api-key').value.trim();
    if (!key && !state.research?.ned_key_configured) {
      setText('ned-test-status','Vul eerst een sleutel in.');
      return;
    }
    $('ned-test').disabled = true;
    setText('ned-test-status', 'Verbinding met NED controleren…');
    try {
      const result = await api('api/research-settings/ned-test', {method:'POST', body:JSON.stringify(key ? {ned_api_key:key} : {})});
      setText('ned-test-status', 'Verbinding gelukt. ' + count(result.hours) + ' uren beschikbaar.');
    } catch (error) { setText('ned-test-status', error.message); }
    finally { $('ned-test').disabled = false; }
  }

  const storageParts = [
    ['database_bytes', 'Database', '#087e69'], ['timestral_bytes', 'Timestral', '#527db1'],
    ['epex_cache_bytes', 'Epex-cache', '#986baf'], ['comparison_bytes', 'Vergelijkingen', '#b96823'],
    ['other_bytes', 'Overig', '#657780'],
  ];

  function metric(name, value) {
    const item = document.createElement('div');
    const title = document.createElement('dt');
    const data = document.createElement('dd');
    title.textContent = name;
    data.textContent = value;
    item.append(title, data);
    return item;
  }

  function maintenanceRow(text, action, callback, blocked) {
    const row = document.createElement('li');
    const description = document.createElement('span');
    const button = document.createElement('button');
    description.textContent = text;
    button.className = 'button button-quiet';
    button.type = 'button';
    button.textContent = action;
    button.disabled = Boolean(blocked);
    button.addEventListener('click', callback);
    row.append(description, button);
    return row;
  }

  function renderStorage(data) {
    state.storage = data;
    setText('storage-summary', formatBytes(data.total_bytes) + ' gebruikt · ' + formatBytes(data.free_bytes) + ' vrij');
    $('storage-bar').replaceChildren();
    $('storage-breakdown').replaceChildren();
    for (const [key, name, color] of storageParts) {
      const bytes = data[key] || 0;
      const segment = document.createElement('span');
      segment.style.background = color;
      segment.style.flexGrow = bytes;
      if (bytes) $('storage-bar').append(segment);
      const legend = document.createElement('li');
      const marker = document.createElement('i');
      marker.style.background = color;
      legend.append(marker, document.createTextNode(name + ' ' + formatBytes(bytes)));
      $('storage-breakdown').append(legend);
    }
    const now = data.archive || {};
    const comparisons = data.comparisons || {};
    $('storage-overview').replaceChildren(
      metric('Oudste prijs', humanTime(now.oldest)), metric('Nieuwste prijs', humanTime(now.newest)),
      metric('Dagen met prijzen', count(now.price_days)), metric('Voorspelruns', count(data.counts?.forecast_runs)),
      metric('Historische vergelijkingen', count(comparisons.jobs)), metric('Vergelijkingsresultaten', count(comparisons.results)),
    );
    if (data.separate_database_filesystem) {
      $('storage-overview').append(metric('Database-schijf vrij', formatBytes(data.database_free_bytes)));
    }
    const models = (data.models || []).filter(model => model.bytes > 0);
    insertList('storage-models', models.length ? models.map(model => 'Timestral ' + model.size + ' · ' + formatBytes(model.bytes) +
      (model.selected ? ' · gekozen model' : model.in_use ? ' · in gebruik' : '')) : ['Geen Timestral-modellen op schijf.']);
    $('maintenance-models').replaceChildren(...models.map(model => maintenanceRow(
      'Timestral ' + model.size + ' · ' + formatBytes(model.bytes) + (model.selected ? ' · gekozen model' : model.in_use ? ' · in gebruik' : ''),
      'Verwijder ' + model.size, () => cleanStorage('timestral_model', model), model.selected || model.in_use || state.cleaning || data.maintenance_blocked,
    )));
    if (!models.length) insertList('maintenance-models', ['Geen modellen om te verwijderen.']);
    $('storage-clean-cache').disabled = !data.epex_cache_bytes || state.cleaning || Boolean(data.maintenance_blocked);
    setText('storage-cache-preview', 'Epex-cache: ' + formatBytes(data.epex_cache_bytes) + '. Epex haalt de brongegevens daarna zo nodig opnieuw op.');
    const c = data.removable || {};
    const summary = count(c.quarter_prices) + ' kwartierprijzen, ' + count(c.quarter_price_revisions) + ' revisies, ' + count(c.hourly_history)
      + ' uurprijzen, ' + count(c.forecast_runs) + ' voorspelruns en ' + count(c.input_snapshots) + ' bronopnamen.';
    state.historyRemoval = summary;
    setText('storage-preview', 'Ouder dan ' + data.days + ' dagen: ' + summary);
    $('storage-clean-history').disabled = state.cleaning || data.maintenance_blocked || !Object.values(c).some(Boolean);
    setText('maintenance-blocked', data.maintenance_blocked ? 'Wacht tot de berekening, vergelijking, download of export klaar is om op te ruimen.' : '');
    show('maintenance-blocked', Boolean(data.maintenance_blocked));
  }

  function loadComparisonsList() {
    if (!loadComparisons || !$('maintenance-details').open) return;
    void loadComparisons().then(entries => {
      if (!entries.length) { insertList('maintenance-comparisons', ['Geen opgeslagen vergelijkingen.']); return; }
      $('maintenance-comparisons').replaceChildren(...entries.map(entry => maintenanceRow(entry.label, 'Resultaat verwijderen', async () => {
        if (!window.confirm('Vergelijkingsresultaat verwijderen? ' + entry.label)) return;
        try {
          await deleteComparison(entry.id);
          setText('storage-message', 'Vergelijkingsresultaat verwijderd.');
          await loadStorage();
        } catch (error) { setText('storage-message', error.message); }
      }, entry.active || state.storage?.comparisons?.active || state.storage?.maintenance_blocked)));
    }).catch(error => insertList('maintenance-comparisons', [error.message]));
  }

  async function loadStorage() {
    if ($('data-panel').hidden) return;
    const days = Number($('storage-days').value);
    const valid = Number.isInteger(days) && days >= 7 && days <= 3650;
    const request = Symbol();
    state.storageRequest = request;
    if (!state.research || !state.researchDirty) void loadResearch();
    try {
      const data = await api('api/storage?days=' + (valid ? days : 90));
      if (state.storageRequest !== request || $('data-panel').hidden) return;
      renderStorage(data);
      if (!valid) {
        $('storage-clean-history').disabled = true;
        setText('storage-preview', 'Kies 7 t/m 3650 hele dagen.');
      }
      loadComparisonsList();
    } catch (error) {
      if (state.storageRequest === request) setText('storage-summary', error.message);
    }
  }

  async function cleanStorage(action, model) {
    const days = Number($('storage-days').value);
    if (state.cleaning) return;
    if (!Number.isInteger(days) || days < 7 || days > 3650) {
      setText('storage-message', 'Kies 7 t/m 3650 hele dagen.');
      return;
    }
    const description = action === 'history' ? 'Definitief verwijderen? ' + state.historyRemoval
      : action === 'epex_cache' ? 'De Epex-cache van ' + formatBytes(state.storage?.epex_cache_bytes) + ' verwijderen? Epex moet de gegevens daarna opnieuw ophalen.'
      : 'Timestral ' + model.size + ' (' + formatBytes(model.bytes) + ') verwijderen? Je kunt het model later opnieuw downloaden.';
    if (!window.confirm(description)) return;
    state.cleaning = true;
    renderStorage(state.storage);
    setText('storage-message', 'Opslag opruimen…');
    try {
      const result = await api('api/storage/cleanup', {method:'POST', body:JSON.stringify({action, days, confirmed:true, ...(model ? {model:model.size} : {})})});
      state.storage = result.storage;
      setText('storage-message', result.message);
      await onSettingsSaved?.();
    } catch (error) { setText('storage-message', error.message); }
    finally { state.cleaning = false; renderStorage(state.storage); }
  }

  function renderExportJob(job) {
    const progress = $('export-progress');
    const active = ['preparing','ready','transferring'].includes(job.state);
    $('export-submit').disabled = active;
    show('export-progress', active);
    if (job.state === 'preparing' && job.total > 0) {
      progress.max = job.total;
      progress.value = job.processed || 0;
    } else progress.removeAttribute('value');
    if (job.state === 'preparing') setText('export-message', (job.message || 'ZIP-bestand samenstellen…') +
      (job.processed ? ' ' + count(job.processed) + ' gegevens verwerkt in dit onderdeel.' : ''));
    if (job.state === 'ready' || job.state === 'transferring') setText('export-message', 'Download gestart · ' + formatBytes(job.bytes));
    if (job.state === 'done') setText('export-message', 'Download voltooid · ' + formatBytes(job.bytes));
    if (job.state === 'failed') setText('export-message', job.message || 'De export kon niet worden voltooid.');
    return active;
  }

  let exportTimer;
  async function pollExport(attempt = 0) {
    try {
      const job = await api('api/export-status');
      if (job.state === 'idle' && attempt < 4) {
        exportTimer = setTimeout(() => pollExport(attempt + 1), 900);
      } else if (renderExportJob(job)) exportTimer = setTimeout(pollExport, 1500);
    } catch (error) {
      renderExportJob({state:'failed', message:error.message});
    }
  }

  function onExport(event) {
    if ($('export-submit').disabled) { event.preventDefault(); return; }
    const period = $('export-period').value;
    const days = $('export-days');
    if (period === 'custom' && (!days.checkValidity() || days.value === '')) {
      event.preventDefault();
      days.reportValidity();
      return;
    }
    // Leave the large file to the browser's download manager instead of buffering it in JavaScript.
    $('export-request-days').value = period === 'custom' ? days.value : period;
    renderExportJob({state:'preparing'});
    clearTimeout(exportTimer);
    exportTimer = setTimeout(pollExport, 900);
  }

  async function runEpexCheck(repair = false) {
    const buttons = ['prefs-epex-check','prefs-epex-repair'].map($);
    buttons.forEach(button => button.disabled = true);
    insertList('prefs-epex-diagnostics', [repair ? 'Berekening starten…' : 'Bronnen controleren…']);
    try {
      if (repair) await repairEpex?.();
      const lines = await checkEpex?.();
      insertList('prefs-epex-diagnostics', lines || ['Geen diagnose beschikbaar.']);
    } catch (error) { insertList('prefs-epex-diagnostics', [error.message]); }
    finally { buttons.forEach(button => button.disabled = false); }
  }

  function init(handlers) {
    ({api,onSettingsSaved,toast,openData,checkEpex,repairEpex,loadComparisons,deleteComparison} = handlers);
    for (const [section, title] of Object.entries(sections)) {
      const button = document.createElement('button');
      button.type = 'button';
      button.className = 'button';
      button.id = 'prefs-nav-' + section;
      button.dataset.settingsSection = section;
      if (methods.includes(section)) button.dataset.modelMenu = '';
      button.textContent = title;
      $('prefs-nav-buttons').append(button);
    }
    $('settings-dialog').addEventListener('click', event => {
      const nav = event.target.closest('[data-settings-section]');
      if (nav) navigate(nav.dataset.settingsSection, true);
    });
    $('settings-dialog').addEventListener('close', () => clearTimeout(modelTimer));
    for (const id of ['settings-close','settings-cancel']) $(id).addEventListener('click', () => $('settings-dialog').close());
    $('settings-form').addEventListener('submit', saveSettings);
    $('price-source').addEventListener('change', () => { updatePriceFields(); if (isHomeAssistant()) void loadTariffs(); });
    $('price-choice').addEventListener('change', updatePriceFields);
    $('tariff-entity').addEventListener('change', () => { updatePriceExample(true); updateSourceSettings(); });
    $('supplier').addEventListener('change', () => updateSupplier(true));
    $('epex-profile').addEventListener('change', () => {
      if ($('epex-profile').value !== 'custom') $('price-field').value = 'tax_included';
      updateEpexProfile();
    });
    for (const id of ['weather-region','method-timestral','method-epex','active-method','timestral-variant']) $(id).addEventListener('change', updateSourceSettings);
    $('weather-enabled').addEventListener('change', weatherOptionChanged);
    $('timestral-model').addEventListener('change', () => { updateTimestralModel(); void loadTimestralStatus(); });
    $('timestral-download').addEventListener('click', downloadTimestral);
    $('prefs-epex-check').addEventListener('click', () => runEpexCheck());
    $('prefs-epex-repair').addEventListener('click', () => runEpexCheck(true));
    $('storage-refresh').addEventListener('click', loadStorage);
    $('storage-days').addEventListener('change', loadStorage);
    $('storage-clean-history').addEventListener('click', () => cleanStorage('history'));
    $('storage-clean-cache').addEventListener('click', () => cleanStorage('epex_cache'));
    $('maintenance-details').addEventListener('toggle', loadComparisonsList);
    $('research-save').disabled = true;
    $('research-form').addEventListener('submit', saveResearch);
    $('research-form').addEventListener('input', () => { state.researchDirty = true; });
    $('ned-data-enabled').addEventListener('change', () => {
      show('ned-data-settings', $('ned-data-enabled').checked);
      if (!$('ned-data-enabled').checked) $('ned-api-key').value = '';
    });
    $('ned-test').addEventListener('click', testNed);
    $('export-period').addEventListener('change', () => {
      show('export-custom', $('export-period').value === 'custom');
      $('export-days').required = $('export-period').value === 'custom';
    });
    $('export-form').addEventListener('submit', onExport);
    document.querySelector('iframe[name="preferences-export"]').addEventListener('load', event => {
      try {
        const payload = JSON.parse(event.target.contentDocument.body.innerText);
        if (payload?.error) { clearTimeout(exportTimer); renderExportJob({state:'failed',message:payload.error}); }
      } catch (_) { /* A successful response is handled by the browser's download manager. */ }
    });
  }

  window.stroomvoorspellerPreferences = {init,openSettings,loadStorage,formatBytes};
})();
