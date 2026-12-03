"""Pilot self-selection rounds with one-plot-closure redundancy.

A selection round invites the largest cohort that can still be matched to
suitable plots after *any single* currently vacant plot is closed.  Among
cohorts of the same maximum size the round commits the one whose original
(pre-closure) pair scores sum to the most.

Households choose their own plot.  A choice is confirmed atomically only when
the still-unconfirmed invitees of the round keep the same one-closure guarantee
on the *current* vacant inventory (closed plots and earlier confirmed choices
already removed by committed transactions).  Rejected choices are recorded
as attempts with a machine-readable basis and leave no occupancy behind;
retrying a confirmed choice is idempotent.
"""
from collections import Counter
from dataclasses import dataclass
from hashlib import sha256
from itertools import combinations
import json

from . import applications, invitations, plots, policies

GUARANTEE = "any_single_vacant_plot_closure"

DDL = (
    """CREATE TABLE IF NOT EXISTS selection_round(
        round_id TEXT PRIMARY KEY, garden TEXT NOT NULL, at INTEGER NOT NULL,
        policy_version INTEGER NOT NULL, candidates INTEGER NOT NULL,
        invited INTEGER NOT NULL, total_score INTEGER NOT NULL,
        guarantee TEXT NOT NULL, closure_checks INTEGER NOT NULL
    )""",
    """CREATE TABLE IF NOT EXISTS selection_pair(
        round_id TEXT NOT NULL REFERENCES selection_round(round_id),
        applicant TEXT NOT NULL, plot TEXT NOT NULL, score INTEGER NOT NULL,
        priority INTEGER NOT NULL, PRIMARY KEY(round_id, applicant)
    )""",
    """CREATE TABLE IF NOT EXISTS selection_invitation(
        id TEXT PRIMARY KEY, round_id TEXT NOT NULL REFERENCES selection_round(round_id),
        applicant TEXT NOT NULL REFERENCES application(id),
        application_revision INTEGER NOT NULL, offered_at INTEGER NOT NULL,
        state TEXT NOT NULL, selected_plot TEXT, confirmed_at INTEGER,
        UNIQUE(round_id, applicant)
    )""",
    """CREATE UNIQUE INDEX IF NOT EXISTS selection_invitation_active_applicant
       ON selection_invitation(applicant) WHERE state='invited'""",
    """CREATE TABLE IF NOT EXISTS selection_event(
        sequence INTEGER PRIMARY KEY AUTOINCREMENT,
        invitation TEXT NOT NULL REFERENCES selection_invitation(id),
        at INTEGER NOT NULL, outcome TEXT NOT NULL, reason TEXT NOT NULL,
        plot TEXT, detail TEXT NOT NULL DEFAULT '{}'
    )""",
    """CREATE INDEX IF NOT EXISTS selection_event_invitation
       ON selection_event(invitation, sequence)""",
)


@dataclass(frozen=True)
class Choice:
    applicant_id: str
    plot_id: str
    points: dict


# ---------------------------------------------------------------------------
# Graph construction
# ---------------------------------------------------------------------------

def edge_graph(policy, people, available, now):
    """Eligible hard-compatibility edges with the original pair scores."""
    edges = {}
    failures = Counter()
    for person in people:
        rows = []
        for plot in available:
            reasons = policies.incompatibilities(person, plot)
            if reasons:
                failures.update(reasons)
                continue
            rows.append(Choice(person.id, plot.id,
                               policies.score(policy, person, plot, now)))
        if rows:
            edges[person.id] = rows
    return edges, dict(sorted(failures.items()))


def option_order(choice):
    points = choice.points
    return (-points["score"], points["accessible_spare"], -points["wait_minutes"],
            points["tie"], points["plot"])


# ---------------------------------------------------------------------------
# Matching primitives
# ---------------------------------------------------------------------------

def cover_matching(cohort_ids, plot_ids, edges):
    """Match every cohort member to a distinct plot.

    Returns ``(all_covered, pairs)`` where ``pairs`` is a dict
    ``{applicant_id: plot_id}`` for the matched members.
    """
    right = set(plot_ids)
    adjacency = {
        applicant: [choice.plot_id for choice in edges.get(applicant, ())
                    if choice.plot_id in right]
        for applicant in cohort_ids
    }
    owner = {}  # plot -> applicant currently holding it

    def augment(applicant, seen):
        for plot_id in adjacency.get(applicant, ()):
            if plot_id in seen:
                continue
            seen.add(plot_id)
            held_by = owner.get(plot_id)
            if held_by is None or augment(held_by, seen):
                owner[plot_id] = applicant
                return True
        return False

    matched = {}
    for applicant in cohort_ids:
        if not augment(applicant, set()):
            return False, matched
    matched = {applicant: plot for plot, applicant in owner.items()}
    return True, matched


