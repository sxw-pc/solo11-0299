"""Filter revisions and broker evidence with explicit offset absence semantics."""

import json

from .engine import digest, encode, integer, one, require, rows, text


DDL = """
CREATE TABLE IF NOT EXISTS partitions (
    partition TEXT PRIMARY KEY, sealed INTEGER NOT NULL, receipt TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS filter_versions (
    subscription TEXT, version INTEGER, predicate TEXT NOT NULL, hash TEXT NOT NULL, receipt TEXT NOT NULL,
    PRIMARY KEY(subscription,version)
);
CREATE TABLE IF NOT EXISTS records (
    partition TEXT REFERENCES partitions(partition), offset INTEGER, headers TEXT NOT NULL,
    payload TEXT, hash TEXT NOT NULL, receipt TEXT NOT NULL, evicted_by TEXT, PRIMARY KEY(partition,offset)
);
CREATE TABLE IF NOT EXISTS gaps (
    partition TEXT REFERENCES partitions(partition), lo INTEGER, hi INTEGER NOT NULL,
    reason TEXT NOT NULL CHECK(reason IN ('vacant','opaque')), receipt TEXT NOT NULL, PRIMARY KEY(partition,lo)
);
CREATE TABLE IF NOT EXISTS watermarks (
    partition TEXT REFERENCES partitions(partition), sealed INTEGER, receipt TEXT NOT NULL,
    PRIMARY KEY(partition,sealed)
);
"""


def part(db, identifier):
    return one(db, "SELECT * FROM partitions WHERE partition=?", (text(identifier),), "unknown_partition")


def get_filter(db, subscription, version):
    return one(db, "SELECT * FROM filter_versions WHERE subscription=? AND version=?",
               (text(subscription), integer(version, 1)), "unknown_filter")


def labels(value):
    require(isinstance(value, dict) and len(value) <= 32, "invalid_headers")
    return {text(k): text(v) for k, v in value.items()}


def compile_filter(value):
    require(isinstance(value, list) and len(value) <= 32, "invalid_predicate")
    clauses = sorted({encode(labels(clause)) for clause in value})
    terms = [json.loads(clause) for clause in clauses]
    # Remove any conjunction that is already covered by a broader conjunction.
    return [term for term in terms if not any(other.items() < term.items() for other in terms)]


def matches(clauses, headers):
    return any(all(headers.get(name) == value for name, value in clause.items()) for clause in clauses)


def declare_filter(db, body, receipt):
    sub, version = text(body["subscription"]), integer(body["version"], 1)
    high = db.execute("SELECT MAX(version) FROM filter_versions WHERE subscription=?", (sub,)).fetchone()[0]
    require(high is None or version > high, "non_increasing_filter_version")
    filt = compile_filter(body["any"])
    fingerprint = digest(filt)
    db.execute("INSERT INTO filter_versions VALUES (?,?,?,?,?)", (sub, version, encode(filt), fingerprint, receipt))
    return {"status": "filter_declared", "version": version, "filter_hash": fingerprint, "clauses": filt}


def declare_partition(db, body, receipt):
    identifier = text(body["partition"])
    require(db.execute("SELECT 1 FROM partitions WHERE partition=?", (identifier,)).fetchone() is None,
            "partition_exists")
    db.execute("INSERT INTO partitions VALUES (?,0,?)", (identifier, receipt))
    return {"status": "partition_declared", "partition": identifier}


def record_at(db, partition, offset):
    return db.execute("SELECT * FROM records WHERE partition=? AND offset=?", (partition, offset)).fetchone()


def gap_at(db, partition, offset):
    return db.execute("SELECT * FROM gaps WHERE partition=? AND lo<=? AND hi>=? ORDER BY lo DESC LIMIT 1",
                      (partition, offset, offset)).fetchone()


def publish(db, body, receipt):
    partition = part(db, body["partition"])["partition"]
    offset = integer(body["offset"], 1)
    require(record_at(db, partition, offset) is None, "immutable_offset")
    require(gap_at(db, partition, offset) is None, "offset_reserved_by_gap")
    headers = labels(body["headers"])
    payload = body["payload"]
    fingerprint = digest([partition, offset, headers, payload])
    db.execute("INSERT INTO records VALUES (?,?,?,?,?,?,NULL)", (partition, offset, encode(headers), encode(payload),
               fingerprint, receipt))
    return {"status": "record_observed", "offset": offset, "record_hash": fingerprint}


def mark_gap(db, body, receipt):
    partition = part(db, body["partition"])["partition"]
    lo, hi, reason = integer(body["lo"], 1), integer(body["hi"], 1), body["reason"]
    require(lo <= hi and reason in ("vacant", "opaque"), "invalid_gap")
    require(db.execute("SELECT 1 FROM records WHERE partition=? AND offset BETWEEN ? AND ? LIMIT 1",
                       (partition, lo, hi)).fetchone() is None, "gap_over_observed_record")
    require(db.execute("SELECT 1 FROM gaps WHERE partition=? AND lo<=? AND hi>=? LIMIT 1",
                       (partition, hi, lo)).fetchone() is None, "overlapping_gap")
    db.execute("INSERT INTO gaps VALUES (?,?,?,?,?)", (partition, lo, hi, reason, receipt))
    return {"status": "gap_proven" if reason == "vacant" else "gap_opaque", "bounds": [lo, hi]}


def evict(db, body, receipt):
    partition, offset = text(body["partition"]), integer(body["offset"], 1)
    record = record_at(db, partition, offset)
    require(record is not None and record["evicted_by"] is None, "payload_unavailable")
    require(body["hash"] == record["hash"], "eviction_hash_mismatch")
    db.execute("UPDATE records SET payload=NULL, evicted_by=? WHERE partition=? AND offset=?",
               (receipt, partition, offset))
    return {"status": "headers_retained", "offset": offset, "record_hash": record["hash"]}


def seal(db, body, receipt):
    partition = part(db, body["partition"])
    high = integer(body["sealed"], 1)
    require(high > partition["sealed"], "watermark_not_advancing")
    db.execute("UPDATE partitions SET sealed=? WHERE partition=?", (high, partition["partition"]))
    db.execute("INSERT INTO watermarks VALUES (?,?,?)", (partition["partition"], high, receipt))
    return {"status": "watermark_recorded", "sealed": high}


def span(db, partition, high):
    observed = {row["offset"]: row for row in rows(db, "SELECT * FROM records WHERE partition=? AND offset<=?",
                                                   (partition, high))}
    gaps = iter(rows(db, "SELECT * FROM gaps WHERE partition=? AND lo<=? ORDER BY lo", (partition, high)))
    gap = next(gaps, None)
    for offset in range(1, high + 1):
        while gap is not None and gap["hi"] < offset:
            gap = next(gaps, None)
        yield offset, observed.get(offset), gap if gap is not None and gap["lo"] <= offset else None


ACTIONS = {"partition": declare_partition, "filter": declare_filter, "publish": publish, "gap": mark_gap,
           "evict": evict, "seal": seal}
