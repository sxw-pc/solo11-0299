"""Measure and persistently record reference and specimen readings from a local bench.

A reading is produced by the simulated dial: ``raw = gain * physical + zero``.
Readings are stamped with the dial revision ("round") that produced them.  A
round owns exactly one reference socket; inserting a reference spends it until
the bench is serviced into a new revision.

The release desk is only told the possible dial parameters, never the actual
one.  ``preview`` therefore enumerates every raw feedback a chosen reference
standard could produce, together with the lots each feedback could prove.
Preview is a pure calculation: it neither spends the socket nor issues a slip.
"""

from fractions import Fraction
import sqlite3
from contextlib import closing

from .engine import integer, require, text

# The release side is given only these parameter candidates.  The simulated
# fixture happens to be gain=1, zero=4, but that is not visible on the desk.
GAINS = (1, 2)
ZEROS = (0, 4)

READING_FIELDS = ('name', 'revision', 'kind', 'raw', 'physical')


def convert(raw, gain, zero):
    """Physical value of a raw reading under one candidate dial setting."""
    return Fraction(integer(raw) - integer(zero), integer(gain, 1))


def number(value):
    """Exact rational as a JSON-safe number for persisted slips."""
    return int(value) if value.denominator == 1 else float(value)


def _range(values):
    return [number(min(values)), number(max(values))]


def lot_spec(specimen):
    """Validate one specimen/order entry used by preview and release."""
    return {'lot': text(specimen['lot']), 'raw': integer(specimen['raw']),
            'minimum': integer(specimen['minimum']),
            'maximum': integer(specimen['maximum'], integer(specimen['minimum']))}