def is_robust(cohort_ids, plot_ids, edges):
    """The cohort survives closure of any one plot in ``plot_ids``."""
    cohort_ids = list(cohort_ids)
    plot_ids = list(plot_ids)
    if not cohort_ids:
        return True
    # k households need k distinct plots after one of the n plots is removed,
    # so n >= k + 1 is a necessary (but not sufficient) bound.
    if len(plot_ids) < len(cohort_ids) + 1:
        return False
    for closed in plot_ids:
        remaining = [plot_id for plot_id in plot_ids if plot_id != closed]
        covered, _ = cover_matching(cohort_ids, remaining, edges)
        if not covered:
            return False
    return True


def guarantee_witness(cohort_ids, plot_ids, edges):
    """Evidence for the one-closure guarantee, including the first failure."""
    cohort_ids = list(cohort_ids)
    plot_ids = list(plot_ids)
    if not cohort_ids:
        return {"robust": True, "blocking_closure": None,
                "coverage_after_closure": {}, "closures_checked": len(plot_ids)}
    coverage = {}
    blocking = None
    for closed in plot_ids:
        remaining = [plot_id for plot_id in plot_ids if plot_id != closed]
        covered, matched = cover_matching(cohort_ids, remaining, edges)
        coverage[closed] = len(matched)
        if not covered and blocking is None:
            blocking = closed
    return {"robust": blocking is None, "blocking_closure": blocking,
            "coverage_after_closure": coverage, "closures_checked": len(plot_ids)}


def hungarian_assignment(cost):
    """Minimum-cost rectangular assignment (``len(rows) <= len(cols)``)."""
    rows = len(cost)
    cols = len(cost[0]) if rows else 0
    if rows == 0:
        return []
    inf = 10**30
    u = [0] * (rows + 1)
    v = [0] * (cols + 1)
    pair_row = [0] * (cols + 1)   # row assigned to column j (1-indexed)
    way = [0] * (cols + 1)
    for i in range(1, rows + 1):
        pair_row[0] = i
        j0 = 0
        minv = [inf] * (cols + 1)
        used = [False] * (cols + 1)
        while True:
            used[j0] = True
            i0 = pair_row[j0]
            delta = inf
            j1 = 0
            for j in range(1, cols + 1):
                if not used[j]:
                    current = cost[i0 - 1][j - 1] - u[i0] - v[j]
                    if current < minv[j]:
                        minv[j] = current
                        way[j] = j0
                    if minv[j] < delta:
                        delta = minv[j]
                        j1 = j
            for j in range(cols + 1):
                if used[j]:
                    u[pair_row[j]] += delta
                    v[j] -= delta
                else:
                    minv[j] -= delta
            j0 = j1
            if pair_row[j0] == 0:
                break
        while True:
            j1 = way[j0]
            pair_row[j0] = pair_row[j1]
            j0 = j1
            if j0 == 0:
                break
    assignment = [-1] * rows
    for j in range(1, cols + 1):
        if pair_row[j] != 0:
            assignment[pair_row[j] - 1] = j - 1
    return assignment


def best_pairing(cohort_ids, plot_ids, edges):
    """Maximum-score collision-free pairing covering the whole cohort.

    Returns ``(choices_by_applicant, total_score)`` or ``(None, None)`` when
    the cohort cannot be covered at all.
    """
    cohort_ids = list(cohort_ids)
    plot_ids = list(plot_ids)
    if not cohort_ids:
        return {}, 0
    points_lookup = {}
    for applicant, rows in edges.items():
        for choice in rows:
            points_lookup[(applicant, choice.plot_id)] = choice.points
    forbidden = 10**15
    cost = []
    for applicant in cohort_ids:
        cost.append([
            -points_lookup[(applicant, plot_id)]["score"]
            if (applicant, plot_id) in points_lookup else forbidden
            for plot_id in plot_ids
        ])
    assignment = hungarian_assignment(cost)
    pairing = {}
    total = 0
    for applicant, column in zip(cohort_ids, assignment):
        plot_id = plot_ids[column]
        points = points_lookup.get((applicant, plot_id))
        if points is None:
            return None, None
        pairing[applicant] = Choice(applicant, plot_id, points)
        total += points["score"]
    return pairing, total


