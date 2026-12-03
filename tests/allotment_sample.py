import sqlite3
import unittest

from service.domain import workflow

GARDEN = "Sparrow"


def parcel(key="P1", **kwargs):
    return dict({"plot": key, "garden": GARDEN, "zone": "river", "area": 20}, **kwargs)


def person(key="A", **kwargs):
    return dict({"application": key, "garden": GARDEN, "household": f"house-{key}",
                 "entered": 60}, **kwargs)


class AllotmentCase(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(":memory:")
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA foreign_keys=ON")
        self.addCleanup(self.db.close)
        workflow.configure(self.db)

    def run_action(self, action, **args):
        return workflow.ACTIONS[action](self.db, args)

    def enroll(self, *people):
        return self.run_action("enroll", applications=list(people))

    def round(self, identifier="r1", now=120):
        return self.run_action("match-round", garden=GARDEN, round=identifier, now=now)

    def sample(self):
        self.run_action("publish-policy", garden=GARDEN, hold_minutes=10)
        self.run_action("publish-plot", **parcel())
        self.enroll(person())
