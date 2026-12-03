"""Versioned fairness parameters and priority explanation."""
from dataclasses import dataclass
from hashlib import blake2b

from .plots import bounded, flag, label

DDL = (
    """CREATE TABLE IF NOT EXISTS allocation_policy(
        garden TEXT NOT NULL, version INTEGER NOT NULL, hold_minutes INTEGER NOT NULL,
        accessible_reserve INTEGER NOT NULL, preference_weight INTEGER NOT NULL,
        reserve_age INTEGER NOT NULL, wait_weight INTEGER NOT NULL, seed TEXT NOT NULL,
        PRIMARY KEY(garden,version)
    )""",
)


@dataclass(frozen=True)
class Policy:
    garden: str
    version: int
    hold_minutes: int
    accessible_reserve: bool
    preference_weight: int
    reserve_age: int
    wait_weight: int
    seed: str

    def public(self):
        return {"garden": self.garden, "version": self.version, "hold_minutes": self.hold_minutes,
                "accessible_reserve": self.accessible_reserve,
                "preference_weight": self.preference_weight, "reserve_age": self.reserve_age,
                "wait_weight": self.wait_weight}


def current(db, garden):
    garden = label(garden)
    record = db.execute("SELECT * FROM allocation_policy WHERE garden=? ORDER BY version DESC LIMIT 1",
                        (garden,)).fetchone()
    if record is None:
        return Policy(garden, 0, 2880, True, 6, 60, 2, "default")
    return Policy(record["garden"], record["version"], record["hold_minutes"],
                  bool(record["accessible_reserve"]), record["preference_weight"],
                  record["reserve_age"], record["wait_weight"], record["seed"])


def publish(db, raw):
    view = current(db, raw["garden"])
    expected = bounded(raw.get("expected_version", 0), 0, 10**9)
    if expected != view.version:
        raise ValueError("Policy version changed")
    hold = bounded(raw.get("hold_minutes", view.hold_minutes), 1, 14400)
    preference = bounded(raw.get("preference_weight", view.preference_weight), 0, 100)
    reserve_age = bounded(raw.get("reserve_age", view.reserve_age), 0, 10080)
    wait_weight = bounded(raw.get("wait_weight", view.wait_weight), 1, 30)
    reserve = flag(raw.get("accessible_reserve", view.accessible_reserve))
    seed = label(raw.get("seed", view.seed), 80)
    db.execute("INSERT INTO allocation_policy VALUES(?,?,?,?,?,?,?,?)",
               (view.garden, expected + 1, hold, reserve, preference, reserve_age, wait_weight, seed))
    return current(db, view.garden)


def deterministic_tie(policy, applicant, plot):
    raw = "\x1f".join((policy.seed, str(policy.version), applicant.id, plot.id))
    return blake2b(raw.encode(), digest_size=8).hexdigest()


def incompatibilities(applicant, plot):
    reasons = []
    if not plot.open:
        reasons.append("plot_closed")
    if plot.garden != applicant.garden:
        reasons.append("different_garden")
    if applicant.accessible and not plot.accessible:
        reasons.append("accessible_required")
    if applicant.raised and not plot.raised:
        reasons.append("raised_required")
    if applicant.area > plot.area:
        reasons.append("area_below_minimum")
    return reasons


def score(policy, applicant, plot, now):
    wait = max(0, now - applicant.entered)
    position = applicant.zones.index(plot.zone) if plot.zone in applicant.zones else None
    preference = 0 if position is None else max(0, len(applicant.zones) - position)
    age_component = (wait // 60) * policy.wait_weight
    preference_component = preference * policy.preference_weight
    preserve = int(plot.accessible and not applicant.accessible)
    return {"applicant": applicant.id, "plot": plot.id, "wait_minutes": wait,
            "zone_position": position, "preference_score": preference_component,
            "wait_score": age_component, "score": preference_component + age_component,
            "accessible_spare": preserve,
            "tie": deterministic_tie(policy, applicant, plot), "policy_version": policy.version}


def reserve_accessible(policy, applicant, plot, waiting_accessibility_needs, now):
    if not policy.accessible_reserve or not plot.accessible or applicant.accessible:
        return False
    other_eligible = any(other.accessible and not incompatibilities(other, plot)
                         for other in waiting_accessibility_needs)
    if other_eligible:
        return True
    return now - applicant.entered < policy.reserve_age


def history(db, garden):
    return [
        {"version": row["version"], "hold_minutes": row["hold_minutes"],
         "accessible_reserve": bool(row["accessible_reserve"]), "reserve_age": row["reserve_age"],
         "wait_weight": row["wait_weight"], "preference_weight": row["preference_weight"]}
        for row in db.execute(
            """SELECT * FROM allocation_policy WHERE garden=? ORDER BY version DESC""", (label(garden),),
        )
    ]


def compare(db, garden, data_a, data_b, plots, now):
    policy = current(db, garden)
    scenarios = {}
    for profile in (data_a, data_b):
        scenarios[profile.id] = []
        for plot in plots:
            if incompatibilities(profile, plot):
                continue
            row = score(policy, profile, plot, now)
            scenarios[profile.id].append(row)
        scenarios[profile.id].sort(key=lambda row: (-row["score"], row["accessible_spare"], row["tie"]))
    return {"policy_version": policy.version, "alternative_scores": scenarios}


def eligibility(policy, applicant, plot, queue, now):
    reasons = incompatibilities(applicant, plot)
    held = not reasons and reserve_accessible(policy, applicant, plot, queue, now)
    if held:
        reasons.append("accessible_reserve")
    return {"profile_revision": applicant.revision, "plot_generation": plot.generation,
            "policy_version": policy.version, "eligible": not reasons, "reasons": reasons,
            "points": score(policy, applicant, plot, now) if not reasons else None}


def explain_policy(policy):
    return {
        **policy.public(),
        "wait_unit_minutes": 60,
        "priority": [
            "fewest_feasible_plots", "accessibility_requirement", "pair_score",
            "entry_time", "application_id",
        ],
    }
