"""Calendar default periods singleton table schema contract."""


def objects():
    return {
        "WorkbenchCalendarDefaults": """CREATE TABLE WorkbenchCalendarDefaults (
            singleton INTEGER PRIMARY KEY CHECK(singleton=1),
            state_ref TEXT NOT NULL DEFAULT (lower(hex(randomblob(24)))),
            revision INTEGER NOT NULL DEFAULT 1 CHECK(revision>0), periods_json TEXT NOT NULL)""",
    }
