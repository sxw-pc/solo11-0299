"""Check filter-relative completeness and promote a pinned multi-partition cutover."""

import json

from . import coverage, delivery, history
from .engine import digest, encode, integer, one, require, text


MAX_SCOPE = 20000
DDL = """
CREATE TABLE IF NOT EXISTS migrations (
    job TEXT PRIMARY KEY, subscription TEXT NOT NULL, previous INTEGER NOT NULL, target INTEGER NOT NULL,
    scope TEXT NOT NULL, status TEXT NOT NULL CHECK(status IN ('open','cancelled','applied')),
    receipt TEXT NOT NULL, closed_by TEXT
);
CREATE UNIQUE INDEX IF NOT EXISTS open_migration ON migrations(subscription) WHERE status='open';
CREATE TABLE IF NOT EXISTS checkpoints (
    checkpoint TEXT PRIMARY KEY, job TEXT REFERENCES migrations(job), evidence TEXT NOT NULL,
    fingerprint TEXT NOT NULL, complete INTEGER NOT NULL, receipt TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS certificates (
    certificate TEXT PRIMARY KEY, job TEXT REFERENCES migrations(job), checkpoint TEXT REFERENCES checkpoints(checkpoint),
    fingerprint TEXT NOT NULL, receipt TEXT NOT NULL
);
"""


def get_job(db, identifier):
    return one(db, "SELECT * FROM migrations WHERE job=?", (text(identifier),), "unknown_migration")


def open_job(db, body, receipt):
    sub, previous, target = text(body["subscription"]), integer(body["previous"], 1), integer(body["target"], 1)
    require(target > previous, "target_not_newer")
    supplied = body["scope"]
    require(isinstance(supplied, dict) and 0 < len(supplied) <= 64, "invalid_scope")
    scope = {text(key): {"sealed": integer(item["sealed"]), "generation": integer(item["generation"], 1)}
             for key, item in supplied.items()}
    require(sum(item["sealed"] for item in scope.values()) <= MAX_SCOPE, "coverage_budget_exceeded")
    require(db.execute("SELECT 1 FROM migrations WHERE subscription=? AND status='open'", (sub,)).fetchone()
            is None, "migration_already_open")
    db.execute("INSERT INTO migrations VALUES (?,?,?,?,?,'open',?,NULL)", (receipt, sub, previous, target, encode(scope), receipt))
    return {"status": "migration_open", "job": receipt, "scope": scope}


def require_open(job):
    require(job["status"] == "open", "migration_not_open")


def cancel(db, body, receipt):
    job = get_job(db, body["job"])
    require_open(job)
    cursors = db.execute("UPDATE attempts SET status='requeued',closed_by=? WHERE subscription=? AND version=? "
                         "AND status='inflight' AND EXISTS (SELECT 1 FROM assignments a WHERE "
                         "a.subscription=attempts.subscription AND a.partition=attempts.partition AND a.version<?)",
                         (receipt, job["subscription"], job["target"], job["target"]))
    db.execute("UPDATE migrations SET status='cancelled',closed_by=? WHERE job=?", (receipt, job["job"]))
    return {"status": "migration_cancelled", "requeued": cursors.rowcount}


def bindings(db, job):
    scope = json.loads(job["scope"])
    assignments = {row["partition"]: row for row in delivery.all_assignments(db, job["subscription"])}
    require(set(scope) == set(assignments), "partition_scope_changed", actual=sorted(assignments))
    for part, expected in scope.items():
        row = assignments[part]
        require(row["version"] == job["previous"] and row["generation"] == expected["generation"],
                "cutover_binding_changed", partition=part)
        require(delivery.outstanding(db, row) is None, "cutover_partition_draining", partition=part)
        require(history.part(db, part)["sealed"] == expected["sealed"], "cutover_watermark_changed", partition=part)
    return scope, assignments


def replay_claim(db, body, receipt):
    job = get_job(db, body["job"])
    require_open(job)
    scope, assignments = bindings(db, job)
    partition, offset = text(body["partition"]), integer(body["offset"], 1)
    require(partition in scope and offset <= scope[partition]["sealed"], "outside_replay_scope")
    record = history.record_at(db, partition, offset)
    require(record is not None, "record_not_deliverable")
    old = history.get_filter(db, job["subscription"], job["previous"])
    require(not history.matches(json.loads(old["predicate"]), json.loads(record["headers"])),
            "offset_owned_by_active_filter")
    return delivery.claim_version(db, body, receipt, assignments[partition], job["target"], baseline=0)


