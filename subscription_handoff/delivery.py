"""Partition ownership, generation-stamped delivery attempts and late acknowledgments."""

import json

from . import history
from .engine import integer, one, require, rows, text


DDL = """
CREATE TABLE IF NOT EXISTS members (
    subscription TEXT, member TEXT, retired INTEGER NOT NULL, receipt TEXT NOT NULL,
    PRIMARY KEY(subscription,member)
);
CREATE TABLE IF NOT EXISTS assignments (
    subscription TEXT, partition TEXT REFERENCES partitions(partition), member TEXT NOT NULL,
    generation INTEGER NOT NULL, version INTEGER NOT NULL, covered INTEGER NOT NULL, receipt TEXT NOT NULL,
    FOREIGN KEY(subscription,member) REFERENCES members(subscription,member), PRIMARY KEY(subscription,partition)
);
CREATE TABLE IF NOT EXISTS transfers (
    transfer TEXT PRIMARY KEY, subscription TEXT NOT NULL, partition TEXT NOT NULL, from_member TEXT NOT NULL,
    to_member TEXT NOT NULL, generation INTEGER NOT NULL,
    status TEXT NOT NULL CHECK(status IN ('offered','taken','cancelled')), receipt TEXT NOT NULL, closed_by TEXT
);
CREATE UNIQUE INDEX IF NOT EXISTS offered_partition ON transfers(subscription,partition) WHERE status='offered';
CREATE TABLE IF NOT EXISTS attempts (
    attempt TEXT PRIMARY KEY, subscription TEXT NOT NULL, partition TEXT NOT NULL, offset INTEGER NOT NULL,
    version INTEGER NOT NULL, generation INTEGER NOT NULL, member TEXT NOT NULL, record_hash TEXT NOT NULL,
    attempt_no INTEGER NOT NULL, status TEXT NOT NULL CHECK(status IN ('inflight','requeued','acked','retired')),
    receipt TEXT NOT NULL, closed_by TEXT
);
CREATE INDEX IF NOT EXISTS attempt_item ON attempts(subscription,partition,version,offset,attempt_no);
CREATE TABLE IF NOT EXISTS acknowledgments (
    subscription TEXT, partition TEXT, version INTEGER, offset INTEGER, record_hash TEXT NOT NULL,
    attempt TEXT REFERENCES attempts(attempt), receipt TEXT NOT NULL,
    PRIMARY KEY(subscription,partition,version,offset)
);
"""


def member(db, subscription, identifier):
    result = one(db, "SELECT * FROM members WHERE subscription=? AND member=?", (subscription, text(identifier)),
                 "unknown_member")
    require(not result["retired"], "member_retired")
    return result["member"]


def join(db, body, receipt):
    sub, who = text(body["subscription"]), text(body["member"])
    require(db.execute("SELECT 1 FROM members WHERE subscription=? AND member=?", (sub, who)).fetchone() is None,
            "member_identity_used")
    db.execute("INSERT INTO members VALUES (?,?,0,?)", (sub, who, receipt))
    return {"status": "member_joined", "member": who}


def retire(db, body, receipt):
    sub = text(body["subscription"])
    who = member(db, sub, body["member"])
    blocked = db.execute("SELECT 1 FROM assignments WHERE subscription=? AND member=? UNION ALL "
                         "SELECT 1 FROM transfers WHERE subscription=? AND to_member=? AND status='offered'",
                         (sub, who, sub, who)).fetchone()
    require(blocked is None, "member_has_partition_obligation")
    db.execute("UPDATE members SET retired=1 WHERE subscription=? AND member=?", (sub, who))
    return {"status": "member_retired", "member": who}


def get_assignment(db, sub, partition):
    return one(db, "SELECT * FROM assignments WHERE subscription=? AND partition=?", (text(sub), text(partition)),
               "unassigned_partition")


def all_assignments(db, sub):
    return rows(db, "SELECT * FROM assignments WHERE subscription=? ORDER BY partition", (sub,))


def outstanding(db, assignment):
    return db.execute("SELECT * FROM transfers WHERE subscription=? AND partition=? AND status='offered'",
                      (assignment["subscription"], assignment["partition"])).fetchone()


def assign(db, body, receipt):
    sub, partition = text(body["subscription"]), history.part(db, body["partition"])["partition"]
    who = member(db, sub, body["member"])
    version = history.get_filter(db, sub, body["version"])["version"]
    current = all_assignments(db, sub)
    require(all(row["partition"] != partition for row in current), "partition_already_assigned")
    require(all(row["version"] == version for row in current), "assignment_filter_split")
    db.execute("INSERT INTO assignments VALUES (?,?,?,1,?,0,?)", (sub, partition, who, version, receipt))
    return {"status": "partition_assigned", "generation": 1, "version": version}


def owner(assignment, who, generation):
    require(assignment["member"] == text(who) and assignment["generation"] == integer(generation, 1),
            "stale_partition_owner", current=assignment["generation"])