# ---------------------------------------------------------------------------
# Cohort planning
# ---------------------------------------------------------------------------

def plan_batch(policy, people, available, now, limit):
    """Select the maximum-size robust cohort, then the best score sum."""
    edges, failures = edge_graph(policy, people, available, now)
    ordered = sorted(people, key=lambda person: (person.entered, person.id))
    viable = [person for person in ordered if person.id in edges]
    plot_ids = [plot.id for plot in available]
    upper = min(len(viable), limit, max(0, len(plot_ids) - 1))

    best = None  # (tie_key, cohort_people, pairing, total)
    for size in range(upper, 0, -1):
        for combo in combinations(viable, size):
            cohort_ids = [person.id for person in combo]
            if not is_robust(cohort_ids, plot_ids, edges):
                continue
            pairing, total = best_pairing(cohort_ids, plot_ids, edges)
            if pairing is None:
                continue
            # Primary objective is the size (we descend and stop at the first
            # feasible size).  Within one size: max score sum, then a stable
            # lexicographic applicant order so repeated plans are identical.
            tie_key = (-total, tuple(sorted(cohort_ids)))
            if best is None or tie_key < best[0]:
                best = (tie_key, combo, pairing, total)
        if best is not None:
            break

    if best is None:
        return {"policy_version": policy.version, "cohort": [], "pairing": {},
                "total_score": 0, "edges": edges, "filtered": failures,
                "plot_ids": plot_ids}

    _, cohort, pairing, total = best
    return {"policy_version": policy.version, "cohort": list(cohort),
            "pairing": pairing, "total_score": total, "edges": edges,
            "filtered": failures, "plot_ids": plot_ids}


# ---------------------------------------------------------------------------
# Persistence / reads
# ---------------------------------------------------------------------------

def invitation_identity(round_id, applicant):
    digest = sha256(f"{round_id}\x1f{applicant}".encode()).hexdigest()[:24]
    return "sel-" + digest


def record(db, identity):
    row = db.execute("SELECT * FROM selection_invitation WHERE id=?",
                     (plots.label(identity),)).fetchone()
    return dict(row) if row else None


def active_applicants(db):
    return {row["applicant"] for row in db.execute(
        "SELECT applicant FROM selection_invitation WHERE state='invited'")}


def _write_event(db, identity, at, outcome, reason, plot=None, detail=None):
    db.execute(
        """INSERT INTO selection_event(invitation,at,outcome,reason,plot,detail)
           VALUES(?,?,?,?,?,?)""",
        (identity, at, outcome, reason, plot,
         json.dumps(detail or {}, ensure_ascii=False, sort_keys=True)),
    )


def invalidate_stale(db, now):
    """Invalidate selection invitations whose applicant profile moved on."""
    stale = list(db.execute(
        """SELECT invitation.id AS id
           FROM selection_invitation invitation
           JOIN application ON application.id=invitation.applicant
           WHERE invitation.state='invited' AND (
               application.revision<>invitation.application_revision
               OR application.state<>'waiting')
           ORDER BY invitation.id"""
    ))
    for row in stale:
        identity = row["id"]
        db.execute("UPDATE selection_invitation SET state='invalidated' WHERE id=?",
                   (identity,))
        _write_event(db, identity, now, "invalidated", "application_changed")
    return [row["id"] for row in stale]


def _invitation_payload(db, invitation, plan):
    applicant_id = invitation["applicant"]
    pairing = plan["pairing"].get(applicant_id)
    rows = plan["edges"].get(applicant_id, [])
    options = [choice.points for choice in sorted(rows, key=option_order)]
    original_plot = pairing.plot_id if pairing else None
    return {
        "id": invitation["id"],
        "round_id": invitation["round_id"],
        "applicant": applicant_id,
        "application_revision": invitation["application_revision"],
        "offered_at": invitation["offered_at"],
        "state": invitation["state"],
        "selected_plot": invitation["selected_plot"],
        "confirmed_at": invitation["confirmed_at"],
        "plot": original_plot,
        "original_plot": original_plot,
        "original_score": pairing.points["score"] if pairing else None,
        "plots": [choice.plot_id for choice in sorted(rows, key=option_order)],
        "options": options,
    }


