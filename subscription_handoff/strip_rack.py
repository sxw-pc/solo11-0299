"""Keep the actual grain marks of strips through an irreversible one-cell cut."""

import sqlite3
from contextlib import closing

from .engine import integer, require, text


class StripRack:
    def __init__(self, path):
        self.path = path
        with closing(sqlite3.connect(path)) as db, db:
            db.execute('CREATE TABLE IF NOT EXISTS strips (name TEXT PRIMARY KEY, marks TEXT, state TEXT NOT NULL)')

    def load(self, name, marks):
        require(len(text(marks)) >= 2, 'strip_too_short')
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute('INSERT INTO strips VALUES (?, ?, ?)', (text(name), marks, 'free'))

    def cut(self, name, cell, left, right):
        with closing(sqlite3.connect(self.path, isolation_level=None)) as db:
            db.execute('BEGIN IMMEDIATE')
            with db:
                marks = free_marks(db, name)
                require(0 < integer(cell) < len(marks) - 1, 'cut_outside_strip')
                db.execute("UPDATE strips SET state='cut' WHERE name=?", (name,))
                db.executemany("INSERT INTO strips VALUES (?, ?, 'free')", [(text(left), marks[:cell]), (text(right), marks[cell + 1:])])
                return {'kerf': marks[cell], 'left': marks[:cell], 'right': marks[cell + 1:]}

    def pieces(self):
        with closing(sqlite3.connect(self.path)) as db:
            return dict(db.execute("SELECT name,marks FROM strips WHERE state='free' ORDER BY name"))


def free_marks(db, name):
    row = db.execute("SELECT marks FROM strips WHERE name=? AND state='free'", (text(name),)).fetchone()
    require(row is not None, 'strip_not_free')
    return row[0]
