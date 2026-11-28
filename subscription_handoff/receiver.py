"""Apply a delivered maintenance command to an independently durable local receiver."""

import json
import sqlite3
from contextlib import closing

from .engine import digest, encode, integer, require, text


class Receiver:
    def __init__(self, path):
        self.path = path
        with closing(sqlite3.connect(path)) as db, db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS counters (
                    name TEXT PRIMARY KEY, value INTEGER NOT NULL
                );
                CREATE TABLE IF NOT EXISTS applied (
                    subscription TEXT NOT NULL, partition TEXT NOT NULL, attempt TEXT NOT NULL,
                    fingerprint TEXT NOT NULL, result TEXT NOT NULL,
                    PRIMARY KEY (subscription, partition, attempt)
                );
            """)

    def apply(self, subscription, partition, dispatch):
        subscription, partition = text(subscription), text(partition)
        require(dispatch.get('ok') is True and dispatch['status'] in ('dispatched', 'redelivered'),
                'receiver_needs_dispatch')
        attempt, record_hash = text(dispatch['attempt']), text(dispatch['record_hash'])
        command = dispatch['payload']
        name, increment = text(command['counter']), integer(command['increment'], 1)
        fingerprint = digest([record_hash, command])
        with closing(sqlite3.connect(self.path, isolation_level=None)) as db:
            db.execute('BEGIN IMMEDIATE')
            with db:
                identity = (subscription, partition, attempt)
                old = db.execute('SELECT fingerprint, result FROM applied WHERE subscription=? AND partition=? '
                                 'AND attempt=?', identity).fetchone()
                if old:
                    require(old[0] == fingerprint, 'receiver_attempt_conflict')
                    return json.loads(old[1])
                db.execute('INSERT INTO counters VALUES (?,?) ON CONFLICT(name) DO UPDATE SET value=value+excluded.value',
                           (name, increment))
                value = db.execute('SELECT value FROM counters WHERE name=?', (name,)).fetchone()[0]
                result = {'attempt': attempt, 'record_hash': record_hash, 'counter': name, 'value': value}
                db.execute('INSERT INTO applied VALUES (?,?,?,?,?)', (*identity, fingerprint, encode(result)))
                return result

    def counters(self):
        with closing(sqlite3.connect(self.path)) as db:
            return dict(db.execute('SELECT name,value FROM counters ORDER BY name'))
