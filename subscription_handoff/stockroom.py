"""Maintain stock used by a small maintenance-consumables filler."""

import sqlite3
from contextlib import closing

from .engine import integer, require, text


class Stockroom:
    def __init__(self, path):
        self.path = path
        with closing(sqlite3.connect(path)) as db, db:
            db.execute('CREATE TABLE IF NOT EXISTS stock (material TEXT PRIMARY KEY, count INTEGER NOT NULL)')

    def receive(self, material, count):
        material, count = text(material), integer(count, 1)
        with closing(sqlite3.connect(self.path, isolation_level=None)) as db:
            db.execute('BEGIN IMMEDIATE')
            with db:
                db.execute('INSERT INTO stock VALUES (?,?) ON CONFLICT(material) '
                           'DO UPDATE SET count=count+excluded.count', (material, count))
                total = db.execute('SELECT count FROM stock WHERE material=?', (material,)).fetchone()[0]
        return {'material': material, 'received': count, 'count': total}

    def contents(self):
        with closing(sqlite3.connect(self.path)) as db:
            return dict(db.execute('SELECT material,count FROM stock WHERE count>0 ORDER BY material'))


def withdraw(db, material):
    change = db.execute('UPDATE stock SET count=count-1 WHERE material=? AND count>0', (text(material),))
    require(change.rowcount == 1, 'filler_stock_exhausted')