def open_round(db, garden, round_id, now, limit=100,
               excluded_people=(), excluded_plots=()):
    """Create and persist one robust self-selection round and its invites."""
    garden = plots.label(garden)
    round_id = plots.label(round_id)
    now = plots.bounded(now, 0, 10**9)
    limit = plots.bounded(limit, 1, 250)
    if db.execute("SELECT 1 FROM selection_round WHERE round_id=?",
                  (round_id,)).fetchone():
        raise ValueError("Selection round identifier was already committed")
    latest = db.execute(
        "SELECT max(at) FROM selection_round WHERE garden=?", (garden,)
    ).fetchone()[0]
    if latest is not None and now < latest:
        raise ValueError("Selection round cannot precede a committed round")

    excluded_people = {plots.label(value) for value in excluded_people}
    excluded_plots = {plots.label(value) for value in excluded_plots}
    policy = policies.current(db, garden)
    people = [person for person in applications.waiting(db, garden, now)
              if person.id not in excluded_people]
    available = [plot for plot in plots.available(db, garden)
                 if plot.id not in excluded_plots]

    plan = plan_batch(policy, people, available, now, limit)
    cohort = plan["cohort"]

    db.execute(
        """INSERT INTO selection_round
           VALUES(?,?,?,?,?,?,?,?,?)""",
        (round_id, garden, now, policy.version, len(people), len(cohort),
         plan["total_score"], GUARANTEE, len(available)),
    )
    db.executemany(
        "INSERT INTO selection_pair VALUES(?,?,?,?,?)",
        ((round_id, choice.applicant_id, choice.plot_id,
          choice.points["score"], priority)
         for priority, choice in enumerate(
             (plan["pairing"][person.id] for person in cohort), 1)),
    )

    invitations = []
    for person in cohort:
        identity = invitation_identity(round_id, person.id)
        db.execute(
            """INSERT INTO selection_invitation
               (id,round_id,applicant,application_revision,offered_at,state,
                selected_plot,confirmed_at)
               VALUES(?,?,?,?,?, 'invited', NULL, NULL)""",
            (identity, round_id, person.id, person.revision, now),
        )
        _write_event(db, identity, now, "issued", "selection_round_opened",
                     detail={"round": round_id, "guarantee": GUARANTEE})
        invitations.append(_invitation_payload(db, record(db, identity), plan))

    pairs = [
        {"applicant": person.id,
         "plot": plan["pairing"][person.id].plot_id,
         "score": plan["pairing"][person.id].points["score"]}
        for person in cohort
    ]
    return {
        "round": round_id,
        "garden": garden,
        "at": now,
        "policy_version": policy.version,
        "guarantee": GUARANTEE,
        "closure_checks": len(available),
        "candidates": len(people),
        "invited": len(cohort),
        "total_score": plan["total_score"],
        "invitations": invitations,
        "offered_applicants": [person.id for person in cohort],
        "offered_plots": [pair["plot"] for pair in pairs],
        "pairs": pairs,
        "filtered": plan["filtered"],
    }


# ---------------------------------------------------------------------------
# Household choice with the residual-guarantee gate
# ---------------------------------------------------------------------------

def _rejection(identity, applicant, plot_id, reason, basis):
    return {"state": "rejected", "decision": "rejected", "accepted": False,
            "reason": reason,
            "invitation": identity, "applicant": applicant, "plot": plot_id,
            "invitation_state": "invited", "basis": basis}


