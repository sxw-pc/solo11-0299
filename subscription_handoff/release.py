"""Persist physical lot releases against the work order sent by the broker."""

import json
import sqlite3
from contextlib import closing

from .engine import encode, integer, require, text
from .wire import unpack


class ReleaseDesk:
    def __init__(self, path):
        self.path = path
        with closing(sqlite3.connect(path)) as db, db:
            db.execute('CREATE TABLE IF NOT EXISTS releases (lot TEXT PRIMARY KEY, body TEXT NOT NULL)')

    def release(self, packet, observed):
        dispatch = unpack(packet)['dispatch']
        order = dispatch['payload']
        lot = text(order['lot'])
        minimum = integer(order['minimum'])
        maximum = integer(order['maximum'], minimum)
        require(minimum <= integer(observed) <= maximum, 'lot_out_of_tolerance')
        result = {'lot': lot, 'reading': observed, 'attempt': dispatch['attempt'], 'record_hash': dispatch['record_hash']}
        with closing(sqlite3.connect(self.path, isolation_level=None)) as db:
            db.execute('BEGIN IMMEDIATE')
            with db:
                previous = db.execute('SELECT body FROM releases WHERE lot=?', (lot,)).fetchone()
                require(previous is None or json.loads(previous[0]) == result, 'lot_already_released')
                if previous is None:
                    db.execute('INSERT INTO releases VALUES (?,?)', (lot, encode(result)))
        return result

    def released(self, lot):
        with closing(sqlite3.connect(self.path)) as db:
            row = db.execute('SELECT body FROM releases WHERE lot=?', (text(lot),)).fetchone()
        return None if row is None else json.loads(row[0])
