"""Keep the actual grain marks of strips through irreversible physical cuts.

A strip is a sequence of grain marks.  A cut always removes exactly one mark at
the requested zero-based cell (the saw kerf) and turns the two remaining
pieces into independent, free physical entities.  A strip can enter a cut only
once: once it is cut its identity can never be used as stock again, although a
free child may later be cut in the same branch.
"""

import sqlite3
from contextlib import closing

from .engine import integer, require, text


DDL = """
CREATE TABLE IF NOT EXISTS strips (name TEXT PRIMARY KEY, marks TEXT, state TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS cuts (
    parent TEXT PRIMARY KEY, cell INTEGER NOT NULL, kerf TEXT NOT NULL,
    left_name TEXT NOT NULL, right_name TEXT NOT NULL,
    left_marks TEXT NOT NULL, right_marks TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS lineage (
    piece TEXT PRIMARY KEY, root TEXT NOT NULL, parent TEXT,
    side TEXT, cell INTEGER
);
"""


class StripRack:
    def __init__(self, path):
        self.path = path
        with closing(sqlite3.connect(path)) as db, db:
            db.executescript(DDL)

    def load(self, name, marks):
        name, marks = text(name), text(marks)
        require(len(marks) >= 2, 'strip_too_short')
        with closing(sqlite3.connect(self.path, isolation_level=None)) as db:
            db.execute('BEGIN IMMEDIATE')
            with db:
                require(db.execute("SELECT 1 FROM strips WHERE name=?", (name,)).fetchone() is None,
                        'strip_identity_used')
                db.execute('INSERT INTO strips VALUES (?, ?, ?)', (name, marks, 'free'))
                db.execute('INSERT INTO lineage VALUES (?,?,NULL,NULL,NULL)', (name, name))
        return {'name': name, 'marks': marks, 'state': 'free'}

    def cut(self, name, cell, left, right):
        with closing(sqlite3.connect(self.path, isolation_level=None)) as db:
            db.execute('BEGIN IMMEDIATE')
            with db:
                return cut_in(db, name, cell, left, right)

    def pieces(self):
        with closing(sqlite3.connect(self.path)) as db:
            return dict(db.execute("SELECT name,marks FROM strips WHERE state='free' ORDER BY name"))

    def inventory(self):
        return self.pieces()

    def state(self, name):
        with closing(sqlite3.connect(self.path)) as db:
            row = db.execute("SELECT state FROM strips WHERE name=?", (text(name),)).fetchone()
        return None if row is None else row[0]

    def marks(self, name):
        with closing(sqlite3.connect(self.path)) as db:
            row = db.execute("SELECT marks FROM strips WHERE name=?", (text(name),)).fetchone()
        return None if row is None else row[0]

    def cut_record(self, name):
        with closing(sqlite3.connect(self.path)) as db:
            row = db.execute("SELECT * FROM cuts WHERE parent=?", (text(name),)).fetchone()
        if row is None:
            return None
        return {'parent': row[0], 'cell': row[1], 'kerf': row[2], 'left_name': row[3],
                'right_name': row[4], 'left_marks': row[5], 'right_marks': row[6]}

    def lineage(self, name):
        with closing(sqlite3.connect(self.path)) as db:
            row = db.execute("SELECT root,parent,side,cell FROM lineage WHERE piece=?",
                             (text(name),)).fetchone()
        if row is None:
            return None
        return {'piece': name, 'root': row[0], 'parent': row[1], 'side': row[2], 'cell': row[3]}


def free_marks(db, name):
    row = db.execute("SELECT marks FROM strips WHERE name=? AND state='free'", (text(name),)).fetchone()
    require(row is not None, 'strip_not_free')
    return row[0]


def cut_in(db, name, cell, left, right):
    """Cut an existing free strip inside the caller's transaction."""
    name = text(name)
    marks = free_marks(db, name)
    cell = integer(cell, 1)
    require(cell < len(marks) - 1, 'cut_outside_strip')
    left, right = text(left), text(right)
    require(left != right and left != name and right != name, 'strip_identity_conflict')
    used = db.execute("SELECT name FROM strips WHERE name IN (?,?)", (left, right)).fetchall()
    require(not used, 'strip_identity_used')
    left_marks, right_marks = marks[:cell], marks[cell + 1:]
    # Both sides must be real physical entities; a cut at an edge is not a cut.
    require(bool(left_marks) and bool(right_marks), 'cut_outside_strip')
    db.execute("UPDATE strips SET state='cut' WHERE name=?", (name,))
    db.execute("INSERT INTO cuts VALUES (?,?,?,?,?,?,?)",
               (name, cell, marks[cell], left, right, left_marks, right_marks))
    root_row = db.execute("SELECT root FROM lineage WHERE piece=?", (name,)).fetchone()
    root = root_row[0] if root_row is not None else name
    db.executemany("INSERT INTO strips VALUES (?, ?, 'free')", [(left, left_marks), (right, right_marks)])
    db.executemany("INSERT INTO lineage VALUES (?,?,?,?,?)",
                   [(left, root, name, 'left', cell), (right, root, name, 'right', cell)])
    return {'kerf': marks[cell], 'left': left_marks, 'right': right_marks}
