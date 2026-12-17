"""Storage accounting, explicit maintenance and privacy-filtered research exports."""
from __future__ import annotations

from contextlib import closing
from datetime import datetime, timedelta, timezone
import hashlib
import json
import math
from pathlib import Path
import re
import shutil
import tempfile
import uuid
import zipfile
from zoneinfo import ZoneInfo

from .local_runtime import BUSY
from . import model_comparisons
from .storage import COMPACT_VERSION, decode_snapshot_payload, price_archive_key, utc_iso
from .timestral_models import MODELS

TABLE_DATES = {'quarter_prices': 'end_utc', 'quarter_price_revisions': 'end_utc',
               'hourly_history': 'end_utc', 'forecast_runs': 'issued_at', 'input_snapshots': 'issued_at'}


def days_value(value, minimum=1):
    if type(value) is not int or not minimum <= value <= 3650:
        raise ValueError(f'Kies een geheel aantal dagen van {minimum} t/m 3650')
    return value


def file_bytes(path):
    if path.is_symlink(): return 0
    if path.is_file(): return path.stat().st_size
    if not path.is_dir(): return 0
    total = 0
    for child in path.iterdir():
        try: total += file_bytes(child)
        except FileNotFoundError: pass  # concurrent cache/download rename
    return total


def storage_status(service, days=90, *, during_cleanup=False):
    days_value(days, 7)
    root = service.store.data_dir
    groups = {'database_bytes': 0, 'timestral_bytes': 0, 'epex_cache_bytes': 0, 'comparison_bytes': 0, 'other_bytes': 0}
    for child in root.iterdir():
        if child.name.startswith('stroomvoorspeller.sqlite3'):
            groups['database_bytes'] += file_bytes(child)
        elif child.name == model_comparisons.DATABASE or child.name.startswith(model_comparisons.DATABASE + '-'):
            groups['comparison_bytes'] += file_bytes(child)
        elif child.name == 'models' and not child.is_symlink():
            for model in child.iterdir():
                key = ('timestral_bytes' if model.name in {s['folder'] for s in MODELS.values()} else
                       'epex_cache_bytes' if model.name == 'epex' else 'other_bytes')
                groups[key] += file_bytes(model)
        else: groups['other_bytes'] += file_bytes(child)
    if service.store.path.parent != root:
        groups['database_bytes'] += sum(file_bytes(p) for p in service.store.path.parent.glob(service.store.path.name + '*'))
    pending_models = model_comparisons.protected_models(service)
    comparisons = model_comparisons.storage_summary(service)
    selected = service.get_settings().get('timestral_model')
    model_root = root / 'models'
    models = [{'size': size, 'bytes': file_bytes(model_root / spec['folder']) if not model_root.is_symlink() else 0,
               'selected': size == selected, 'in_use': size in pending_models}
              for size, spec in MODELS.items()]
    cutoff = utc_iso(service.clock() - timedelta(days=days))
    with closing(service.store._connect()) as db:
        counts = {table: db.execute(f'SELECT COUNT(*) FROM {table}').fetchone()[0] for table in TABLE_DATES}
        points_table = ('forecast_point_values' if db.execute('PRAGMA user_version').fetchone()[0] >= COMPACT_VERSION
                        else 'forecast_points')
        counts['forecast_points'] = db.execute(f'SELECT COUNT(*) FROM {points_table}').fetchone()[0]
        archive = dict(db.execute("SELECT min(start_utc) AS oldest, max(start_utc) AS newest FROM quarter_prices").fetchone())
        amsterdam = ZoneInfo('Europe/Amsterdam')
        archive['price_days'] = len({datetime.fromisoformat(stamp).astimezone(amsterdam).date()
                                     for stamp, in db.execute('SELECT DISTINCT start_utc FROM quarter_prices')})
        removable = {table: db.execute(f'SELECT COUNT(*) FROM {table} WHERE {column}<?', (cutoff,)).fetchone()[0]
                     for table, column in TABLE_DATES.items()}
        research = [dict(row) for row in db.execute("""
            SELECT source, count(*) AS snapshots, max(issued_at) AS last_seen FROM input_snapshots
            WHERE (source GLOB 'energy_charts_nl_forecast:*' OR source IN ('ned_residual_load','weather_by_location')) AND error IS NULL
            GROUP BY source ORDER BY source
        """)]
        if any(row['source'].startswith('energy_charts_nl_forecast:') for row in research):
            from .research_data import timely_coverage
            timely_coverage(service, db, research)
    blocked = comparisons['active'] or (not during_cleanup and (
        service._export_lock.locked() or BUSY.locked() or service._history_job.get('state') == 'running'
        or service._download_job.get('state') == 'running'))
    return {**groups, 'total_bytes': sum(groups.values()), 'free_bytes': shutil.disk_usage(root).free,
            'database_free_bytes': shutil.disk_usage(service.store.path.parent).free,
            'separate_database_filesystem': service.store.path.parent.stat().st_dev != root.stat().st_dev,
            'counts': counts, 'archive': archive, 'models': models, 'comparisons': comparisons, 'maintenance_blocked': blocked,
            'research': research, 'removable': removable, 'days': days, 'cutoff_utc': cutoff,
            'measured_at': utc_iso(service.clock()),
            'note': 'Bestandsgroottes van appdata en externe database/WAL; exclusief app-image en backups. Vrije ruimte geldt voor de appdatamap.'}


