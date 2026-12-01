"""Persist the bit patterns embossed on real simulated maintenance plates."""

import sqlite3
from contextlib import closing

from .engine import integer, require, text

# One delivery set fits a single maintenance bin: at most four plates, read
# through at most two fixed apertures.
PLATE_LIMIT = 4
HEAD_LIMIT = 2


def check_pattern(pattern):
    require(integer(pattern) < 16, 'invalid_plate_pattern')
    return pattern


def check_aperture(mask):
    require(integer(mask, 1) < 16, 'invalid_aperture')
    return mask


def collision(inventory, heads):
    """First read head where two plates of the joint inventory share a projection."""
    for head, mask in sorted(heads.items()):
        seen = {}
        for name, pattern in sorted(inventory.items()):
            signal = pattern & mask
            if signal in seen:
                return {'head': head, 'mask': mask, 'signal': signal,
                        'plates': sorted((seen[signal], name))}
            seen[signal] = name
    return None


class Plates:
    def __init__(self, path):
        self.path = path
        with closing(sqlite3.connect(path)) as db, db:
            db.execute('CREATE TABLE IF NOT EXISTS plates (name TEXT PRIMARY KEY, pattern INTEGER NOT NULL)')

    def emboss(self, name, pattern):
        pattern = check_pattern(pattern)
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
        mask = check_aperture(mask)
        with closing(sqlite3.connect(self.path)) as db:
            row = db.execute('SELECT pattern FROM plates WHERE name=?', (text(name),)).fetchone()
        require(row is not None, 'unknown_plate')
        return row[0] & mask

    def admit(self, batch, heads):
        """Rehearse a batch of new plates against the inventory at every head.

        Pure dry run: nothing is embossed. The batch is checked jointly with
        the already embossed plates, and every read head must keep a unique
        projection for each plate of the combined set.
        """
        heads = {text(head): check_aperture(mask) for head, mask in heads.items()}
        require(len(heads) <= HEAD_LIMIT, 'head_limit_exceeded', limit=HEAD_LIMIT)
        batch = {text(name): check_pattern(pattern) for name, pattern in batch.items()}
        inventory = self.inventory()
        require(len(inventory) + len(batch) <= PLATE_LIMIT, 'plate_limit_exceeded', limit=PLATE_LIMIT)
        overlap = sorted(set(batch) & set(inventory))
        require(not overlap, 'plate_permanent', plates=overlap)
        joint = {**inventory, **batch}
        clash = collision(joint, heads)
        require(clash is None, 'plate_collision', **(clash or {}))
        return joint
