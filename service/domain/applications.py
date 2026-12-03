"""Waitlist identity and ordered plot preferences."""
from dataclasses import dataclass
import json
import sqlite3

from .plots import bounded, flag, label

DDL = (
    """CREATE TABLE IF NOT EXISTS application(
        id TEXT PRIMARY KEY, garden TEXT NOT NULL, household TEXT NOT NULL,
        entered INTEGER NOT NULL, area INTEGER NOT NULL, accessible INTEGER NOT NULL,
        raised INTEGER NOT NULL, zones TEXT NOT NULL, state TEXT NOT NULL,
        revision INTEGER NOT NULL
    )""",
    """CREATE UNIQUE INDEX IF NOT EXISTS application_active_household
       ON application(garden,household) WHERE state IN ('waiting','housed')""",
    """CREATE INDEX IF NOT EXISTS application_waitlist ON application(garden,state,entered,id)""",
)


@dataclass(frozen=True)
class Application:
    id: str
    garden: str
    household: str
    entered: int
    area: int
    accessible: bool
    raised: bool
    zones: tuple[str, ...]
    state: str
    revision: int


def preferences(raw):
    if not isinstance(raw, list) or len(raw) > 15:
        raise ValueError("Select at most fifteen preferred zones")
    labels = [label(value) for value in raw]
    if len(set(labels)) != len(labels):
        raise ValueError("A preference cannot be listed twice")
    return tuple(labels)


def from_row(row):
    return Application(row["id"], row["garden"], row["household"], row["entered"], row["area"],
                       bool(row["accessible"]), bool(row["raised"]), tuple(json.loads(row["zones"])),
                       row["state"], row["revision"])


def get(db, identifier):
    row = db.execute("SELECT * FROM application WHERE id=?", (label(identifier),)).fetchone()
    return from_row(row) if row else None


def save(db, raw):
    identifier, garden, household = (label(raw[key]) for key in ("application", "garden", "household"))
    previous = get(db, identifier)
    base = bounded(raw.get("expected_revision", 0), 0, 10**9)
    if base != (previous.revision if previous else 0):
        raise ValueError("Application revision changed")
    if previous and (previous.garden, previous.household, previous.state) != (garden, household, "waiting"):
        raise ValueError("Only waiting applicants can edit preferences")
    entered = bounded(raw["entered"], 0, 10**9)
    if previous and previous.entered != entered:
        raise ValueError("Waitlist entry time is immutable")
    area = bounded(raw.get("minimum_area", 1), 1, 1000)
    accessible, raised = flag(raw.get("accessible", False)), flag(raw.get("raised", False))
    zones = preferences(raw.get("zones", []))
    db.execute(
        """INSERT INTO application VALUES(?,?,?,?,?,?,?,?,'waiting',?)
           ON CONFLICT(id) DO UPDATE SET area=excluded.area, accessible=excluded.accessible,
               raised=excluded.raised,zones=excluded.zones,revision=excluded.revision""",
        (identifier, garden, household, entered, area, accessible, raised, json.dumps(zones), base + 1),
    )
    return get(db, identifier)


def enroll_batch(db, rows):
    if not isinstance(rows, list) or not 1 <= len(rows) <= 250:
        raise ValueError("Enrollment batch must contain 1–250 applications")
    accepted, rejected = [], []
    for index, entry in enumerate(rows):
        try:
            candidate = save(db, entry)
        except (ValueError, KeyError, TypeError) as exc:
            rejected.append({"row": index, "reason": str(exc)})
        except sqlite3.IntegrityError:
            rejected.append({"row": index, "reason": "household_already_enrolled"})
        else:
            accepted.append({"application": candidate.id, "revision": candidate.revision})
    return {"accepted": accepted, "rejected": rejected}


def waiting(db, garden, now):
    rows = db.execute(
        """SELECT * FROM application WHERE garden=? AND state='waiting' AND entered<=?
           ORDER BY entered,id""", (label(garden), bounded(now, 0, 10**9)),
    )
    return [from_row(row) for row in rows]


def change_state(db, identifier, current, next_state):
    transitions = {"waiting": {"withdrawn", "housed"}, "housed": {"withdrawn"}}
    if next_state not in transitions.get(current, set()):
        raise ValueError("Invalid waitlist transition")
    updated = db.execute("UPDATE application SET state=?,revision=revision+1 WHERE id=? AND state=?",
                         (next_state, label(identifier), current))
    if updated.rowcount != 1:
        raise ValueError("Application state changed")
    return get(db, identifier)


def queue_statistics(db, garden, now):
    records = waiting(db, garden, now)
    return {
        "garden": garden, "as_of": now, "waiting": len(records),
        "oldest_wait": max((now - row.entered for row in records), default=0),
        "accessible_need": sum(row.accessible for row in records),
        "raised_need": sum(row.raised for row in records),
    }


def visible_application(value):
    return {"application": value.id, "garden": value.garden, "entered": value.entered,
            "minimum_area": value.area, "accessible": value.accessible, "raised": value.raised,
            "zones": list(value.zones), "state": value.state, "revision": value.revision}


def waitlist_bands(db, garden, now, boundaries):
    if not isinstance(boundaries, list) or len(boundaries) > 20:
        raise ValueError("At most 20 age boundaries are permitted")
    ordered = sorted({bounded(value, 1, 10**9) for value in boundaries})
    counts = [0] * (len(ordered) + 1)
    accessibility = [0] * len(counts)
    for person in waiting(db, garden, now):
        elapsed = now - person.entered
        index = next((i for i, bound in enumerate(ordered) if elapsed < bound), len(ordered))
        counts[index] += 1
        accessibility[index] += person.accessible
    ends = [*ordered, None]
    starts = [0, *ordered]
    return {"garden": garden, "as_of": now, "bands": [
        {"start": start, "end": end, "waiting": total, "accessibility_need": access}
        for start, end, total, access in zip(starts, ends, counts, accessibility)
    ]}
