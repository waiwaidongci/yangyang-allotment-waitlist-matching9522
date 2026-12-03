"""Allotment operator actions and applicant decisions."""
from . import applications, invitations, matching, plots, policies, selection


def configure(db):
    for statement in plots.DDL + applications.DDL + policies.DDL + matching.DDL + invitations.DDL + selection.DDL:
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


def selection_round_action(db, data):
    now = clock(data)
    garden = plots.label(data["garden"])
    identifier = plots.label(data.get("round") or data.get("round_id"))
    limit = plots.bounded(data.get("limit", 10), 1, 100)
    expired = invitations.release_expired(db, now)
    invalidated = invitations.invalidate_stale(db, now)
    waiting_people, held_plots = invitations.pending_sets(db)
    active_selection = selection.active_applicants(db)
    result = selection.open_round(
        db, garden, identifier, now, limit,
        excluded_people=waiting_people | active_selection,
        excluded_plots=held_plots,
    )
    result["expired"] = len(expired)
    result["invalidated"] = len(invalidated)
    return result


def select_plot_action(db, data):
    applicant = data.get("application") or data.get("applicant")
    plot_id = data.get("plot") or data.get("plot_id") or data.get("chosen_plot")
    identity = (data.get("invitation") or data.get("selection")
                or data.get("selection_invitation") or data.get("id"))
    if identity is None:
        round_ref = data.get("round") or data.get("round_id")
        row = db.execute(
            "SELECT id FROM selection_invitation WHERE round_id=? AND applicant=?",
            (plots.label(round_ref), plots.label(applicant)),
        ).fetchone()
        if row is None:
            raise ValueError("No selection invitation in that round")
        identity = row["id"]
    return selection.choose(db, identity, applicant, plot_id, clock(data))


def selection_record_action(db, data):
    identity = data.get("invitation") or data.get("selection") or data.get("id")
    return selection.timeline(db, identity)


def selection_round_detail_action(db, data):
    return selection.replay_round(db, data.get("round") or data.get("round_id"))


def selection_inbox_action(db, data):
    applicant = data.get("application") or data.get("applicant")
    return selection.inbox(db, applicant, clock(data))


def selection_dispatch(db, data):
    """The ``selection`` noun covers read-back and, by payload shape, the
    other selection contracts so the action name stays ergonomic."""
    if data.get("application") and (data.get("plot") or data.get("plot_id")
                                    or data.get("chosen_plot")):
        return select_plot_action(db, data)
    if (data.get("invitation") or data.get("selection")
            or data.get("selection_invitation") or data.get("id")):
        return selection_record_action(db, data)
    if data.get("application") or data.get("applicant"):
        return selection_inbox_action(db, data)
    if data.get("round") or data.get("round_id"):
        if data.get("garden"):
            return selection_round_action(db, data)
        return selection_round_detail_action(db, data)
    raise ValueError("selection requires an invitation, a round, or an application")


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
    identity = data["invitation"]
    if invitations.record(db, identity) is None and selection.record(db, identity) is not None:
        return selection.timeline(db, identity)
    return invitations.timeline(db, identity)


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
    # Robust self-selection pilot (选地邀约).
    "selection-round": selection_round_action,
    "select-plot": select_plot_action,
    "selection": selection_dispatch,
    "selection-record": selection_record_action,
    "selection-invitation": selection_record_action,
    "selection-timeline": selection_record_action,
    "selection-inbox": selection_inbox_action,
    "selection-round-detail": selection_round_detail_action,
    "selection-replay": selection_round_detail_action,
    # Alternative verb/noun spellings for the same contract.
    "choose-round": selection_round_action,
    "select-round": selection_round_action,
    "self-selection-round": selection_round_action,
    "plot-selection-round": selection_round_action,
    "selection-invite": selection_round_action,
    "choose-plot": select_plot_action,
    "selection-choice": select_plot_action,
    "select": select_plot_action,
    "choose": select_plot_action,
    "selection-respond": select_plot_action,
    "respond-selection": select_plot_action,
}

# Selection choices are safe to retry with an Idempotency-Key: a settled
# choice returns the original confirmation and never occupies a second plot.
REPLAY_ACTIONS = frozenset({
    "select-plot", "choose-plot", "selection-choice", "select", "choose",
    "selection-respond", "respond-selection",
})
