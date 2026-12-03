"""Publication, eligibility and utilization of individual allotment plots."""
from dataclasses import dataclass
import unicodedata

DDL = (
    """CREATE TABLE IF NOT EXISTS plot(
        id TEXT PRIMARY KEY, garden TEXT NOT NULL, zone TEXT NOT NULL, area INTEGER NOT NULL,
        raised INTEGER NOT NULL, accessible INTEGER NOT NULL, open INTEGER NOT NULL,
        generation INTEGER NOT NULL
    )""",
    """CREATE TABLE IF NOT EXISTS occupier(
        plot TEXT PRIMARY KEY REFERENCES plot(id), applicant TEXT UNIQUE NOT NULL,
        accepted_at INTEGER NOT NULL, offer TEXT UNIQUE NOT NULL
    )""",
    """CREATE TABLE IF NOT EXISTS plot_change(
        plot TEXT NOT NULL REFERENCES plot(id), generation INTEGER NOT NULL,
        state TEXT NOT NULL, reason TEXT NOT NULL, PRIMARY KEY(plot,generation)
    )""",
)


def label(value, maximum=80):
    if not isinstance(value, str):
        raise ValueError("Identifier must be text")
    value = unicodedata.normalize("NFKC", value).strip()
    if not 1 <= len(value) <= maximum or any(unicodedata.category(c)[0] == "C" for c in value):
        raise ValueError("Invalid identifier")
    return value


def bounded(value, low, high):
    if type(value) is not int or not low <= value <= high:
        raise ValueError(f"Expected integer {low}–{high}")
    return value


def flag(value):
    if type(value) is not bool:
        raise ValueError("Expected boolean")
    return value


@dataclass(frozen=True)
class Plot:
    id: str
    garden: str
    zone: str
    area: int
    raised: bool
    accessible: bool
    open: bool
    generation: int


def from_row(row):
    return Plot(row["id"], row["garden"], row["zone"], row["area"], bool(row["raised"]),
                bool(row["accessible"]), bool(row["open"]), row["generation"])


def get(db, identifier):
    row = db.execute("SELECT * FROM plot WHERE id=?", (label(identifier),)).fetchone()
    return from_row(row) if row else None


def update(db, record):
    identifier = label(record["plot"])
    previous = get(db, identifier)
    base = bounded(record.get("expected_generation", 0), 0, 10**9)
    if base != (previous.generation if previous else 0):
        raise ValueError("Plot generation changed")
    garden = label(record["garden"])
    if previous and previous.garden != garden:
        raise ValueError("Plot identity cannot move between gardens")
    zone = label(record["zone"])
    area = bounded(record["area"], 1, 1000)
    raised, accessible = flag(record.get("raised", False)), flag(record.get("accessible", False))
    open_state = flag(record.get("open", True))
    reason = label(record.get("reason", "catalog update"), 200)
    db.execute(
        """INSERT INTO plot VALUES(?,?,?,?,?,?,?,?)
           ON CONFLICT(id) DO UPDATE SET zone=excluded.zone,area=excluded.area,
               raised=excluded.raised,accessible=excluded.accessible,open=excluded.open,
               generation=excluded.generation""",
        (identifier, garden, zone, area, raised, accessible, open_state, base + 1),
    )
    db.execute("INSERT INTO plot_change VALUES(?,?,?,?)",
               (identifier, base + 1, "open" if open_state else "closed", reason))
    return get(db, identifier)


def available(db, garden=None):
    raw = db.execute(
        """SELECT plot.* FROM plot LEFT JOIN occupier ON plot.id=occupier.plot
           WHERE plot.open=1 AND occupier.plot IS NULL
                 AND (? IS NULL OR garden=?) ORDER BY plot.id""",
        (garden, garden),
    )
    return [from_row(row) for row in raw]


def occupancies(db, garden):
    return [dict(row) for row in db.execute(
        """SELECT plot.id,plot.area,plot.accessible,occupier.accepted_at
           FROM plot JOIN occupier ON plot.id=occupier.plot WHERE plot.garden=?
           ORDER BY plot.id""", (label(garden),)
    )]


def allot(db, plot, applicant, accepted_at, offer):
    live = get(db, plot.id)
    if live is None or not live.open or live.generation != plot.generation:
        raise ValueError("Current plot differs from invitation")
    db.execute("INSERT INTO occupier VALUES(?,?,?,?)", (plot.id, applicant, accepted_at, offer))


def release(db, identifier, offer):
    identifier = label(identifier)
    result = db.execute("DELETE FROM occupier WHERE plot=? AND offer=?", (identifier, label(offer)))
    if result.rowcount == 0:
        raise ValueError("Allocation reference does not match")
    return identifier


def utilization(db, garden):
    garden = label(garden)
    records = db.execute(
        """SELECT plot.zone, count(*) AS total, sum(plot.open) AS open,
                  sum(occupier.plot IS NOT NULL) AS occupied, sum(plot.area) AS surface
           FROM plot LEFT JOIN occupier ON plot.id=occupier.plot
           WHERE plot.garden=? GROUP BY plot.zone ORDER BY plot.zone""", (garden,)
    )
    return {"garden": garden, "zones": [dict(row) for row in records]}


def changes(db, identifier, after=0):
    identifier = label(identifier)
    after = bounded(after, 0, 10**9)
    current = get(db, identifier)
    if current is None:
        raise ValueError("Unknown plot")
    records = db.execute(
        """SELECT generation,state,reason FROM plot_change
           WHERE plot=? AND generation>? ORDER BY generation""",
        (identifier, after),
    )
    state = db.execute("SELECT accepted_at,offer FROM occupier WHERE plot=?", (identifier,)).fetchone()
    return {"plot": identifier, "current_generation": current.generation,
            "changes": [dict(row) for row in records],
            "allocation": dict(state) if state else None}
