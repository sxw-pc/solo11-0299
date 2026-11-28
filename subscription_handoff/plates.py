"""Persist the bit patterns embossed on real simulated maintenance plates."""

import sqlite3
from contextlib import closing

from .engine import integer, require, text


class Plates:
    def __init__(self, path):
        self.path = path
        with closing(sqlite3.connect(path)) as db, db:
            db.execute('CREATE TABLE IF NOT EXISTS plates (name TEXT PRIMARY KEY, pattern INTEGER NOT NULL)')

    def emboss(self, name, pattern):
        require(integer(pattern) < 16, 'invalid_plate_pattern')
        with closing(sqlite3.connect(self.path, isolation_level=None)) as db:
            db.execute('BEGIN IMMEDIATE')
            with db:
                old = db.execute('SELECT pattern FROM plates WHERE name=?', (text(name),)).fetchone()
                require(old is None or old[0] == pattern, 'plate_permanent')
                if old is None:
                    db.execute('INSERT INTO plates VALUES (?,?)', (name, pattern))
        return {'plate': name, 'pattern': pattern}

    def inventory(self):
        with closing(sqlite3.connect(self.path)) as db:
            return dict(db.execute('SELECT name,pattern FROM plates ORDER BY name'))

    def project(self, name, mask):
        require(integer(mask, 1) < 16, 'invalid_aperture')
        with closing(sqlite3.connect(self.path)) as db:
            row = db.execute('SELECT pattern FROM plates WHERE name=?', (text(name),)).fetchone()
        require(row is not None, 'unknown_plate')
        return row[0] & mask
