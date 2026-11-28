"""Materialize delivery receipts as inspectable packets on a local simulated transport."""

import json
import sqlite3
from contextlib import closing

from .engine import digest, encode, integer, require, text


def pack(subscription, partition, dispatch):
    require(dispatch['ok'] and dispatch['status'] in ('dispatched', 'redelivered'), 'transport_requires_dispatch')
    return encode({'subscription': text(subscription), 'partition': text(partition), 'dispatch': dispatch}).encode('utf8')


def unpack(packet):
    body = json.loads(packet.decode('utf8'))
    require(pack(body['subscription'], body['partition'], body['dispatch']) == packet, 'invalid_packet')
    return body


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
