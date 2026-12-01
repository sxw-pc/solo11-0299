"""Read actual embossed plates through local fixed-aperture readers."""

import json
import sqlite3
from contextlib import closing
from itertools import product

from .engine import Refused, encode, require, text
from .plates import Plates, check_aperture
from .wire import unpack


class ScanDesk:
    def __init__(self, path):
        self.path = path
        self.plates = Plates(path)
        with closing(sqlite3.connect(path)) as db, db:
            db.execute('CREATE TABLE IF NOT EXISTS apertures (name TEXT PRIMARY KEY, mask INTEGER NOT NULL)')
            db.execute('CREATE TABLE IF NOT EXISTS pickups (name TEXT PRIMARY KEY, receipt TEXT NOT NULL)')

    def set_aperture(self, scanner, mask):
        mask = check_aperture(mask)
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute('INSERT INTO apertures VALUES (?,?) ON CONFLICT(name) DO UPDATE SET mask=excluded.mask',
                       (text(scanner), mask))

    def apertures(self):
        with closing(sqlite3.connect(self.path)) as db:
            return dict(db.execute('SELECT name,mask FROM apertures ORDER BY name'))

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

    def plan(self, requested):
        """Choose one allowed pattern per requested plate, deliverable everywhere.

        Pure rehearsal: nothing is embossed. Every registered read head must be
        able to tell each requested plate apart from every existing plate and
        from the rest of the batch. Raises plate_collision naming the read head
        and the two plates when no combination of encodings works.
        """
        heads = self.apertures()
        names = sorted(requested)
        choices = []
        for name in names:
            options = requested[name]
            require(isinstance(options, (list, tuple)) and bool(options), 'invalid_pattern_choices')
            choices.append(list(options))
        first = None
        for combo in product(*choices):
            batch = dict(zip(names, combo))
            try:
                self.plates.admit(batch, heads)
            except Refused as error:
                if error.code != 'plate_collision':
                    raise
                if first is None:
                    first = error
            else:
                return batch
        raise first

    def deliver(self, batch, orders):
        """Emboss a planned batch for real, then collect each work order.

        The batch is admitted jointly with the existing plates before anything
        is embossed; afterwards each (packet, scanner) order is collected by
        presenting the plate named in its dispatch at the given read head.
        """
        batch = dict(batch)
        self.plates.admit(batch, self.apertures())
        for name in sorted(batch):
            self.plates.emboss(name, batch[name])
        receipts = []
        for packet, scanner in orders:
            order = unpack(packet)['dispatch']['payload']
            receipts.append(self.collect(packet, scanner, order['plate']))
        return {'embossed': batch, 'receipts': receipts}