def cleanup(service, body):
    if body.get('confirmed') is not True:
        raise ValueError('Bevestig het verwijderen van de gekozen gegevens')
    action = body.get('action')
    if action not in {'history', 'epex_cache', 'unused_models', 'timestral_model'}:
        raise ValueError('Onbekende opruimactie')
    model = body.get('model')
    if action == 'timestral_model' and (not isinstance(model, str) or model not in MODELS):
        raise ValueError('Kies een geldige Timestral-modelgrootte')
    days = days_value(body.get('days', 90), 7)
    if not service._lock.acquire(blocking=False):
        raise ValueError('Een berekening is bezig; probeer opruimen later opnieuw')
    acquired = False
    history_locked = download_locked = export_locked = False
    try:
        export_locked = service._export_lock.acquire(blocking=False)
        if not export_locked:
            raise ValueError('Een export is bezig; probeer opruimen later opnieuw')
        history_locked = service._history_job_lock.acquire(blocking=False)
        download_locked = service._download_lock.acquire(blocking=False)
        if not history_locked or not download_locked:
            raise ValueError("Een achtergrondtaak start; probeer later opnieuw")
        if service._history_job.get('state') == 'running' or service._download_job.get('state') == 'running':
            raise ValueError('Een historische test of modeldownload is bezig; probeer later opnieuw')
        acquired = BUSY.acquire(blocking=False)
        if not acquired: raise ValueError('Een lokale ML-berekening is bezig; probeer later opnieuw')
        if model_comparisons.storage_summary(service)['active']:
            raise ValueError('Pauzeer eerst de lopende modelvergelijking')
        removed, compacted = {}, True
        if action == 'history':
            cutoff = utc_iso(service.clock() - timedelta(days=days))
            with service.store._lock, closing(service.store._connect()) as db:
                with db:
                    db.execute("DELETE FROM forecast_quality")
                    for table, column in TABLE_DATES.items():
                        removed[table] = db.execute(f'DELETE FROM {table} WHERE {column}<?', (cutoff,)).rowcount
                # SQLite DELETE frees pages internally; VACUUM also returns them to disk.
                try:
                    db.execute('PRAGMA wal_checkpoint(TRUNCATE)')
                    db.execute('VACUUM')
                    db.execute('PRAGMA wal_checkpoint(TRUNCATE)')
                except Exception:
                    compacted = False  # committed deletions still succeeded
        else:
            models = service.store.data_dir / 'models'
            if models.is_symlink(): raise ValueError('Modelmap is een symbolische link; automatisch opruimen geweigerd')
            selected = service.get_settings()['timestral_model']
            protected = model_comparisons.protected_models(service) | {selected}
            if action == 'timestral_model' and model in protected:
                raise ValueError('Het gekozen model of een model van een bewaarde taak kan niet worden verwijderd')
            targets = (['epex'] if action == 'epex_cache' else [MODELS[model]['folder']] if action == 'timestral_model'
                       else [spec['folder'] for size, spec in MODELS.items() if size not in protected])
            for name in targets:
                path = models / name
                if path.is_symlink(): raise ValueError('Modelmap is een symbolische link; automatisch opruimen geweigerd')
            for name in targets:
                path = models / name
                if path.is_dir():
                    removed[name] = file_bytes(path)
                    shutil.rmtree(path)
        service._analysis_cache = None
        service._maturity_cache.clear()
        return {'ok': True, 'action': action, 'removed': removed, 'compacted': compacted,
                'message': 'Opruimen voltooid.' if compacted else 'Gegevens verwijderd; database kon nog niet worden verkleind. Probeer later opnieuw.',
                'storage': storage_status(service, days, during_cleanup=True)}
    finally:
        if export_locked: service._export_lock.release()
        if acquired: BUSY.release()
        if download_locked: service._download_lock.release()
        if history_locked: service._history_job_lock.release()
        service._lock.release()


