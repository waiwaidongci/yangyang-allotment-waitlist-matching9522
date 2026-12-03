"""Allotment operator actions and applicant decisions."""
from . import applications, invitations, matching, plots, policies


def configure(db):
    for statement in plots.DDL + applications.DDL + policies.DDL + matching.DDL + invitations.DDL:
        db.execute(statement)


def clock(data):
    return plots.bounded(data["now"], 0, 10**9)


def publish_plot(db, data):
    plot = plots.update(db, data)
    return {"plot": plot.id, "generation": plot.generation, "open": plot.open}


def enrollment(db, data):
    return applications.enroll_batch(db, data["applications"])


def publish_policy(db, data):
    return policies.publish(db, data).public()


def match_round(db, data):
    now = clock(data)
    garden = plots.label(data["garden"])
    identifier = plots.label(data["round"])
    limit = plots.bounded(data.get("limit", 10), 1, 100)
    expired = invitations.release_expired(db, now)
    invalidated = invitations.invalidate_stale(db, now)
    waiting_people, held_plots = invitations.pending_sets(db)
    policy, people, available = matching.snapshot(db, garden, now, waiting_people, held_plots)
    suppressed = invitations.declined_pairs(db, garden)
    pairs, rejected = matching.choose(policy, people, available, now, limit, suppressed)
    matching.persist_round(db, identifier, garden, now, policy.version, len(people), pairs)
    sent = [invitations.issue(db, identifier, pair, now, policy.hold_minutes) for pair in pairs]
    return {"round": identifier, "policy_version": policy.version,
            "invitations": sent, "offered_plots": [item["plot"] for item in sent],
            "offered_applicants": [item["applicant"] for item in sent],
            "expired": len(expired), "invalidated": len(invalidated), "filtered": rejected}


def get_round(db, data):
    return matching.replay_round(db, data["round"])


def accept_offer(db, data):
    if "round" in data and "invitation" not in data:
        row = db.execute("SELECT id FROM invitation WHERE round_id=? AND applicant=?",
                         (data["round"], data["application"])).fetchone()
        if row is None:
            raise ValueError("No invitation in that round")
        identity = row["id"]
    else:
        identity = data["invitation"]
    return invitations.respond(db, identity, data["application"], clock(data), data["accept"])


def queue_summary(db, data):
    return applications.queue_statistics(db, plots.label(data["garden"]), clock(data))


def availability(db, data):
    return plots.utilization(db, data["garden"])


def read_application(db, data):
    row = applications.get(db, data["application"])
    if row is None:
        raise ValueError("Unknown application")
    return applications.visible_application(row)


def read_offer(db, data):
    return invitations.timeline(db, data["invitation"])


def round_history(db, data):
    return {"rounds": matching.round_history(db, data["garden"], data.get("limit", 10))}


def current_policy(db, data):
    return {"current": policies.explain_policy(policies.current(db, data["garden"])),
            "versions": policies.history(db, data["garden"])}


def match_explanation(db, data):
    garden, now = plots.label(data["garden"]), clock(data)
    people, reserved = invitations.pending_sets(db)
    policy, queue, open_plots = matching.snapshot(db, garden, now, people, reserved)
    declined = invitations.declined_pairs(db, garden)
    return matching.preview_candidates(policy, queue, open_plots, now, data["application"], declined)


def withdraw(db, data):
    person = applications.get(db, data["application"])
    if person is None:
        raise ValueError("Unknown application")
    if person.state == "waiting":
        result = applications.change_state(db, person.id, "waiting", "withdrawn")
        invitations.invalidate_stale(db, clock(data))
    elif person.state == "housed":
        allocation = db.execute("SELECT plot,offer FROM occupier WHERE applicant=?", (person.id,)).fetchone()
        if allocation is None or data.get("invitation") != allocation["offer"]:
            raise ValueError("Allocation reference is required to close an occupied plot")
        plots.release(db, allocation["plot"], allocation["offer"])
        result = applications.change_state(db, person.id, "housed", "withdrawn")
    else:
        result = person
    return applications.visible_application(result)


def changes(db, data):
    return plots.changes(db, data["plot"], data.get("after", 0))


def bands(db, data):
    return applications.waitlist_bands(db, plots.label(data["garden"]), clock(data),
                                      data.get("age_boundaries", [1440, 10080, 43200]))


def inbox(db, data):
    return invitations.applicant_inbox(db, data["application"], clock(data))


def compare_rounds(db, data):
    return matching.round_delta(db, data["baseline"], data["comparison"])


def pair_check(db, data):
    applicant = applications.get(db, data["application"])
    plot = plots.get(db, data["plot"])
    if applicant is None or plot is None:
        raise ValueError("Application and plot must exist")
    now = clock(data)
    policy = policies.current(db, applicant.garden)
    return policies.eligibility(policy, applicant, plot,
                                applications.waiting(db, applicant.garden, now), now)


ACTIONS = {
    "publish-plot": publish_plot, "enroll": enrollment, "publish-policy": publish_policy,
    "match-round": match_round, "round": get_round, "respond": accept_offer,
    "waitlist": queue_summary, "availability": availability, "application": read_application,
    "invitation": read_offer, "round-history": round_history, "policy": current_policy,
    "match-explanation": match_explanation, "withdraw": withdraw,
    "plot-changes": changes, "wait-bands": bands, "inbox": inbox,
    "compare-rounds": compare_rounds, "pair-check": pair_check,
}
