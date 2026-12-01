"""Materialize delivery receipts as inspectable packets and schedule them over a half-duplex link."""

import json
import sqlite3
from contextlib import closing
from itertools import permutations

from .engine import digest, encode, integer, require, text


DIRECTIONS = ('down', 'up')


def pack(subscription, partition, dispatch):
    require(dispatch['ok'] and dispatch['status'] in ('dispatched', 'redelivered'), 'transport_requires_dispatch')
    return encode({'subscription': text(subscription), 'partition': text(partition), 'dispatch': dispatch}).encode('utf8')


def unpack(packet):
    body = json.loads(packet.decode('utf8'))
    require(pack(body['subscription'], body['partition'], body['dispatch']) == packet, 'invalid_packet')
    return body


def pack_ack(ack):
    return encode({'ack': ack}).encode('utf8')


def unpack_ack(packet):
    body = json.loads(packet.decode('utf8'))
    require(pack_ack(body['ack']) == packet, 'invalid_packet')
    return body['ack']


class Wire:
    def __init__(self, path, capacity):
        self.path = path
        self.capacity = integer(capacity, 1)
        with closing(sqlite3.connect(path)) as db, db:
            db.execute('CREATE TABLE IF NOT EXISTS packets (name TEXT PRIMARY KEY, body BLOB NOT NULL)')

    def send(self, name, packet):
        name = text(name)
        require(isinstance(packet, bytes) and 0 < len(packet) <= self.capacity, 'packet_exceeds_capacity')
        with closing(sqlite3.connect(self.path, isolation_level=None)) as db:
            db.execute('BEGIN IMMEDIATE')
            with db:
                prior = db.execute('SELECT body FROM packets WHERE name=?', (name,)).fetchone()
                require(prior is None or prior[0] == packet, 'packet_identity_conflict')
                if prior is None:
                    db.execute('INSERT INTO packets VALUES (?,?)', (name, packet))
        return {'name': name, 'bytes': len(packet), 'fingerprint': digest(packet.hex())}

    def receive(self, name):
        with closing(sqlite3.connect(self.path)) as db:
            entry = db.execute('SELECT body FROM packets WHERE name=?', (text(name),)).fetchone()
        return None if entry is None else entry[0]


def _intervals(busy):
    spans = []
    for start, end in busy:
        require(integer(start, 0) < integer(end, 0), 'invalid_occupancy')
        spans.append((start, end))
    return sorted(spans)


def _place(start, duration, intervals):
    for lo, hi in intervals:
        if lo < start + duration and start < hi:
            start = hi
    return start


def simulate(tick, direction, turnaround, frames, order, busy=()):
    """Replay a departure order against the half-duplex rules; legal by construction.

    frames maps each name to {'direction', 'duration'}; busy lists unfinished
    (start, end) occupancy. Turnarounds and waits are inserted, never skipped.
    """
    now = integer(tick, 0)
    require(direction in DIRECTIONS, 'invalid_direction')
    integer(turnaround, 1)
    intervals = _intervals(busy)
    steps, arrivals = [], {}
    for name in order:
        spec = frames[name]
        if spec['direction'] != direction:
            start = _place(now, turnaround, intervals)
            if start > now:
                steps.append({'kind': 'wait', 'start': now, 'end': start})
            steps.append({'kind': 'turnaround', 'start': start, 'end': start + turnaround})
            now = start + turnaround
            direction = spec['direction']
        start = _place(now, spec['duration'], intervals)
        if start > now:
            steps.append({'kind': 'wait', 'start': now, 'end': start})
        arrive = start + spec['duration']
        steps.append({'kind': 'frame', 'frame': name, 'start': start, 'end': arrive})
        arrivals[name] = arrive
        now = arrive
    return {'order': list(order), 'steps': steps, 'arrivals': arrivals}


def _dominates(left, right):
    earlier = [left['arrivals'][name] - right['arrivals'][name] for name in left['arrivals']]
    return all(delta <= 0 for delta in earlier) and any(delta < 0 for delta in earlier)


