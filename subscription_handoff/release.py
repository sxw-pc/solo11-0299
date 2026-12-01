"""Persist physical lot releases against the work order sent by the broker.

A release is a real decision made from a consumed reference standard and an
actual bench reading.  Nothing here trusts a caller-supplied "observed"
number: the slip is derived from the persisted reference and specimen
readings of the bench, and is bound to the round that consumed the socket.

The desk only knows candidate dial settings, never the actual one.  A lot is
releasable only when *every* candidate setting compatible with the measured
reference converts the specimen into the order tolerance.  When the compatible
settings disagree, the slip carries the admissible value range of the batch
instead of a single fabricated reading.

A forecast never releases; it only reports, per possible feedback and per lot,
whether every compatible candidate setting would accept the specimen.
"""

import json
import sqlite3
from contextlib import closing

from .engine import encode, integer, require, text
from .instrument import convert, lot_spec, number
from .wire import unpack


def _parse_order(dispatch):
    order = dispatch['payload']
    return {'lot': text(order['lot']), 'raw': integer(order['raw']),
            'minimum': integer(order['minimum']),
            'maximum': integer(order['maximum'], integer(order['minimum']))}


class ReleaseDesk:
    def __init__(self, path):
        self.path = path
        with closing(sqlite3.connect(path)) as db, db:
            db.execute("""
                CREATE TABLE IF NOT EXISTS releases (
                    lot TEXT PRIMARY KEY, body TEXT NOT NULL, attempt TEXT NOT NULL,
                    record_hash TEXT NOT NULL, round INTEGER NOT NULL, reference TEXT NOT NULL,
                    reference_raw INTEGER NOT NULL, reference_physical INTEGER NOT NULL,
                    specimen TEXT NOT NULL, specimen_raw INTEGER NOT NULL
                );
            """)
            columns = [row[1] for row in db.execute('PRAGMA table_info(releases)')]
            if 'round' not in columns:
                # A legacy slip has no evidence binding; keep it readable, but
                # it can never satisfy a new release.
                for column, decl in (('attempt', 'TEXT'), ('record_hash', 'TEXT'), ('round', 'INTEGER'),
                                     ('reference', 'TEXT'), ('reference_raw', 'INTEGER'),
                                     ('reference_physical', 'INTEGER'), ('specimen', 'TEXT'),
                                     ('specimen_raw', 'INTEGER')):
                    db.execute(f'ALTER TABLE releases ADD COLUMN {column} {decl}')
            db.execute("""
                CREATE TABLE IF NOT EXISTS forecasts (
                    attempt TEXT NOT NULL, reference INTEGER NOT NULL, body TEXT NOT NULL,
                    PRIMARY KEY(attempt, reference)
                );
            """)

    # -- evidence shared by forecast and release -------------------------

    def _compatible(self, instrument, evidence):
        """Candidate dial settings that explain the measured reference."""
        settings = instrument.compatible(evidence['raw'], evidence['physical'])
        require(bool(settings), 'no_compatible_parameters',
                reference=evidence['name'], physical=evidence['physical'], raw=evidence['raw'])
        return settings

    def _check(self, instrument, reference, specimen):
        reference, specimen = text(reference), text(specimen)
        evidence = instrument.inspect(reference)
        sample = instrument.inspect(specimen)
        require(evidence['kind'] == 'reference', 'reference_required', reference=reference)
        require(evidence['physical'] is not None, 'reference_physical_unknown', reference=reference)
        require(sample['kind'] == 'specimen', 'specimen_required', specimen=specimen)
        current = instrument.current()
        require(evidence['revision'] == current['revision'], 'reference_not_from_current_round',
                reference_round=evidence['revision'], round=current['revision'])
        socket = instrument.current_reference()
        require(socket is not None and socket['name'] == reference,
                'reference_socket_spent', reference=reference)
        require(sample['revision'] == current['revision'], 'specimen_not_from_current_round',
                specimen_round=sample['revision'], round=current['revision'])
        return evidence, sample

    def _assess(self, instrument, evidence, sample, order):
        require(sample['raw'] == order['raw'], 'specimen_reading_mismatch',
                measured=sample['raw'], order=order['raw'])
        settings = self._compatible(instrument, evidence)
        values = [convert(sample['raw'], setting['gain'], setting['zero']) for setting in settings]
        checks = [{'gain': setting['gain'], 'zero': setting['zero'], 'value': number(value)}
                  for setting, value in zip(settings, values)]
        require(all(order['minimum'] <= value <= order['maximum'] for value in values),
                'lot_out_of_tolerance', lot=order['lot'],
                values=sorted({number(value) for value in values}), possible=checks)
        return checks, sorted(values)

    # -- forecast: neither socket nor slip --------------------------------

    def preview(self, instrument, packet, reference, specimens):
        """Pure forecast; writes nothing and cannot release a lot."""
        order = _parse_order(unpack(packet)['dispatch'])
        lots = [lot_spec(specimen) for specimen in specimens]
        feedback = instrument.preview(integer(reference), lots)
        return {'reference': integer(reference), 'lot': order['lot'], 'feedback': feedback,
                'parameters': {'gains': list(instrument.gains), 'zeros': list(instrument.zeros)},
                'released': False}

    def forecast(self, instrument, packet, reference, specimens):
        """Persist the previewed possibilities, still without releasing anything."""
        body = self.preview(instrument, packet, reference, specimens)
        with closing(sqlite3.connect(self.path, isolation_level=None)) as db:
            db.execute('BEGIN IMMEDIATE')
            with db:
                attempt = unpack(packet)['dispatch']['attempt']
                prior = db.execute('SELECT body FROM forecasts WHERE attempt=? AND reference=?',
                                   (attempt, body['reference'])).fetchone()
                require(prior is None or json.loads(prior[0]) == body, 'forecast_conflict')
                if prior is None:
                    db.execute('INSERT INTO forecasts VALUES (?,?,?)', (attempt, body['reference'], encode(body)))
        return body

    def forecasts(self, attempt, reference):
        with closing(sqlite3.connect(self.path)) as db:
            row = db.execute('SELECT body FROM forecasts WHERE attempt=? AND reference=?',
                             (text(attempt), integer(reference))).fetchone()
        return None if row is None else json.loads(row[0])

    # -- real release ----------------------------------------------------

    def release(self, instrument, packet, reference, specimen, *, feedback=None):
        """Issue a real release from the consumed reference and measured specimen."""
        evidence, sample = self._check(instrument, reference, specimen)
        dispatch = unpack(packet)['dispatch']
        order = _parse_order(dispatch)
        checks, values = self._assess(instrument, evidence, sample, order)
        if feedback is not None:
            # The slip must match the feedback the chosen standard actually
            # produced, as recorded on the bench, not a rehearsed possibility.
            require(integer(feedback) == evidence['raw'], 'forecast_feedback_mismatch',
                    forecast=integer(feedback), measured=evidence['raw'])
        result = {'lot': order['lot'], 'status': 'released',
                  'specimen_raw': sample['raw'], 'range': [number(min(values)), number(max(values))],
                  'reference_reading': evidence['raw'], 'reference_physical': evidence['physical'],
                  'round': evidence['revision'], 'attempt': dispatch['attempt'],
                  'record_hash': dispatch['record_hash'],
                  'parameters': [{'gain': check['gain'], 'zero': check['zero']} for check in checks],
                  'values': [number(value) for value in values],
                  'order': {'minimum': order['minimum'], 'maximum': order['maximum'],
                            'specimen_raw': order['raw']},
                  'checks': checks}
        with closing(sqlite3.connect(self.path, isolation_level=None)) as db:
            db.execute('BEGIN IMMEDIATE')
            with db:
                previous = db.execute('SELECT * FROM releases WHERE lot=?', (order['lot'],)).fetchone()
                if previous is not None:
                    require(previous['attempt'] == dispatch['attempt'],
                            'lot_already_released', lot=order['lot'], released_attempt=previous['attempt'])
                    require(previous['reference'] == evidence['name'] and
                            previous['specimen'] == sample['name'] and
                            previous['reference_raw'] == evidence['raw'] and
                            previous['specimen_raw'] == sample['raw'],
                            'release_evidence_conflict', lot=order['lot'])
                    return json.loads(previous['body'])
                db.execute('INSERT INTO releases VALUES (?,?,?,?,?,?,?,?,?,?)',
                           (order['lot'], encode(result), dispatch['attempt'], dispatch['record_hash'],
                            evidence['revision'], evidence['name'], evidence['raw'], evidence['physical'],
                            sample['name'], sample['raw']))
        return result

    def released(self, lot):
        with closing(sqlite3.connect(self.path)) as db:
            row = db.execute('SELECT body FROM releases WHERE lot=?', (text(lot),)).fetchone()
        return None if row is None else json.loads(row[0])
