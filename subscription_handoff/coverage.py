"""Build offset witnesses, including missing, inaccessible and reusable evidence."""

from collections import Counter
import json

from . import history
from .engine import rows


PASSING = {"vacant", "excluded", "acknowledged", "inherited"}
DELIVERY = {"acknowledged", "inherited"}


def ack_map(db, subscription, partition, versions, high):
    return {(row["version"], row["offset"]): row for row in rows(db, """
        SELECT * FROM acknowledgments WHERE subscription=? AND partition=? AND version IN (?,?) AND offset<=?
    """, (subscription, partition, *versions, high))}


def summarize(witnesses):
    spans = []
    for item in witnesses:
        offset, status = item["offset"], item["status"]
        if spans and spans[-1]["status"] == status:
            spans[-1]["hi"] = offset
        else:
            spans.append({"lo": offset, "hi": offset, "status": status})
    return spans


def scan(db, subscription, partition, bound, old, new, ancestry):
    previous, current = json.loads(old["predicate"]), json.loads(new["predicate"])
    acknowledgments = ack_map(db, subscription, partition, (old["version"], new["version"]), bound)
    evidence = []
    for offset, record, gap in history.span(db, partition, bound):
        item = {"offset": offset}
        classify(item, record, gap, previous, current, old, new, acknowledgments, ancestry)
        evidence.append(item)
    return {"witnesses": evidence, "spans": summarize(evidence),
            "counts": dict(Counter(item["status"] for item in evidence))}


def classify(item, record, gap, previous, current, old, new, acknowledgments, ancestry):
    offset = item["offset"]
    if record is None:
        item.update(status=gap["reason"] if gap else "unobserved", evidence=gap["receipt"] if gap else None)
        return
    item.update(record_hash=record["hash"], source=record["receipt"])
    headers = json.loads(record["headers"])
    if not history.matches(current, headers):
        item["status"] = "excluded"
        return
    old_matches = history.matches(previous, headers)
    old_ack = acknowledgments.get((old["version"], offset)) if old_matches else None
    new_ack = acknowledgments.get((new["version"], offset))
    for ack, status in ((new_ack, "acknowledged"), (old_ack, "inherited")):
        if ack is not None and ack["record_hash"] == record["hash"]:
            item.update(status=status, evidence=ack["receipt"], evidence_version=ack["version"])
            return
    prior = ancestry.get(offset)
    if old_matches and prior and prior["status"] in DELIVERY and prior["record_hash"] == record["hash"]:
        item.update(status="inherited", evidence=prior["evidence"], evidence_version=prior["evidence_version"])
        return
    item["status"] = ("matching_payload_evicted" if record["evicted_by"] is not None else
                      "awaiting_active_ack" if old_matches else "awaiting_replay_ack")