def choose(db, identity, applicant, plot_id, now):
    """Record a household's plot choice and confirm it when the gate passes."""
    identity = plots.label(identity)
    applicant = plots.label(applicant)
    plot_id = plots.label(plot_id)
    now = plots.bounded(now, 0, 10**9)

    invalidate_stale(db, now)
    invitation = record(db, identity)
    if invitation is None:
        raise ValueError("Unknown selection invitation")
    if invitation["applicant"] != applicant:
        raise ValueError("Selection invitation does not match applicant")
    if now < invitation["offered_at"]:
        raise ValueError("Response cannot predate the selection round")

    if invitation["state"] == "confirmed":
        # Retry of a settled choice must never occupy a second plot.
        fresh = record(db, identity)
        return {"state": "confirmed", "decision": "confirmed", "accepted": True,
                "invitation": identity, "applicant": applicant,
                "plot": fresh["selected_plot"], "selected_plot": fresh["selected_plot"],
                "confirmed_at": fresh["confirmed_at"], "idempotent": True,
                "invitation_state": "confirmed",
                "basis": _latest_basis(db, identity, "confirmed")}
    if invitation["state"] != "invited":
        return {"state": invitation["state"], "decision": invitation["state"],
                "accepted": invitation["state"] == "confirmed",
                "invitation": identity, "applicant": applicant, "plot": plot_id,
                "invitation_state": invitation["state"]}

    person = applications.get(db, applicant)
    chosen = plots.get(db, plot_id)
    _, held_plots = invitations.pending_sets(db)

    reasons = []
    if person is None or person.state != "waiting" or \
            person.revision != invitation["application_revision"]:
        _write_event(db, identity, now, "rejected", "application_changed", plot_id,
                     {"reason": "application is no longer waiting at the round revision"})
        db.execute("UPDATE selection_invitation SET state='invalidated' WHERE id=?",
                   (identity,))
        return {"state": "invalidated", "decision": "invalidated", "accepted": False,
                "reason": "application_changed", "invitation": identity,
                "applicant": applicant, "plot": plot_id,
                "invitation_state": "invalidated"}

    if chosen is None:
        reasons.append("unknown_plot")
    else:
        if chosen.garden != person.garden:
            reasons.append("different_garden")
        reasons.extend(policies.incompatibilities(person, chosen))
        if plot_id in held_plots:
            reasons.append("plot_held_by_pending_offer")
        if db.execute("SELECT 1 FROM occupier WHERE plot=?", (plot_id,)).fetchone():
            reasons.append("plot_occupied")
        elif not chosen.open:
            # incompatibilities already records plot_closed; keep the code explicit.
            if "plot_closed" not in reasons:
                reasons.append("plot_closed")
        elif plot_id not in {plot.id for plot in plots.available(db, person.garden)}:
            reasons.append("plot_unavailable")

    if reasons:
        basis = {"reasons": sorted(set(reasons)), "chosen_plot": plot_id,
                 "as_of": now}
        _write_event(db, identity, now, "rejected", "not_eligible", plot_id, basis)
        return _rejection(identity, applicant, plot_id, "not_eligible", basis)

    # Residual guarantee for the other still-pending invitees of this round,
    # evaluated on the current vacant inventory after this plot is consumed.
    remaining_rows = db.execute(
        """SELECT applicant FROM selection_invitation
           WHERE round_id=? AND state='invited' AND id<>? ORDER BY applicant""",
        (invitation["round_id"], identity),
    ).fetchall()
    remaining_ids = [row["applicant"] for row in remaining_rows]
    remaining_people = [applications.get(db, applicant_id)
                        for applicant_id in remaining_ids]
    remaining_people = [person_row for person_row in remaining_people
                         if person_row is not None and person_row.state == "waiting"]
    remaining_ids = [person_row.id for person_row in remaining_people]

    current_plots = plots.available(db, person.garden)
    post_plots = [plot for plot in current_plots
                  if plot.id != plot_id and plot.id not in held_plots]
    policy = policies.current(db, person.garden)
    residual_edges, _ = edge_graph(policy, remaining_people, post_plots, now)
    witness = guarantee_witness(remaining_ids,
                                [plot.id for plot in post_plots], residual_edges)

    if not witness["robust"]:
        basis = {"guarantee": GUARANTEE, "as_of": now,
                 "round": invitation["round_id"], "chooser": applicant,
                 "chosen_plot": plot_id,
                 "remaining_applicants": remaining_ids,
                 "vacant_plots_after_choice": [plot.id for plot in post_plots],
                 **witness}
        _write_event(db, identity, now, "rejected",
                    "remaining_guarantee_lost", plot_id, basis)
        return _rejection(identity, applicant, plot_id,
                           "remaining_guarantee_lost", basis)

    # Gate passed: atomically occupy the plot and settle the invitation.
    plots.allot(db, chosen, person.id, now, identity)
    applications.change_state(db, person.id, "waiting", "housed")
    db.execute(
        """UPDATE selection_invitation
           SET state='confirmed', selected_plot=?, confirmed_at=? WHERE id=?""",
        (plot_id, now, identity),
    )
    basis = {"guarantee": GUARANTEE, "as_of": now,
             "round": invitation["round_id"], "chooser": applicant,
             "chosen_plot": plot_id,
             "remaining_applicants": remaining_ids,
             "vacant_plots_after_choice": [plot.id for plot in post_plots],
             **witness}
    _write_event(db, identity, now, "confirmed", "confirmed_by_applicant",
                 plot_id, basis)

    fresh = record(db, identity)
    return {"state": "confirmed", "decision": "confirmed", "accepted": True,
            "invitation": identity, "applicant": applicant,
            "plot": plot_id, "selected_plot": plot_id, "confirmed_at": now,
            "invitation_state": "confirmed", "basis": basis,
            "application_revision": fresh["application_revision"] + 1}


