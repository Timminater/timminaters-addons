"""Compare saved Epex model contributions with matched live Timestral forecasts."""
from __future__ import annotations

import base64
from contextlib import closing
from datetime import datetime, timedelta, timezone
import json
import math
import struct
import zlib

from .quarter_analysis import _actuals, _points, _runs
from .storage import utc_iso

GROUPS = ("wind", "temp", "irradiance", "pressure", "humidity", "kalender")
BASIS = ("Absolute bijdragen aan Epex-marktprijzen op gelijktijdige live-uitgiftes. "
         "De vergelijking toont waar een groep veel invloed had op de voorspelling. "
         "Ze schat geen oorzakelijk effect op de werkelijke prijs.")


def decode_block(section, column_count):
    """Decode at most one UTC day of exact little-endian numeric rows."""
    if not isinstance(section, str) or len(section) > 1024 * 1024 or not 1 <= column_count <= 128:
        raise ValueError("Ongeldig blok modelinvoer")
    inflate = zlib.decompressobj()
    limit = 4 + 96 * (8 + 8 * column_count)
    raw = inflate.decompress(base64.b64decode(section, validate=True), limit + 1)
    if not inflate.eof or inflate.unused_data or len(raw) > limit or len(raw) < 4:
        raise ValueError("Onvolledig blok modelinvoer")
    rows = struct.unpack_from("<I", raw)[0]
    if not 1 <= rows <= 96 or len(raw) != 4 + rows * (8 + 8 * column_count):
        raise ValueError("Onjuiste lengte van modelinvoer")
    index = tuple(value[0] for value in struct.iter_unpack("<q", raw[4:4 + 8 * rows]))
    if any(t % 900 != 0 for t in index) or tuple(sorted(set(index))) != index:
        raise ValueError("Ongeldige kwartiertijden in modelinvoer")
    return index, tuple(struct.iter_unpack("<" + "d" * column_count, raw[4 + 8 * rows:]))


def contribution_rows(sample):
    if not isinstance(sample, dict) or sample.get("format") != "epex-f64-le-v1":
        return
    columns, blocks = sample.get("columns"), sample.get("blocks")
    if (not isinstance(columns, list) or not columns or not all(c in GROUPS for c in columns)
            or len(set(columns)) != len(columns) or not isinstance(blocks, list) or len(blocks) > 8):
        return
    found = {}
    try:
        for block in blocks:
            stamps, values = decode_block(block, len(columns))
            for stamp, row in zip(stamps, values, strict=True):
                if all(math.isfinite(v) for v in row):
                    found[utc_iso(datetime.fromtimestamp(stamp, timezone.utc))] = dict(zip(columns, row, strict=True))
    except (ValueError, OSError, TypeError, OverflowError, zlib.error):
        return
    yield from found.items()


def report(service, days=45):
    if type(days) is not int or not 1 <= days <= 180:
        raise ValueError("Kies 1 t/m 180 dagen voor Epex-kenmerken")
    settings = service.get_settings()
    entity = service._price_identity(settings)
    now = service.clock()
    until, since = utc_iso(now), utc_iso(now - timedelta(days=days))
    result = dict(days=days, issues=0, quarters=0, wins=0, losses=0, ties=0, groups=[], basis=BASIS)
    if not entity:
        return result
    totals = {group: {"win": [0., 0], "lose": [0., 0]} for group in GROUPS}
    quarters = set()
    with closing(service.store._connect()) as db:
        db.row_factory = None
        db.execute("BEGIN")
        epex = _runs(db, entity, settings, since, until, "epex")
        timestral = _runs(db, entity, settings, since, until, "timestral")
        truth = _actuals(db, service._archive_entity(entity, settings), since, until)
        if not truth:
            return result
        last_target = utc_iso(datetime.fromisoformat(max(truth).replace("Z", "+00:00")) + timedelta(seconds=1))
        for issue in sorted(epex.keys() & timestral.keys()):
            raw, = db.execute("""SELECT json_extract(inputs_json,'$.epex_evidence.contribution_samples')
                                   FROM forecast_runs WHERE id=?""", (epex[issue],)).fetchone()
            if not raw:
                continue
            sample = dict(contribution_rows(json.loads(raw)))
            if not sample:
                continue
            left = _points(db, epex[issue], issue, last_target)
            right = _points(db, timestral[issue], issue, last_target)
            matched = False
            for target in sample.keys() & truth.keys() & left.keys() & right.keys():
                end, actual, known, *_ = truth[target]
                if issue >= known or end != left[target][0] or end != right[target][0]:
                    continue
                first, second = abs(left[target][1] - actual), abs(right[target][1] - actual)
                matched = True
                quarters.add(target)
                if math.isclose(first, second, rel_tol=0, abs_tol=1e-12):
                    result["ties"] += 1
                    continue
                winner = first < second
                result["wins" if winner else "losses"] += 1
                for group, value in sample[target].items():
                    aggregate = totals[group]["win" if winner else "lose"]
                    aggregate[0] += abs(value)
                    aggregate[1] += 1
            result["issues"] += int(matched)
    result["quarters"] = len(quarters)
    for group, values in totals.items():
        win_sum, win_n = values["win"]
        lose_sum, lose_n = values["lose"]
        if win_n or lose_n:
            result["groups"].append(dict(group=group, unit="ct/kWh (marktprijs)", n_win=win_n, n_lose=lose_n,
                mean_abs_when_epex_wins=win_sum/win_n if win_n else None,
                mean_abs_when_epex_loses=lose_sum/lose_n if lose_n else None))
    return result
