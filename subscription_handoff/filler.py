"""Simulate a one-unit hose that pushes prior contents into a named cup."""

import json
import sqlite3
from contextlib import closing

from .engine import encode, integer, require, text
from .stockroom import Stockroom, withdraw
from .wire import unpack


class Filler:
    def __init__(self, path, prime):
        self.path = path
        self.stock = Stockroom(path)
        with closing(sqlite3.connect(path)) as db, db:
            db.execute('CREATE TABLE IF NOT EXISTS hose (id INTEGER PRIMARY KEY, material TEXT NOT NULL)')
            db.execute('INSERT OR IGNORE INTO hose VALUES (1,?)', (text(prime),))
            db.execute('CREATE TABLE IF NOT EXISTS units (cup TEXT, material TEXT)')
            db.execute('CREATE TABLE IF NOT EXISTS sealed_cups (cup TEXT PRIMARY KEY, receipt TEXT NOT NULL)')

    def push(self, material, cup):
        cup = text(cup)
        with closing(sqlite3.connect(self.path, isolation_level=None)) as db:
            db.execute('BEGIN IMMEDIATE')
            with db:
                require(db.execute('SELECT 1 FROM sealed_cups WHERE cup=?', (cup,)).fetchone() is None,
                        'filler_cup_sealed')
                previous = db.execute('SELECT material FROM hose WHERE id=1').fetchone()[0]
                withdraw(db, material)
                db.execute('INSERT INTO units VALUES (?,?)', (cup, previous))
                db.execute('UPDATE hose SET material=? WHERE id=1', (material,))
                return {'cup': cup, 'deposited': previous, 'hose': material}

    @staticmethod
    def _contents(db, cup):
        return dict(db.execute('SELECT material,count(*) FROM units WHERE cup=? GROUP BY material', (cup,)))

    def contents(self, cup):
        with closing(sqlite3.connect(self.path)) as db:
            return self._contents(db, text(cup))

    def seal(self, packet):
        dispatch = unpack(packet)['dispatch']
        payload = dispatch['payload']
        cup = text(payload['cup'])
        target = {text(k): integer(v, 1) for k, v in payload['units'].items()}
        require(bool(target), 'filler_recipe_empty')
        with closing(sqlite3.connect(self.path, isolation_level=None)) as db:
            db.execute('BEGIN IMMEDIATE')
            with db:
                actual = self._contents(db, cup)
                require(actual == target, 'filler_recipe_mismatch')
                receipt = {'cup': cup, 'units': actual, 'record_hash': dispatch['record_hash']}
                old = db.execute('SELECT receipt FROM sealed_cups WHERE cup=?', (cup,)).fetchone()
                require(old is None or json.loads(old[0]) == receipt, 'filler_cup_sealed')
                if old is None:
                    db.execute('INSERT INTO sealed_cups VALUES (?,?)', (cup, encode(receipt)))
                return receipt