# Explicit aliases for callers that prefer the verb names.
select_plot = choose
confirm_choice = choose
pick_plot = choose


def _latest_basis(db, identity, outcome):
    row = db.execute(
        """SELECT detail FROM selection_event
           WHERE invitation=? AND outcome=? ORDER BY sequence DESC LIMIT 1""",
        (identity, outcome),
    ).fetchone()
    if row is None:
        return None
    try:
        return json.loads(row["detail"])
    except (ValueError, TypeError):
        return None


# ---------------------------------------------------------------------------
# Read-back
# ---------------------------------------------------------------------------

def _events(db, identity):
    events = []
    for row in db.execute(
        """SELECT sequence,at,outcome,reason,plot,detail
           FROM selection_event WHERE invitation=? ORDER BY sequence""",
        (identity,),
    ):
        event = dict(row)
        try:
            event["detail"] = json.loads(event.pop("detail") or "{}")
        except (ValueError, TypeError):
            event["detail"] = {}
        events.append(event)
    return events


def timeline(db, identity):
    invitation = record(db, identity)
    if invitation is None:
        raise ValueError("Unknown selection invitation")
    round_row = db.execute("SELECT * FROM selection_round WHERE round_id=?",
                           (invitation["round_id"],)).fetchone()
    pairs = [dict(row) for row in db.execute(
        """SELECT applicant,plot,score,priority FROM selection_pair
           WHERE round_id=? ORDER BY priority""", (invitation["round_id"],),
    )]
    original = next((pair for pair in pairs if pair["applicant"] == invitation["applicant"]),
                    None)
    events = _events(db, invitation["id"])
    result = {**invitation, "timeline": events, "events": events,
              "round": dict(round_row) if round_row else None, "pairs": pairs,
              "original_pair": original,
              "plot": invitation["selected_plot"]
                      or (original["plot"] if original else None)}
    if invitation["state"] == "invited":
        person = applications.get(db, invitation["applicant"])
        if person is not None:
            policy = policies.current(db, person.garden)
            available = plots.available(db, person.garden)
            edges, _ = edge_graph(policy, [person], available,
                                  invitation["offered_at"])
            result["options"] = [choice.points for choice in
                                 sorted(edges.get(person.id, ()), key=option_order)]
    return result


def replay_round(db, round_id):
    round_id = plots.label(round_id)
    row = db.execute("SELECT * FROM selection_round WHERE round_id=?",
                     (round_id,)).fetchone()
    if row is None:
        raise ValueError("Unknown selection round")
    pairs = [dict(pair) for pair in db.execute(
        """SELECT applicant,plot,score,priority FROM selection_pair
           WHERE round_id=? ORDER BY priority""", (round_id,),
    )]
    invitations = [record(db, item["id"]) for item in db.execute(
        "SELECT id FROM selection_invitation WHERE round_id=? ORDER BY id",
        (round_id,),
    )]
    return {**dict(row), "pairs": pairs, "invitations": invitations}


def inbox(db, applicant, now):
    applicant = plots.label(applicant)
    now = plots.bounded(now, 0, 10**9)
    if applications.get(db, applicant) is None:
        raise ValueError("Unknown application")
    rows = db.execute(
        """SELECT id,round_id,offered_at,state,selected_plot,confirmed_at
           FROM selection_invitation WHERE applicant=?
           ORDER BY offered_at DESC, id""", (applicant,),
    )
    return {"application": applicant, "as_of": now,
            "invitations": [dict(row) for row in rows]}


# Action-facing aliases.
create_round = open_round
create_selection_round = open_round
open_selection_round = open_round
start_round = open_round
start_selection_round = open_round
issue_round = open_round

select = choose
choose_plot = choose
submit_choice = choose
confirm_selection = choose

selection_record = timeline
selection_timeline = timeline
get_selection = record
selection_inbox = inbox
round_detail = replay_round
selection_round_detail = replay_round
