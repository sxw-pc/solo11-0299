"""Seal actual splice kits from two real strips under one grip.

A kit order is only met when the two selected physical strips, read in the
single grip orientation chosen for both of them, have the ordered lengths and
a shared leading badge.  A grip flips both pieces or neither; there is no
per-piece turn.  Sealed kits keep the exact marks and orientation that left the
desk, and their strips can never re-enter stock.
"""

import json
import sqlite3
from contextlib import closing

from .engine import encode, integer, require, text
from .strip_rack import StripRack, cut_in, free_marks
from .wire import unpack


DDL = """
CREATE TABLE IF NOT EXISTS kits (name TEXT PRIMARY KEY, receipt TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS kit_pieces (
    kit TEXT NOT NULL, slot TEXT NOT NULL CHECK(slot IN ('lead','trail')),
    piece TEXT NOT NULL, marks TEXT NOT NULL, turned INTEGER NOT NULL,
    PRIMARY KEY(kit, slot)
);
CREATE TABLE IF NOT EXISTS kit_choices (
    name TEXT PRIMARY KEY, brand TEXT NOT NULL, data TEXT NOT NULL, state TEXT NOT NULL
);
"""


def grip_marks(marks, turned):
    return marks[::-1] if turned else marks


def order_of(packet):
    dispatch = unpack(packet)['dispatch']
    require(isinstance(dispatch, dict) and isinstance(dispatch.get('payload'), dict), 'invalid_kit_order')
    order = dispatch['payload']
    text(order['kit'])
    lengths = order['lengths']
    require(isinstance(lengths, list) and len(lengths) == 2
            and all(type(length) is int and length >= 1 for length in lengths), 'invalid_kit_order')
    integer(order['badge'], 1)
    blocked = order.get('blocked', [])
    require(isinstance(blocked, list) and all(isinstance(mark, str) for mark in blocked), 'invalid_kit_order')
    return dispatch, order


def plan_cut(world, used, cut):
    """Apply one planned cut to a scratch strip table, without touching a rack."""
    require(isinstance(cut, (list, tuple)) and len(cut) == 4, 'invalid_cut_plan')
    parent, cell, left, right = cut
    parent, left, right = text(parent), text(left), text(right)
    require(parent in world, 'strip_not_free')
    marks = world.pop(parent)
    used.add(parent)
    require(type(cell) is int and 0 < cell < len(marks) - 1, 'cut_outside_strip')
    require(left != right and left not in used and right not in used, 'strip_identity_used')
    used.update((left, right))
    world[left], world[right] = marks[:cell], marks[cell + 1:]
    return parent, cell, left, right


def branch_names(parent, cell, taken):
    """Deterministic, collision-free names for the two halves of a planned branch."""
    stem = f'{parent}:{cell}'
    left, right = f'{stem}L', f'{stem}R'
    suffix = 0
    while left in taken or right in taken or left == right:
        suffix += 1
        left, right = f'{stem}L~{suffix}', f'{stem}R~{suffix}'
    return left, right


def fits(order, lead_marks, trail_marks, turned):
    left, right = grip_marks(lead_marks, turned), grip_marks(trail_marks, turned)
    if [len(left), len(right)] != order['lengths']:
        return 'kit_length_mismatch'
    match = integer(order['badge'], 1)
    if match > min(len(left), len(right)) or left[:match] != right[:match]:
        return 'kit_badge_mismatch'
    if not set(left + right).isdisjoint(order.get('blocked', [])):
        return 'kit_blocked_mark'
    return None


def executable_grips(order, world):
    """Every ordered grip (lead, trail, turned) that fits this order in ``world``."""
    grips = []
    for lead in sorted(world):
        for trail in sorted(world):
            if lead == trail:
                continue
            for turned in (False, True):
                if fits(order, world[lead], world[trail], turned) is None:
                    grips.append({'lead': lead, 'trail': trail, 'turned': turned,
                                  'marks': [grip_marks(world[lead], turned),
                                            grip_marks(world[trail], turned)]})
    return grips