def prior_proof(db, job):
    head = db.execute("""
        SELECT p.evidence FROM migrations m JOIN certificates c ON c.receipt=m.closed_by
        JOIN checkpoints p ON p.checkpoint=c.checkpoint
        WHERE m.subscription=? AND m.target=? AND m.status='applied'
    """, (job["subscription"], job["previous"])).fetchone()
    if head is None:
        return {}
    return {part: {x["offset"]: x for x in proof["witnesses"]}
            for part, proof in json.loads(head["evidence"])["partitions"].items()}


def evidence_for(db, job):
    scope, _ = bindings(db, job)
    sub = job["subscription"]
    old = history.get_filter(db, sub, job["previous"])
    new = history.get_filter(db, sub, job["target"])
    ancestry = prior_proof(db, job)
    return {"job": job["job"], "filters": [old["hash"], new["hash"]], "scope": scope,
            "partitions": {partition: coverage.scan(db, sub, partition, spec["sealed"], old, new,
                                                   ancestry.get(partition, {}))
                           for partition, spec in scope.items()}}


def checkpoint(db, body, receipt):
    job = get_job(db, body["job"])
    require_open(job)
    evidence = evidence_for(db, job)
    summaries = {part: view["spans"] for part, view in evidence["partitions"].items()}
    complete = all(set(proof["counts"]) <= coverage.PASSING for proof in evidence["partitions"].values())
    fingerprint = digest(evidence)
    db.execute("INSERT INTO checkpoints VALUES (?,?,?,?,?,?)", (receipt, job["job"], encode(evidence), fingerprint,
                                                               int(complete), receipt))
    return {"status": "coverage_complete" if complete else "coverage_blocked", "checkpoint": receipt,
            "fingerprint": fingerprint, "spans": summaries}


def certify(db, body, receipt):
    proof = one(db, "SELECT * FROM checkpoints WHERE checkpoint=?", (text(body["checkpoint"]),), "unknown_checkpoint")
    job = get_job(db, proof["job"])
    require_open(job)
    require(proof["complete"], "coverage_incomplete")
    require(proof["fingerprint"] == digest(evidence_for(db, job)), "checkpoint_evidence_changed")
    fingerprint = digest([job["job"], proof["checkpoint"], proof["fingerprint"]])
    db.execute("INSERT INTO certificates VALUES (?,?,?,?,?)", (receipt, job["job"], proof["checkpoint"], fingerprint, receipt))
    return {"status": "cutover_certified", "certificate": receipt, "certificate_hash": fingerprint}


def promote(db, body, receipt):
    cert = one(db, "SELECT * FROM certificates WHERE certificate=?", (text(body["certificate"]),), "unknown_certificate")
    job = get_job(db, cert["job"])
    require_open(job)
    proof = one(db, "SELECT * FROM checkpoints WHERE checkpoint=?", (cert["checkpoint"],), "unknown_checkpoint")
    require(cert["fingerprint"] == body["hash"], "certificate_binding_mismatch")
    evidence = evidence_for(db, job)
    require(proof["fingerprint"] == digest(evidence), "checkpoint_evidence_changed")
    changed = {}
    for partition, item in evidence["scope"].items():
        generation = integer(item["generation"] + 1, 1)
        db.execute("UPDATE assignments SET version=?, generation=?, covered=? WHERE subscription=? AND partition=?",
                   (job["target"], generation, item["sealed"], job["subscription"], partition))
        db.execute("UPDATE attempts SET status='retired',closed_by=? WHERE subscription=? AND partition=? "
                   "AND status IN ('inflight','requeued') AND version IN (?,?)",
                   (receipt, job["subscription"], partition, job["previous"], job["target"]))
        changed[partition] = {"generation": generation, "covered": item["sealed"]}
    db.execute("UPDATE migrations SET status='applied',closed_by=? WHERE job=?", (cert["certificate"], job["job"]))
    return {"status": "filter_cutover_applied", "version": job["target"], "partitions": changed}


ACTIONS = {"open_migration": open_job, "cancel_migration": cancel, "replay_claim": replay_claim,
           "checkpoint": checkpoint, "certify": certify, "promote": promote}
