"""Expiring invitations with capacity reservation and version guards."""
from hashlib import sha256

from . import applications, plots

DDL = (
    """CREATE TABLE IF NOT EXISTS invitation(
        id TEXT PRIMARY KEY, round_id TEXT NOT NULL REFERENCES allocation_round(round_id),
        applicant TEXT NOT NULL REFERENCES application(id), application_revision INTEGER NOT NULL,
        plot TEXT NOT NULL REFERENCES plot(id), plot_generation INTEGER NOT NULL,
        offered_at INTEGER NOT NULL, expires INTEGER NOT NULL, state TEXT NOT NULL
    )""",
    """CREATE UNIQUE INDEX IF NOT EXISTS invitation_pending_plot
       ON invitation(plot) WHERE state='pending'""",
    """CREATE UNIQUE INDEX IF NOT EXISTS invitation_pending_applicant
       ON invitation(applicant) WHERE state='pending'""",
    """CREATE TABLE IF NOT EXISTS invitation_event(
        sequence INTEGER PRIMARY KEY, invitation TEXT NOT NULL REFERENCES invitation(id),
        at INTEGER NOT NULL, state TEXT NOT NULL, reason TEXT NOT NULL
    )""",
)


def record(db, identity):
    row = db.execute("SELECT * FROM invitation WHERE id=?", (plots.label(identity),)).fetchone()
    return dict(row) if row else None


def move(db, identity, state, at, reason):
    updated = db.execute("UPDATE invitation SET state=? WHERE id=? AND state='pending'",
                         (state, identity))
    if updated.rowcount != 1:
        raise ValueError("Invitation has already been resolved")
    db.execute("INSERT INTO invitation_event(invitation,at,state,reason) VALUES(?,?,?,?)",
               (identity, at, state, reason))


def release_expired(db, now):
    expired = [row["id"] for row in db.execute(
        """SELECT id FROM invitation WHERE expires<=? AND state='pending'
           ORDER BY expires,id""", (now,),
    )]
    for identity in expired:
        move(db, identity, "expired", now, "response_deadline")
    return expired


def invalidate_stale(db, now):
    stale = list(db.execute(
        """SELECT invitation.id,
                  CASE WHEN plot.generation<>plot_generation OR NOT plot.open
                       THEN 'plot_changed' ELSE 'application_changed' END AS reason
           FROM invitation JOIN plot ON plot.id=invitation.plot
                JOIN application ON application.id=invitation.applicant
           WHERE invitation.state='pending' AND (
                plot.generation<>plot_generation OR NOT plot.open
                OR application.revision<>application_revision OR application.state<>'waiting')
           ORDER BY invitation.id"""
    ))
    for row in stale:
        move(db, row["id"], "invalidated", now, row["reason"])
    return [row["id"] for row in stale]


def pending_sets(db):
    records = list(db.execute("SELECT applicant,plot FROM invitation WHERE state='pending'"))
    return {row["applicant"] for row in records}, {row["plot"] for row in records}


def issue(db, round_id, pair, now, hold):
    ident = "offer-" + sha256(f"{round_id}\x1f{pair.applicant.id}\x1f{pair.plot.id}".encode()).hexdigest()[:24]
    db.execute("INSERT INTO invitation VALUES(?,?,?,?,?,?,?,?, 'pending')",
               (ident, round_id, pair.applicant.id, pair.applicant.revision, pair.plot.id,
                pair.plot.generation, now, now + hold))
    db.execute("INSERT INTO invitation_event(invitation,at,state,reason) VALUES(?,?,?,?)",
               (ident, now, "pending", "matched"))
    return record(db, ident)


def respond(db, identity, applicant, now, accept):
    identity = plots.label(identity)
    now = plots.bounded(now, 0, 10**9)
    item = record(db, identity)
    if item is None or item["applicant"] != plots.label(applicant):
        raise ValueError("Invitation does not match applicant")
    if now < item["offered_at"]:
        raise ValueError("Response cannot predate the invitation")
    accept = plots.flag(accept)
    if item["state"] != "pending":
        return item
    if now >= item["expires"]:
        move(db, identity, "expired", now, "response_deadline")
        return record(db, identity)
    person, plot = applications.get(db, applicant), plots.get(db, item["plot"])
    if (plot is None or not plot.open or plot.generation != item["plot_generation"]
            or person is None or person.revision != item["application_revision"] or person.state != "waiting"):
        move(db, identity, "invalidated", now, "state_changed")
    elif accept:
        plots.allot(db, plot, person.id, now, identity)
        applications.change_state(db, person.id, "waiting", "housed")
        move(db, identity, "accepted", now, "confirmed")
    else:
        move(db, identity, "declined", now, "declined_by_applicant")
    return record(db, identity)


def timeline(db, identity):
    record_value = record(db, identity)
    if record_value is None:
        raise ValueError("Unknown invitation")
    events = [dict(row) for row in db.execute(
        """SELECT at,state,reason FROM invitation_event WHERE invitation=?
           ORDER BY sequence""", (identity,),
    )]
    return {**record_value, "timeline": events}


def declined_pairs(db, garden):
    records = db.execute(
        """SELECT DISTINCT invitation.applicant, invitation.plot FROM invitation
           JOIN plot ON plot.id=invitation.plot JOIN application ON application.id=invitation.applicant
           WHERE application.garden=? AND invitation.state='declined'
             AND invitation.application_revision=application.revision
             AND invitation.plot_generation=plot.generation""", (garden,),
    )
    return {(row["applicant"], row["plot"]) for row in records}


def applicant_inbox(db, identifier, now):
    identifier = plots.label(identifier)
    if applications.get(db, identifier) is None:
        raise ValueError("Unknown applicant")
    rows = db.execute(
        """SELECT id,round_id,plot,offered_at,expires,state FROM invitation
           WHERE applicant=? ORDER BY offered_at DESC,id""", (identifier,)
    )
    events = []
    for row in rows:
        event = dict(row)
        if event["state"] == "pending" and now >= event["expires"]:
            event["state"] = "awaiting_expiry"
        event["minutes_to_expiry"] = max(0, event["expires"] - now)
        events.append(event)
    return {"application": identifier, "as_of": now, "offers": events}