class SpliceDesk:
    def __init__(self, path):
        self.path = path
        self.rack = StripRack(path)
        with closing(sqlite3.connect(path)) as db, db:
            db.executescript(DDL)

    def load_strip(self, name, marks):
        return self.rack.load(name, marks)

    def cut(self, name, cell, left, right):
        return self.rack.cut(name, cell, left, right)

    def cut_record(self, name):
        return self.rack.cut_record(name)

    def lineage(self, name):
        return self.rack.lineage(name)

    def seal(self, packet, lead, trail, turn=False):
        lead, trail = text(lead), text(trail)
        require(lead != trail and type(turn) is bool, 'invalid_kit_setup')
        dispatch, order = order_of(packet)
        kit = text(order['kit'])
        with closing(sqlite3.connect(self.path, isolation_level=None)) as db:
            db.execute('BEGIN IMMEDIATE')
            with db:
                require(db.execute("SELECT 1 FROM kits WHERE name=?", (kit,)).fetchone() is None,
                        'kit_already_sealed')
                left, right = free_marks(db, lead), free_marks(db, trail)
                problem = fits(order, left, right, turn)
                require(problem is None, problem)
                read_left, read_right = grip_marks(left, turn), grip_marks(right, turn)
                receipt = {'kit': kit, 'lead': lead, 'trail': trail, 'marks': [read_left, read_right],
                           'stored': [left, right], 'turned': turn, 'record_hash': dispatch['record_hash']}
                db.execute('INSERT INTO kits VALUES (?,?)', (kit, encode(receipt)))
                db.executemany("INSERT INTO kit_pieces VALUES (?,?,?,?,?)",
                               [(kit, 'lead', lead, left, int(turn)), (kit, 'trail', trail, right, int(turn))])
                db.execute("UPDATE strips SET state='shipped' WHERE name IN (?,?)", (lead, trail))
                return receipt

    def completed(self, kit):
        """Cold read of a sealed kit by its original order number."""
        with closing(sqlite3.connect(self.path)) as db:
            row = db.execute('SELECT receipt FROM kits WHERE name=?', (text(kit),)).fetchone()
        return None if row is None else json.loads(row[0])

    def pieces_of(self, kit):
        """The exact physical pieces and grip direction bound to a sealed kit."""
        with closing(sqlite3.connect(self.path)) as db:
            rows = db.execute("SELECT slot,piece,marks,turned FROM kit_pieces WHERE kit=? ORDER BY slot",
                              (text(kit),)).fetchall()
        return {slot: {'piece': piece, 'stored': marks, 'marks': grip_marks(marks, bool(turned)),
                       'turned': bool(turned)} for slot, piece, marks, turned in rows}

    def stocks(self):
        return self.rack.pieces()

    # -- planning and one-shot cutting -------------------------------------

    def plan(self, packet, strips=None):
        """List the executable (lead, trail, turn) grips for an order without cutting.

        ``strips`` maps physical piece names to their current marks and
        defaults to the live rack.  Planning never touches the rack, so
        counterfactual cuts cannot become stock.
        """
        dispatch, order = order_of(packet)
        if strips is None:
            strips = self.rack.pieces()
        require(isinstance(strips, dict), 'invalid_strip_table')
        require(all(isinstance(marks, str) for marks in strips.values()), 'invalid_strip_table')
        result = {'kit': text(order['kit']), 'record_hash': dispatch['record_hash'],
                  'grips': executable_grips(order, strips)}
        return result

    def options(self, packet, strips=None):
        """Enumerate every executable delivery option for one order, without cutting.

        Each option is either an uncut grip or one real cut (one parent, one
        cell) followed by a grip of the resulting pieces.  All options are
        simulated against the same untouched intake; they are alternatives,
        never a stock list.  Feed an option's ``cuts``/grip to
        :meth:`record_choice` and then :meth:`execute` to take it.
        """
        dispatch, order = order_of(packet)
        if strips is None:
            strips = self.rack.pieces()
        require(isinstance(strips, dict), 'invalid_strip_table')
        require(all(isinstance(marks, str) for marks in strips.values()), 'invalid_strip_table')
        world = {text(name): marks for name, marks in strips.items()}
        found = [{'cuts': [], 'grips': executable_grips(order, world)}]
        for parent in sorted(world):
            marks = world[parent]
            for cell in range(1, len(marks) - 1):
                branch = dict(world)
                branch.pop(parent)
                left, right = branch_names(parent, cell, set(world))
                branch[left], branch[right] = marks[:cell], marks[cell + 1:]
                grips = executable_grips(order, branch)
                if grips:
                    found.append({'cuts': [[parent, cell, left, right]], 'grips': grips})
        return {'kit': text(order['kit']), 'record_hash': dispatch['record_hash'],
                'options': [option for option in found if option['grips']]}

    def branches(self, requests, strips=None):
        """Dry-run each brand's own options over one shared intake.

        ``requests`` maps brand -> delivery packet.  Options for different
        brands share the same physical roots, so they are mutually exclusive
        branches of the one cut: what the desk can truthfully offer is the
        per-brand choice list, not a promise that every brand can be met.
        """
        if strips is None:
            strips = self.rack.pieces()
        require(isinstance(requests, dict) and bool(requests), 'invalid_kit_setup')
        return {text(brand): self.options(packet, strips) for brand, packet in sorted(requests.items())}

    def record_choice(self, choice, brand, packet, lead, trail, cuts, strips=None, turn=False):
        """Register one executable delivery path for a brand without cutting.

        ``cuts`` is an ordered list of ``(parent, cell, left, right)`` tuples.
        ``strips`` defaults to the live rack; any mapping of physical piece
        names to current marks can be supplied so branches are planned against
        the same untouched intake.  The whole path, including its final grip,
        is simulated on a private copy.  A plan that cuts one strip twice,
        reuses an identity, or combines pieces from different branches of the
        one cut cannot be recorded; ``execute`` re-checks against the live
        rack, so a path whose parent was consumed by another brand's real cut
        still refuses.
        """
        name, brand = text(choice), text(brand)
        require(isinstance(packet, bytes), 'invalid_packet')
        dispatch, order = order_of(packet)
        require(isinstance(cuts, (list, tuple)) and bool(cuts), 'invalid_cut_plan')
        if strips is None:
            strips = self.rack.pieces()
        require(isinstance(strips, dict), 'invalid_strip_table')
        world = {text(k): text(v) for k, v in strips.items()}
        used = set(world)
        for cut in cuts:
            plan_cut(world, used, cut)
        lead, trail = text(lead), text(trail)
        require(lead != trail and type(turn) is bool, 'invalid_kit_setup')
        require(lead in world and trail in world, 'unknown_strip')
        problem = fits(order, world[lead], world[trail], turn)
        require(problem is None, problem)
        record = {'choice': name, 'brand': brand, 'packet': packet.hex(), 'lead': lead, 'trail': trail,
                  'turned': turn, 'cuts': [list(cut) for cut in cuts],
                  'strips': {text(k): text(v) for k, v in strips.items()},
                  'kit': text(order['kit'])}
        with closing(sqlite3.connect(self.path, isolation_level=None)) as db:
            db.execute('BEGIN IMMEDIATE')
            with db:
                require(db.execute("SELECT 1 FROM kit_choices WHERE name=?", (name,)).fetchone() is None,
                        'choice_already_recorded')
                db.execute("INSERT INTO kit_choices VALUES (?,?,?,'planned')", (name, brand, encode(record)))
        return record

    def execute(self, choice):
        """Carry out a recorded choice: real cuts, real grip, real seal."""
        with closing(sqlite3.connect(self.path, isolation_level=None)) as db:
            db.execute('BEGIN IMMEDIATE')
            with db:
                row = db.execute("SELECT data,state FROM kit_choices WHERE name=?", (text(choice),)).fetchone()
                require(row is not None, 'unknown_choice')
                require(row[1] == 'planned', 'choice_already_executed')
                record = json.loads(row[0])
                for parent, cell, left, right in record['cuts']:
                    cut_in(db, parent, cell, left, right)
                dispatch, order = order_of(bytes.fromhex(record['packet']))
                lead, trail, turned = record['lead'], record['trail'], record['turned']
                require(lead != trail, 'invalid_kit_setup')
                left, right = free_marks(db, lead), free_marks(db, trail)
                problem = fits(order, left, right, turned)
                require(problem is None, problem)
                kit = text(order['kit'])
                require(db.execute("SELECT 1 FROM kits WHERE name=?", (kit,)).fetchone() is None,
                        'kit_already_sealed')
                receipt = {'kit': kit, 'lead': lead, 'trail': trail,
                           'marks': [grip_marks(left, turned), grip_marks(right, turned)],
                           'stored': [left, right], 'turned': turned, 'record_hash': dispatch['record_hash'],
                           'choice': text(choice), 'brand': record['brand']}
                db.execute('INSERT INTO kits VALUES (?,?)', (kit, encode(receipt)))
                db.executemany("INSERT INTO kit_pieces VALUES (?,?,?,?,?)",
                               [(kit, 'lead', lead, left, int(turned)), (kit, 'trail', trail, right, int(turned))])
                db.execute("UPDATE strips SET state='shipped' WHERE name IN (?,?)", (lead, trail))
                db.execute("UPDATE kit_choices SET state='executed' WHERE name=?", (text(choice),))
                return receipt

    def choices(self):
        with closing(sqlite3.connect(self.path)) as db:
            return {name: {'brand': brand, 'state': state, 'data': json.loads(data)}
                    for name, brand, data, state in db.execute("SELECT * FROM kit_choices ORDER BY name")}