def offer(db, body, receipt):
    assignment = get_assignment(db, body["subscription"], body["partition"])
    owner(assignment, body["member"], body["generation"])
    sub, partition = assignment["subscription"], assignment["partition"]
    target = member(db, sub, body["to"])
    require(target != assignment["member"], "transfer_same_owner")
    require(outstanding(db, assignment) is None, "transfer_already_open")
    db.execute("INSERT INTO transfers VALUES (?,?,?,?,?,?,'offered',?,NULL)",
               (receipt, sub, partition, assignment["member"], target, assignment["generation"], receipt))
    return {"status": "partition_draining", "transfer": receipt}


def get_transfer(db, body):
    transfer = one(db, "SELECT * FROM transfers WHERE transfer=?", (text(body["transfer"]),), "unknown_transfer")
    require(transfer["status"] == "offered", "transfer_not_open")
    assignment = get_assignment(db, transfer["subscription"], transfer["partition"])
    owner(assignment, transfer["from_member"], transfer["generation"])
    return transfer, assignment


def cancel(db, body, receipt):
    transfer, assignment = get_transfer(db, body)
    owner(assignment, body["member"], body["generation"])
    db.execute("UPDATE transfers SET status='cancelled',closed_by=? WHERE transfer=?", (receipt, transfer["transfer"]))
    return {"status": "transfer_cancelled", "generation": assignment["generation"]}


def accept(db, body, receipt):
    transfer, assignment = get_transfer(db, body)
    sub, partition = assignment["subscription"], assignment["partition"]
    target = member(db, sub, body["member"])
    require(target == transfer["to_member"], "wrong_transfer_target")
    previous = assignment["generation"]
    generation = integer(previous + 1, 1)
    inflight = rows(db, "SELECT attempt,offset FROM attempts WHERE subscription=? AND partition=? AND generation=? "
                    "AND status='inflight' ORDER BY offset, attempt", (sub, partition, previous))
    db.executemany("UPDATE attempts SET status='requeued',closed_by=? WHERE attempt=?",
                   [(receipt, row["attempt"]) for row in inflight])
    db.execute("UPDATE assignments SET member=?,generation=? WHERE subscription=? AND partition=?",
               (target, generation, sub, partition))
    db.execute("UPDATE transfers SET status='taken',closed_by=? WHERE transfer=?", (receipt, transfer["transfer"]))
    return {"status": "partition_transferred", "generation": generation, "requeued": [dict(row) for row in inflight]}


def claim_version(db, body, receipt, assignment, version, *, baseline):
    owner(assignment, body["member"], body["generation"])
    require(outstanding(db, assignment) is None, "partition_is_draining")
    sub, partition = assignment["subscription"], assignment["partition"]
    offset = integer(body["offset"], 1)
    require(offset > baseline, "already_in_checkpoint")
    require(offset <= history.part(db, partition)["sealed"], "offset_above_watermark")
    record = history.record_at(db, partition, offset)
    require(record is not None and record["evicted_by"] is None, "record_not_deliverable")
    filt = history.get_filter(db, sub, version)
    require(history.matches(json.loads(filt["predicate"]), json.loads(record["headers"])), "record_excluded_by_filter")
    key = (sub, partition, version, offset)
    prev = db.execute("SELECT * FROM attempts WHERE subscription=? AND partition=? AND version=? AND offset=? "
                      "ORDER BY attempt_no DESC LIMIT 1", key).fetchone()
    require(prev is None or prev["status"] == "requeued", "item_already_inflight_or_acked")
    attempt_no = prev["attempt_no"] + 1 if prev else 1
    db.execute("INSERT INTO attempts VALUES (?,?,?,?,?,?,?,?,?,'inflight',?,NULL)",
               (receipt, sub, partition, offset, version, assignment["generation"], assignment["member"],
                record["hash"], attempt_no, receipt))
    return {"status": "redelivered" if prev else "dispatched", "attempt": receipt, "attempt_no": attempt_no,
            "payload": json.loads(record["payload"]), "record_hash": record["hash"], "version": version}


def claim(db, body, receipt):
    assignment = get_assignment(db, body["subscription"], body["partition"])
    return claim_version(db, body, receipt, assignment, assignment["version"], baseline=assignment["covered"])


def ack(db, body, receipt):
    attempt = one(db, "SELECT * FROM attempts WHERE attempt=?", (text(body["attempt"]),), "unknown_attempt")
    sub, partition = attempt["subscription"], attempt["partition"]
    assignment = get_assignment(db, sub, partition)
    owner(assignment, body["member"], body["generation"])
    require(attempt["generation"] == assignment["generation"] and attempt["member"] == assignment["member"],
            "stale_attempt_generation")
    require(attempt["status"] == "inflight", "attempt_not_inflight")
    require(body["hash"] == attempt["record_hash"], "ack_hash_mismatch")
    db.execute("INSERT INTO acknowledgments VALUES (?,?,?,?,?,?,?)",
               (sub, partition, attempt["version"], attempt["offset"], attempt["record_hash"], attempt["attempt"], receipt))
    db.execute("UPDATE attempts SET status='acked',closed_by=? WHERE attempt=?", (receipt, attempt["attempt"]))
    return {"status": "acknowledged", "offset": attempt["offset"], "version": attempt["version"]}


ACTIONS = {"join": join, "retire": retire, "assign": assign, "offer": offer, "cancel_transfer": cancel,
           "take": accept, "claim": claim, "ack": ack}
