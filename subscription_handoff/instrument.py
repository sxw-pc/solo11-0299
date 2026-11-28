"""Generate repeatable readings from a local maintenance bench."""

import sqlite3
from contextlib import closing

from .engine import integer, require, text


class Instrument:
    def __init__(self, path, gain=1, zero=0):
        self.path = path
        with closing(sqlite3.connect(path)) as db, db:
            db.execute('CREATE TABLE IF NOT EXISTS dial (id INTEGER PRIMARY KEY, revision INTEGER, gain INTEGER, zero INTEGER)')
            db.execute('INSERT OR IGNORE INTO dial VALUES (1,1,?,?)', (integer(gain, 1), integer(zero)))
            db.execute('CREATE TABLE IF NOT EXISTS readings (name TEXT PRIMARY KEY, revision INTEGER, kind TEXT, raw INTEGER)')

    def service(self, gain, zero):
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute('UPDATE dial SET revision=revision+1, gain=?, zero=? WHERE id=1', (integer(gain, 1), integer(zero)))

    def probe(self, name, physical):
        return self._capture(name, physical, 'reference')

    def measure(self, name, physical):
        return self._capture(name, physical, 'specimen')

    def _capture(self, name, physical, kind):
        with closing(sqlite3.connect(self.path, isolation_level=None)) as db:
            db.execute('BEGIN IMMEDIATE')
            with db:
                revision, gain, zero = db.execute('SELECT revision,gain,zero FROM dial WHERE id=1').fetchone()
                if kind == 'reference':
                    prior = db.execute("SELECT name FROM readings WHERE revision=? AND kind='reference'", (revision,)).fetchone()
                    require(prior is None, 'reference_socket_spent')
                raw = integer(gain * integer(physical) + zero)
                db.execute('INSERT INTO readings VALUES (?,?,?,?)', (text(name), revision, kind, raw))
        return self.read(name)

    def read(self, name):
        with closing(sqlite3.connect(self.path)) as db:
            row = db.execute('SELECT revision,kind,raw FROM readings WHERE name=?', (text(name),)).fetchone()
        require(row is not None, 'unknown_reading')
        return dict(zip(('revision', 'kind', 'raw'), row))

