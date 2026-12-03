"""Rank eligible pairs and assemble a scarcity-first non-overlapping slate."""
from collections import Counter, defaultdict
from dataclasses import dataclass

from . import applications, plots, policies

DDL = (
    """CREATE TABLE IF NOT EXISTS allocation_round(
        round_id TEXT PRIMARY KEY, garden TEXT NOT NULL, at INTEGER NOT NULL,
        policy_version INTEGER NOT NULL, candidates INTEGER NOT NULL, offered INTEGER NOT NULL
    )""",
    """CREATE TABLE IF NOT EXISTS proposed_pair(
        round_id TEXT NOT NULL REFERENCES allocation_round(round_id), applicant TEXT NOT NULL,
        plot TEXT NOT NULL, score INTEGER NOT NULL, priority INTEGER NOT NULL,
        PRIMARY KEY(round_id,applicant), UNIQUE(round_id,plot)
    )""",
)


@dataclass(frozen=True)
class Candidate:
    applicant: applications.Application
    plot: plots.Plot
    points: dict


def available_edges(policy, waiting, available, now, suppressed=()):
    eligible = defaultdict(list)
    failures = Counter()
    for applicant in waiting:
        for plot in available:
            if (applicant.id, plot.id) in suppressed:
                failures["previously_declined"] += 1
                continue
            rejects = policies.incompatibilities(applicant, plot)
            if rejects:
                failures.update(rejects)
                continue
            if policies.reserve_accessible(policy, applicant, plot, waiting, now):
                failures["accessible_reserve"] += 1
                continue
            eligible[applicant.id].append(Candidate(applicant, plot,
                                                    policies.score(policy, applicant, plot, now)))
    return eligible, failures


def plot_order(pair):
    return (-pair.points["score"], pair.points["accessible_spare"],
            -pair.points["wait_minutes"], pair.points["tie"], pair.plot.id)


def choose(policy, waiting, available, now, limit, suppressed=()):
    eligible, failures = available_edges(policy, waiting, available, now, suppressed)
    remaining = set(plot.id for plot in available)
    chosen = []
    queue = {profile.id: profile for profile in waiting}
    while queue and remaining and len(chosen) < limit:
        options = {
            key: [candidate for candidate in eligible.get(key, []) if candidate.plot.id in remaining]
            for key in queue
        }
        contenders = [queue[key] for key, choices in options.items() if choices]
        if not contenders:
            break
        earliest = min(contenders, key=lambda profile: (
            len(options[profile.id]), not profile.accessible,
            -max(value.points["score"] for value in options[profile.id]), profile.entered, profile.id,
        ))
        pick = min(options[earliest.id], key=plot_order)
        chosen.append(pick)
        remaining.remove(pick.plot.id)
        del queue[earliest.id]
    return chosen, dict(sorted(failures.items()))


def snapshot(db, garden, now, excluded_people, excluded_plots):
    policy = policies.current(db, garden)
    profiles = [person for person in applications.waiting(db, garden, now)
                if person.id not in excluded_people]
    availability = [plot for plot in plots.available(db, garden)
                    if plot.id not in excluded_plots]
    return policy, profiles, availability


def persist_round(db, identifier, garden, now, policy_version, considered, pairs):
    identifier = plots.label(identifier)
    if db.execute("SELECT 1 FROM allocation_round WHERE round_id=?", (identifier,)).fetchone():
        raise ValueError("Round identifier was already committed")
    latest = recent_round_time(db, garden)
    if latest is not None and now < latest:
        raise ValueError("Allocation round cannot precede a committed round")
    db.execute("INSERT INTO allocation_round VALUES(?,?,?,?,?,?)",
               (identifier, garden, now, policy_version, considered, len(pairs)))
    db.executemany("INSERT INTO proposed_pair VALUES(?,?,?,?,?)",
                   ((identifier, pair.applicant.id, pair.plot.id, pair.points["score"], priority)
                    for priority, pair in enumerate(pairs, 1)))


def round_history(db, garden, limit):
    limit = plots.bounded(limit, 1, 100)
    return [dict(record) for record in db.execute(
        """SELECT round_id,at,policy_version,candidates,offered
           FROM allocation_round WHERE garden=? ORDER BY at DESC,round_id DESC LIMIT ?""",
        (plots.label(garden), limit),
    )]


def replay_round(db, identifier):
    identifier = plots.label(identifier)
    row = db.execute("SELECT * FROM allocation_round WHERE round_id=?", (identifier,)).fetchone()
    if row is None:
        raise ValueError("Unknown match round")
    pairs = [dict(pair) for pair in db.execute(
        """SELECT applicant,plot,score,priority FROM proposed_pair
           WHERE round_id=? ORDER BY priority""", (identifier,),
    )]
    return {**dict(row), "pairs": pairs}


def preview_candidates(policy, people, available, now, applicant, suppressed=()):
    requested = next((person for person in people if person.id == applicant), None)
    if requested is None:
        raise ValueError("Applicant is not waiting in the active matching window")
    edges, failures = available_edges(policy, [requested], available, now, suppressed)
    safe = []
    for pair in edges.get(applicant, []):
        if policies.reserve_accessible(policy, requested, pair.plot, people, now):
            failures["accessible_reserve"] += 1
        else:
            safe.append(pair)
    ordered = sorted(safe, key=plot_order)
    return {"applicant": applicant, "policy_version": policy.version,
            "options": [pair.points for pair in ordered], "filtered": failures}


def recent_round_time(db, garden):
    row = db.execute("SELECT max(at) FROM allocation_round WHERE garden=?", (garden,)).fetchone()
    return row[0]


def round_delta(db, baseline_id, comparison_id):
    baseline = replay_round(db, baseline_id)
    comparison = replay_round(db, comparison_id)
    if baseline["garden"] != comparison["garden"]:
        raise ValueError("Allocation rounds must refer to the same garden")
    before = {(pair["applicant"], pair["plot"]) for pair in baseline["pairs"]}
    after = {(pair["applicant"], pair["plot"]) for pair in comparison["pairs"]}
    return {"garden": baseline["garden"], "baseline": baseline_id, "comparison": comparison_id,
            "added": [list(x) for x in sorted(after - before)],
            "removed": [list(x) for x in sorted(before - after)],
            "unchanged": len(before & after)}