def plan(tick, direction, turnaround, frames, busy=()):
    """Every non-dominated legal schedule for the pending frames.

    frames maps each name to {'direction', 'duration', 'deadline'}. Each returned
    schedule carries its steps, real arrival ticks and per-frame on_time flags.
    """
    specs = {}
    for name, spec in frames.items():
        require(spec['direction'] in DIRECTIONS, 'invalid_direction')
        specs[text(name)] = {'direction': spec['direction'], 'duration': integer(spec['duration'], 1),
                             'deadline': integer(spec['deadline'], 0)}
    require(0 < len(specs) <= 8, 'plan_frame_count')
    front = []
    for order in permutations(sorted(specs)):
        candidate = simulate(tick, direction, turnaround, specs, order, busy)
        candidate['on_time'] = {name: candidate['arrivals'][name] <= specs[name]['deadline'] for name in specs}
        if any(existing['arrivals'] == candidate['arrivals'] for existing in front):
            continue
        if any(_dominates(existing, candidate) for existing in front):
            continue
        front = [existing for existing in front if not _dominates(candidate, existing)]
        front.append(candidate)
    return front


class HalfDuplex:
    """A persistent half-duplex endpoint: one direction at a time, real turnaround idling.

    Stored state wins over constructor arguments on reopen, so a cold-opened link
    keeps its tick, facing, configuration and every in-flight frame with the
    duration that was frozen at its departure.
    """

    DDL = """
    CREATE TABLE IF NOT EXISTS link (
        id INTEGER PRIMARY KEY CHECK(id=1), tick INTEGER NOT NULL,
        direction TEXT NOT NULL CHECK(direction IN ('down','up')),
        turnaround INTEGER NOT NULL, down_ticks INTEGER NOT NULL, up_ticks INTEGER NOT NULL
    );
    CREATE TABLE IF NOT EXISTS frames (
        name TEXT PRIMARY KEY, direction TEXT NOT NULL CHECK(direction IN ('down','up')),
        depart INTEGER NOT NULL, duration INTEGER NOT NULL, arrive INTEGER NOT NULL,
        packet BLOB, status TEXT NOT NULL CHECK(status IN ('inflight','arrived'))
    );
    CREATE TABLE IF NOT EXISTS occupancy (
        start INTEGER NOT NULL, end INTEGER NOT NULL,
        kind TEXT NOT NULL CHECK(kind IN ('frame','turnaround')), frame TEXT,
        PRIMARY KEY(start,end)
    );
    """

    def __init__(self, path, *, tick=0, direction='down', turnaround=1, down_ticks=1, up_ticks=1):
        self.path = str(path)
        with closing(sqlite3.connect(self.path)) as db, db:
            db.executescript(self.DDL)
            if db.execute('SELECT 1 FROM link WHERE id=1').fetchone() is None:
                require(direction in DIRECTIONS, 'invalid_direction')
                db.execute('INSERT INTO link VALUES (1,?,?,?,?,?)',
                           (integer(tick, 0), direction, integer(turnaround, 1),
                            integer(down_ticks, 1), integer(up_ticks, 1)))

    def _connect(self):
        db = sqlite3.connect(self.path, isolation_level=None)
        db.row_factory = sqlite3.Row
        return db

    def state(self):
        with closing(self._connect()) as db:
            row = db.execute('SELECT * FROM link WHERE id=1').fetchone()
        return {'tick': row['tick'], 'direction': row['direction'], 'turnaround': row['turnaround'],
                'down_ticks': row['down_ticks'], 'up_ticks': row['up_ticks']}

    def reconfigure(self, *, turnaround=None, down_ticks=None, up_ticks=None):
        """Change the cost of future work only; in-flight frames keep their frozen ticks."""
        changes = {}
        for key, value in (('turnaround', turnaround), ('down_ticks', down_ticks), ('up_ticks', up_ticks)):
            if value is not None:
                changes[key] = integer(value, 1)
        require(changes, 'nothing_to_reconfigure')
        with closing(self._connect()) as db:
            db.execute('BEGIN IMMEDIATE')
            with db:
                # Column names come from this function's fixed key set, not from callers.
                db.execute('UPDATE link SET ' + ', '.join(f'{key}=?' for key in changes) + ' WHERE id=1',
                           tuple(changes.values()))
        return self.state()

    @staticmethod
    def _require_free(db, start, end):
        require(db.execute('SELECT 1 FROM occupancy WHERE start<? AND ?<end LIMIT 1',
                           (end, start)).fetchone() is None, 'link_busy')

    def depart(self, name, direction, packet=None):
        name = text(name)
        require(direction in DIRECTIONS, 'invalid_direction')
        require(packet is None or isinstance(packet, bytes) and len(packet) > 0, 'invalid_packet')
        with closing(self._connect()) as db:
            db.execute('BEGIN IMMEDIATE')
            with db:
                link = db.execute('SELECT * FROM link WHERE id=1').fetchone()
                require(link['direction'] == direction, 'direction_mismatch', current=link['direction'])
                require(db.execute('SELECT 1 FROM frames WHERE name=?', (name,)).fetchone() is None,
                        'frame_name_used')
                now = link['tick']
                duration = link['down_ticks'] if direction == 'down' else link['up_ticks']
                arrive = now + duration
                self._require_free(db, now, arrive)
                db.execute('INSERT INTO occupancy VALUES (?,?,?,?)', (now, arrive, 'frame', name))
                db.execute('INSERT INTO frames VALUES (?,?,?,?,?,?,?)',
                           (name, direction, now, duration, arrive, packet, 'inflight'))
        return {'name': name, 'direction': direction, 'depart': now, 'duration': duration, 'arrive': arrive}

    def turnaround(self):
        with closing(self._connect()) as db:
            db.execute('BEGIN IMMEDIATE')
            with db:
                link = db.execute('SELECT * FROM link WHERE id=1').fetchone()
                now = link['tick']
                end = now + link['turnaround']
                self._require_free(db, now, end)
                facing = 'up' if link['direction'] == 'down' else 'down'
                db.execute('INSERT INTO occupancy VALUES (?,?,?,NULL)', (now, end, 'turnaround'))
                db.execute('UPDATE link SET direction=? WHERE id=1', (facing,))
        return {'direction': facing, 'start': now, 'end': end}

    def advance(self, to):
        to = integer(to, 0)
        with closing(self._connect()) as db:
            db.execute('BEGIN IMMEDIATE')
            with db:
                link = db.execute('SELECT * FROM link WHERE id=1').fetchone()
                require(to >= link['tick'], 'time_reversal')
                landed = db.execute("SELECT * FROM frames WHERE status='inflight' AND arrive<=? "
                                    'ORDER BY arrive, name', (to,)).fetchall()
                db.execute("UPDATE frames SET status='arrived' WHERE status='inflight' AND arrive<=?", (to,))
                db.execute('UPDATE link SET tick=? WHERE id=1', (to,))
        return [dict(row) for row in landed]

    def frame(self, name):
        with closing(self._connect()) as db:
            row = db.execute('SELECT * FROM frames WHERE name=?', (text(name),)).fetchone()
        return None if row is None else dict(row)

    def inflight(self):
        with closing(self._connect()) as db:
            return [dict(row) for row in
                    db.execute("SELECT * FROM frames WHERE status='inflight' ORDER BY arrive, name")]

    def unfinished(self):
        with closing(self._connect()) as db:
            return [(row['start'], row['end']) for row in
                    db.execute('SELECT start,end FROM occupancy WHERE end>? ORDER BY start',
                               (self.state()['tick'],))]

    def plan(self, frames):
        """Non-dominated schedules for frames {'direction', 'deadline'} at current config."""
        link = self.state()
        specs = {name: {'direction': spec['direction'], 'deadline': spec['deadline'],
                        'duration': link['down_ticks'] if spec['direction'] == 'down' else link['up_ticks']}
                 for name, spec in frames.items()}
        return plan(link['tick'], link['direction'], link['turnaround'], specs, busy=self.unfinished())