def export_status(service):
    return dict(getattr(service, '_export_progress', {'state': 'idle'}))


class _Download:
    """Keep the export/maintenance lock until the prepared file is closed."""

    def __init__(self, service, output):
        self.service = service
        self.output = output

    def __getattr__(self, name):
        return getattr(self.output, name)

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()

    def close(self):
        if self.output.closed:
            return
        try:
            self.output.close()
        finally:
            status = export_status(self.service)
            if status['state'] == 'ready':
                self.service._export_progress = {**status, 'state': 'done'}
            self.service._export_lock.release()


def export_archive(service, days=30):
    """Consistent SQLite read snapshot, streamed JSONL into a temporary ZIP file.

    Returns an open temporary file. No raw DB, settings dump, errors, paths,
    coordinates, HA responses or compressed raw input histories are copied.
    """
    if days is not None:
        days_value(days)
    if not service._export_lock.acquire(blocking=False):
        raise ValueError('Er loopt al een export of onderhoudstaak')
    output = None
    try:
        service._export_progress = {'state': 'preparing', 'message': 'ZIP-bestand samenstellen…'}
        output = tempfile.TemporaryFile()
        now = service.clock()
        until = utc_iso(now)
        cutoff = utc_iso(now - timedelta(days=days)) if days is not None else ''
        price_cutoff = utc_iso(now - timedelta(days=days + 90)) if days is not None else ''
        salt = uuid.uuid4().hex
        def alias(value):
            return 'series-' + hashlib.sha256((salt + str(value)).encode()).hexdigest()[:16]
        counts = {}
        def numeric(value):
            return value if type(value) in (int, float) and math.isfinite(value) else None
        def experiment_inputs(inputs):
            fields = {}
            if isinstance(inputs.get('usage'), dict):
                fields['usage'] = {key: numeric(inputs['usage'].get(key))
                                   for key in ('elapsed_s', 'cpu_s', 'peak_mib')}
            if inputs.get('timestral_variant') in ('improved', 'original'):
                fields['timestral_variant'] = inputs['timestral_variant']
            days = inputs.get('timestral_context_days')
            if type(days) is int and 1 <= days <= 90:
                fields['timestral_context_days'] = days
            if type(inputs.get('timestral_calendar')) is bool:
                fields['timestral_calendar'] = inputs['timestral_calendar']
            evidence = inputs.get('epex_evidence')
            if not isinstance(evidence, dict) or evidence.get('format') != 'epex-f64-le-v1':
                return fields
            summary = {'format': evidence['format']}
            for key in ('training_from', 'training_to', 'weather_observed', 'weather_run'):
                if evidence.get(key):
                    try:
                        summary[key] = utc_iso(evidence[key])
                    except (ValueError, TypeError):
                        pass
            contributions = evidence.get('contribution_summary')
            if isinstance(contributions, dict) and isinstance(contributions.get('mean_absolute'), dict):
                values = contributions['mean_absolute']
                summary['contribution_summary'] = {
                    'unit': 'ct/kWh', 'samples': numeric(contributions.get('samples')),
                    'mean_absolute': {key: numeric(values[key])
                                      for key in ('wind', 'temp', 'irradiance', 'pressure', 'humidity', 'kalender')
                                      if key in values}}
            return {**fields, 'epex_evidence': summary}

        def weather(value):
            if not isinstance(value, dict): return {}
            hourly = value.get('hourly', {})
            if not isinstance(hourly, dict): return {}
            result = {}
            for stamp, row in hourly.items():
                if not isinstance(row, dict): continue
                try: stamp = utc_iso(stamp)
                except (ValueError, TypeError): continue
                result[stamp] = {key: numeric(row[key]) for key in ('solar_wm2', 'wind_ms', 'temp_c', 'shortwave_radiation', 'wind_ms_10m') if key in row}
            cleaned = {'hourly': result}
            if type(value.get('regional_snapshot_id')) is int:
                cleaned['regional_snapshot_id'] = value['regional_snapshot_id']
            if value.get('reconstruction') is True: cleaned['reconstruction']=True
            if value.get('archive_kind')=='single_run_gfs': cleaned['archive_kind']='single_run_gfs'
            for field in ('weather_run','issued_for'):
                if value.get(field):
                    try: cleaned[field]=utc_iso(value[field])
                    except (ValueError,TypeError): pass
            if value.get('observed_at'):
                try: cleaned['observed_at'] = utc_iso(value['observed_at'])
                except (ValueError, TypeError): pass
            return cleaned
        with closing(service.store._connect()) as db, zipfile.ZipFile(output, 'w', zipfile.ZIP_DEFLATED, allowZip64=True) as archive:
            db.execute('BEGIN')
            def write_rows(name, rows):
                count = 0
                service._export_progress = {'state': 'preparing', 'message': 'ZIP-bestand samenstellen…', 'file': name}
                with archive.open(name + '.jsonl', 'w', force_zip64=True) as stream:
                    for row in rows:
                        stream.write((json.dumps(row, separators=(',', ':'), allow_nan=False) + '\n').encode())
                        count += 1
                        if count % 5000 == 0:
                            service._export_progress = {'state': 'preparing', 'message': 'ZIP-bestand samenstellen…',
                                                        'file': name, 'processed': count}
                counts[name] = count
            for table in ('quarter_prices', 'quarter_price_revisions', 'hourly_history'):
                def prices(table=table):
                    for row in db.execute(f'SELECT * FROM {table} WHERE end_utc>=? ORDER BY entity_id,start_utc', (price_cutoff,)):
                        result = {key: row[key] for key in ('start_utc', 'end_utc', 'price', 'unit', 'observed_at')}
                        result['series_id'] = alias(row['entity_id'])
                        if 'published_at' in row.keys(): result['published_at'] = row['published_at']
                        if 'quality' in row.keys(): result['quality'] = row['quality']
                        yield result
                write_rows(table, prices())
            def runs():
                for row in db.execute('SELECT * FROM forecast_runs WHERE issued_at>=? AND issued_at<=? ORDER BY issued_at,id', (cutoff, until)):
                    inputs = json.loads(row['inputs_json'])
                    service.store._read_weather(db, row['id'], inputs)
                    yield {'id': row['id'], 'issued_at': row['issued_at'], 'model_version': row['model_version'],
                           'quality': row['quality'], 'method': inputs.get('method', 'local'),
                           'evaluation_mode': inputs.get('evaluation_mode', 'live'),
                           **({'baseline_run_id': inputs['baseline_run_id']} if 'baseline_run_id' in inputs else {}),
                           'test_horizon_hours': inputs.get('test_horizon_hours'),
                           'weather_reconstruction': inputs.get('weather_reconstruction',False), 'weather_region': inputs.get('weather_region'), 'timestral_weather': inputs.get('timestral_weather', False),
                           'unit': inputs.get('tariff_unit'), 'price_field': inputs.get('price_field', 'tax_included'),
                           'series_id': alias(price_archive_key(inputs.get('tariff_entity', ''), inputs.get('price_field', 'tax_included'), inputs.get('tariff_unit'))),
                           'weather_snapshot': weather(inputs.get('weather_snapshot')), 'weather_model': weather(inputs.get('weather_model')),
                           **experiment_inputs(inputs)}
            write_rows('forecast_runs', runs())
            write_rows('forecast_points', (dict(row) for row in db.execute('''SELECT p.run_id,p.start_utc,p.end_utc,p.price,p.lower_price,p.upper_price,p.quality
                FROM forecast_points p JOIN forecast_runs r ON r.id=p.run_id WHERE r.issued_at>=? AND r.issued_at<=? ORDER BY r.issued_at,p.run_id,p.start_utc''', (cutoff, until))))
            def research():
                for row in db.execute("""SELECT issued_at,source,payload_json FROM input_snapshots
                        WHERE issued_at BETWEEN ? AND ? AND error IS NULL AND
                        (source LIKE 'energy_charts_nl_forecast:%' OR source='ned_residual_load')
                        ORDER BY issued_at,id""", (cutoff, until)):
                    payload = decode_snapshot_payload(row['payload_json'])
                    if row['source'] == 'ned_residual_load':
                        yield {'source':row['source'], 'observed_at':row['issued_at'], 'unit':'MW',
                               'forecast_from':payload['forecast_from'], 'components':payload.get('components_mw', {}),
                               'residual_load':payload['hourly']}
                    else:
                        yield {'source':row['source'], 'observed_at':row['issued_at'],
                               **{k:payload.get(k) for k in ('kind','unit','interval_minutes','values',
                                  'forecast_type','provider_generated_at','license')}}
            write_rows('research_forecasts', research())
            def weather_by_location():
                variables = {'shortwave_radiation', 'wind_speed_10m', 'wind_speed_80m', 'wind_speed_100m',
                             'temperature_2m', 'pressure_msl', 'relative_humidity_2m'}
                def at_utc(stamp):
                    timestamp = datetime.fromisoformat(stamp.replace('Z', '+00:00'))
                    return utc_iso(timestamp if timestamp.tzinfo else timestamp.replace(tzinfo=timezone.utc))
                for row in db.execute("""SELECT id,issued_at,payload_json FROM input_snapshots
                        WHERE issued_at BETWEEN ? AND ? AND error IS NULL AND source='weather_by_location'
                        ORDER BY issued_at,id""", (cutoff, until)):
                    record = decode_snapshot_payload(row['payload_json'])
                    hourly = []
                    for index, location in enumerate(record['locations']):
                        hourly.append({
                            'index': index,
                            'time_utc': [at_utc(stamp) for stamp in location['time_utc']],
                            'values': {key: list(map(numeric, values)) for key, values in location['values'].items()
                                       if key in variables},
                            'units': {key: unit for key, unit in location['units'].items() if key in variables},
                        })
                    yield {'id': row['id'], 'observed_at': row['issued_at'], 'profile': record['profile'],
                           'locations': hourly}
            write_rows('weather_by_location', weather_by_location())
            def comparison_rows():
                for job in model_comparisons.status(service)['jobs']:
                    for row in model_comparisons.report_rows(service, job['id']):
                        if not cutoff <= row['issue'] <= until:
                            continue
                        version, origin = row.get('version'), row.get('origin')
                        usage = row.get('usage') or {}
                        yield {'comparison_id': job['id'], 'issue': row['issue'], 'model': row['model'],
                               'state': row['state'], 'unit': job['unit'],
                               'version': version if isinstance(version, str) and re.fullmatch(r'[a-zA-Z0-9._:-]{1,180}', version) else None,
                               'origin': origin if origin in ('saved', 'replay', 'reconstruction') else None,
                               'usage': {key: numeric(usage.get(key)) for key in ('elapsed_s', 'cpu_s', 'peak_mib')},
                               'points': [{key: point.get(key) if key in ('start_utc', 'end_utc') else numeric(point.get(key))
                                           for key in ('start_utc', 'end_utc', 'actual', 'price', 'lower_price', 'upper_price')}
                                          for point in row['points']]}
            write_rows('model_comparisons', comparison_rows())
            # Read settings from the same DB snapshot, strictly allowlisted.
            settings = {row['key']: json.loads(row['value_json']) for row in db.execute('SELECT key,value_json FROM settings')}
            allowed = ('price_source', 'price_choice', 'supplier', 'tariff_unit', 'price_field', 'energy_tax_eur_kwh', 'vat_percent',
                       'supplier_fee_eur_kwh_incl_vat', 'tariff_valid_from', 'tariff_valid_to', 'forecast_methods', 'active_method',
                       'weather_region', 'weather_research_enabled', 'timestral_weather', 'timestral_model',
                       'timestral_variant', 'timestral_calendar', 'timestral_context_days',
                       'epex_training_days', 'epex_tariff_profile', 'epex_multiplier',
                       'epex_offset_eur_kwh', 'history_days', 'calculation_interval_minutes')
            archive.writestr('settings.json', json.dumps({key: settings[key] for key in allowed if key in settings}))
            archive.writestr('README.txt', 'Stroomvoorspeller analyse-export\n\nJSONL: een JSON-record per regel; timestamps zijn UTC.\nKoppel forecast_points.run_id aan forecast_runs.id. Koppel werkelijke prijzen aan forecast_runs.series_id en forecast_points.start_utc. Gebruik quarter_price_revisions met observed_at/published_at voor een as-of reconstructie. Prijswaarden en banden gebruiken de unit van de run/reeks (EUR/kWh of EUR/MWh). Live en historical niet mengen.\nModelinvoerhistorie is niet per run gedupliceerd: prijsdata bevat 90 extra dagen lookback. Volledige reproduceerbaarheid is niet gegarandeerd als brondata eerder is verwijderd. Instellingen zijn de huidige instellingen, geen configuratiehistorie. Geen ruwe database, snapshots, tokens, locatiecoordinaten, modelgewichten of originele entiteitsnamen. De export kan nog persoonlijke patronen bevatten.\nDeze ZIP is tijdelijk lokaal gemaakt en wordt niet automatisch verstuurd.\n')
            archive.writestr('manifest.json', json.dumps({'schema': 'stroomvoorspeller-research-v1', 'created_at': until,
                'forecast_from': cutoff or None, 'prices_from': price_cutoff or None, 'counts': counts,
                'notice': 'Prijsdata bevat 90 extra dagen invoerhistorie. Live en historisch blijven onderscheiden. Reeks-ID’s zijn alleen binnen deze export vergelijkbaar. Geen tokens, locatie, entiteitsnamen, ruwe snapshots of modelgewichten. Prijs- en weerpatronen kunnen nog persoonlijke informatie bevatten. Geen automatische upload.'}))
        size = output.tell()
        output.seek(0)
        service._export_progress = {'state': 'ready', 'bytes': size}
        return _Download(service, output)
    except Exception:
        if output is not None:
            output.close()
        service._export_progress = {'state': 'failed'}
        service._export_lock.release()
        raise