class Instrument:
    def __init__(self, path, gain=1, zero=0, gains=GAINS, zeros=ZEROS):
        self.path = path
        self.gains = tuple(integer(candidate, 1) for candidate in gains)
        self.zeros = tuple(integer(candidate) for candidate in zeros)
        require(bool(self.gains) and bool(self.zeros), 'empty_parameter_candidates')
        with closing(sqlite3.connect(path)) as db, db:
            db.execute('CREATE TABLE IF NOT EXISTS dial '
                       '(id INTEGER PRIMARY KEY, revision INTEGER, gain INTEGER, zero INTEGER)')
            db.execute('INSERT OR IGNORE INTO dial VALUES (1,1,?,?)',
                       (integer(gain, 1), integer(zero)))
            db.execute('CREATE TABLE IF NOT EXISTS readings '
                       '(name TEXT PRIMARY KEY, revision INTEGER, kind TEXT, raw INTEGER, physical INTEGER)')
            columns = [row[1] for row in db.execute('PRAGMA table_info(readings)')]
            if 'physical' not in columns:
                db.execute('ALTER TABLE readings ADD COLUMN physical INTEGER')

    def service(self, gain, zero):
        """Bench repair/calibration change starts a fresh round."""
        with closing(sqlite3.connect(self.path, isolation_level=None)) as db:
            db.execute('BEGIN IMMEDIATE')
            with db:
                db.execute('UPDATE dial SET revision=revision+1, gain=?, zero=? WHERE id=1',
                           (integer(gain, 1), integer(zero)))
        return self.current()

    def current(self):
        with closing(sqlite3.connect(self.path)) as db:
            revision, gain, zero = db.execute('SELECT revision,gain,zero FROM dial WHERE id=1').fetchone()
        return {'revision': revision, 'gain': gain, 'zero': zero}

    def probe(self, name, physical):
        """Insert the round's reference standard.  A round has one socket."""
        return self._capture(name, physical, 'reference')

    def measure(self, name, physical):
        """Record the raw reading of a specimen on the current dial."""
        return self._capture(name, physical, 'specimen')

    def _capture(self, name, physical, kind):
        name = text(name)
        physical = integer(physical)
        with closing(sqlite3.connect(self.path, isolation_level=None)) as db:
            db.execute('BEGIN IMMEDIATE')
            with db:
                revision, gain, zero = db.execute('SELECT revision,gain,zero FROM dial WHERE id=1').fetchone()
                if kind == 'reference':
                    prior = db.execute("SELECT name FROM readings WHERE revision=? AND kind='reference'",
                                       (revision,)).fetchone()
                    require(prior is None, 'reference_socket_spent', revision=revision)
                require(db.execute('SELECT 1 FROM readings WHERE name=?', (name,)).fetchone() is None,
                        'reading_name_used', name=name)
                raw = integer(gain * physical + zero)
                db.execute('INSERT INTO readings VALUES (?,?,?,?,?)', (name, revision, kind, raw, physical))
        return self.read(name)

    def read(self, name):
        """The original three-field view kept for existing callers."""
        with closing(sqlite3.connect(self.path)) as db:
            row = db.execute('SELECT revision,kind,raw FROM readings WHERE name=?', (text(name),)).fetchone()
        require(row is not None, 'unknown_reading')
        return dict(zip(('revision', 'kind', 'raw'), row))

    def inspect(self, name):
        """Full persisted reading, including the standard's physical value."""
        with closing(sqlite3.connect(self.path)) as db:
            row = db.execute('SELECT name,revision,kind,raw,physical FROM readings WHERE name=?',
                             (text(name),)).fetchone()
        require(row is not None, 'unknown_reading')
        return dict(zip(READING_FIELDS, row))

    def current_reference(self):
        """The reference standard spent in the current round, if any."""
        revision = self.current()['revision']
        with closing(sqlite3.connect(self.path)) as db:
            row = db.execute("SELECT name,revision,kind,raw,physical FROM readings "
                             "WHERE revision=? AND kind='reference'", (revision,)).fetchone()
        return None if row is None else dict(zip(READING_FIELDS, row))

    def readings(self, revision=None):
        """Persistent evidence; useful after a cold reopen."""
        with closing(sqlite3.connect(self.path)) as db:
            if revision is None:
                entries = db.execute('SELECT name,revision,kind,raw,physical FROM readings ORDER BY revision,name')
            else:
                entries = db.execute('SELECT name,revision,kind,raw,physical FROM readings '
                                     'WHERE revision=? ORDER BY name', (integer(revision, 1),))
            return [dict(zip(READING_FIELDS, row)) for row in entries]

    def compatible(self, raw, physical):
        """Candidate dial settings that would produce this reference reading."""
        raw, physical = integer(raw), integer(physical)
        return [{'gain': gain, 'zero': zero} for gain in self.gains for zero in self.zeros
                if gain * physical + zero == raw]

    def raw_feedbacks(self, reference):
        """Every raw reading the selected standard could produce, sorted."""
        reference = integer(reference)
        return sorted({gain * reference + zero for gain in self.gains for zero in self.zeros})

    def preview(self, reference, lots):
        """Enumerate each possible feedback of a reference standard.

        ``reference`` is the selected standard's true physical value.  Each
        entry lists the raw feedback it could produce, every candidate dial
        setting compatible with that feedback, and for each lot whether every
        compatible setting converts the specimen into the order tolerance.

        A lot with several compatible settings that all admit it is releasable,
        and its slip must carry the admissible value range rather than a single
        point estimate.  This performs no writes: the socket is untouched and
        no release slip can be produced from a forecast.
        """
        reference = integer(reference)
        lots = [lot_spec(lot) for lot in lots]
        feedback = []
        for raw in self.raw_feedbacks(reference):
            settings = self.compatible(raw, reference)
            assessed = []
            releasable = []
            for lot in lots:
                values = [convert(lot['raw'], setting['gain'], setting['zero']) for setting in settings]
                admissible = all(lot['minimum'] <= value <= lot['maximum'] for value in values)
                assessed.append({'lot': lot['lot'], 'minimum': lot['minimum'], 'maximum': lot['maximum'],
                                 'values': [number(value) for value in sorted(values)],
                                 'range': _range(values), 'releasable': admissible})
                if admissible:
                    releasable.append(lot['lot'])
            feedback.append({'reference': reference, 'raw': raw, 'parameters': settings,
                             'lots': assessed, 'releasable': releasable})
        return feedback
