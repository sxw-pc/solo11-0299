"""Read actual embossed plates through local fixed-aperture readers."""

import json
import sqlite3
from contextlib import closing

from .engine import encode, integer, require, text
from .plates import Plates
from .wire import unpack


class ScanDesk:
    def __init__(self, path):
        self.path = path
        self.plates = Plates(path)
        with closing(sqlite3.connect(path)) as db, db:
            db.execute('CREATE TABLE IF NOT EXISTS apertures (name TEXT PRIMARY KEY, mask INTEGER NOT NULL)')
            db.execute('CREATE TABLE IF NOT EXISTS pickups (name TEXT PRIMARY KEY, receipt TEXT NOT NULL)')

    def set_aperture(self, scanner, mask):
        require(integer(mask, 1) < 16, 'invalid_aperture')
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute('INSERT INTO apertures VALUES (?,?) ON CONFLICT(name) DO UPDATE SET mask=excluded.mask',
                       (text(scanner), mask))

    def scan(self, scanner, actual):
        with closing(sqlite3.connect(self.path)) as db:
            row = db.execute('SELECT mask FROM apertures WHERE name=?', (text(scanner),)).fetchone()
        require(row is not None, 'unknown_scanner')
        mask = row[0]
        signal = self.plates.project(actual, mask)
        candidate = [name for name, pattern in self.plates.inventory().items() if pattern & mask == signal]
        require(len(candidate) == 1, 'ambiguous_plate')
        return {'scanner': scanner, 'mask': mask, 'signal': signal, 'plate': candidate[0]}

    def collect(self, packet, scanner, actual):
        dispatch = unpack(packet)['dispatch']
        order = dispatch['payload']
        pickup = text(order['pickup'])
        scan = self.scan(scanner, actual)
        require(scan['plate'] == order['plate'] and scanner in order['scanners'], 'pickup_not_authorized')
        receipt = {**scan, 'pickup': pickup, 'record_hash': dispatch['record_hash']}
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute('INSERT INTO pickups VALUES (?,?)', (pickup, encode(receipt)))
        return receipt

    def collected(self, pickup):
        with closing(sqlite3.connect(self.path)) as db:
            row = db.execute('SELECT receipt FROM pickups WHERE name=?', (text(pickup),)).fetchone()
        return None if row is None else json.loads(row[0])
