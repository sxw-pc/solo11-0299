"""Use two actual strips to seal a maintenance splice kit with matching lead badges."""

import json
import sqlite3
from contextlib import closing

from .engine import encode, integer, require, text
from .strip_rack import StripRack, free_marks
from .wire import unpack


class SpliceDesk:
    def __init__(self, path):
        self.path = path
        self.rack = StripRack(path)
        with closing(sqlite3.connect(path)) as db, db:
            db.execute('CREATE TABLE IF NOT EXISTS kits (name TEXT PRIMARY KEY, receipt TEXT NOT NULL)')

    def seal(self, packet, lead, trail, turn=False):
        dispatch = unpack(packet)['dispatch']
        order = dispatch['payload']
        kit = text(order['kit'])
        require(lead != trail and type(turn) is bool, 'invalid_kit_setup')
        with closing(sqlite3.connect(self.path, isolation_level=None)) as db:
            db.execute('BEGIN IMMEDIATE')
            with db:
                left, right = free_marks(db, lead), free_marks(db, trail)
                if turn:
                    left, right = left[::-1], right[::-1]
                require([len(left), len(right)] == order['lengths'], 'kit_length_mismatch')
                match = integer(order['badge'], 1)
                require(match <= min(len(left), len(right)) and left[:match] == right[:match], 'kit_badge_mismatch')
                require(set(left + right).isdisjoint(order.get('blocked', [])), 'kit_blocked_mark')
                receipt = {'kit': kit, 'lead': lead, 'trail': trail, 'marks': [left, right], 'turned': turn,
                           'record_hash': dispatch['record_hash']}
                db.execute('INSERT INTO kits VALUES (?,?)', (kit, encode(receipt)))
                db.execute("UPDATE strips SET state='shipped' WHERE name IN (?,?)", (lead, trail))
                return receipt

    def completed(self, kit):
        with closing(sqlite3.connect(self.path)) as db:
            row = db.execute('SELECT receipt FROM kits WHERE name=?', (text(kit),)).fetchone()
        return None if row is None else json.loads(row[0])
