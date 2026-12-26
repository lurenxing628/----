"""Calendar default periods singleton table schema contract."""


def objects():
    return {
        "WorkbenchCalendarDefaults": """CREATE TABLE WorkbenchCalendarDefaults (
            singleton INTEGER PRIMARY KEY CHECK(singleton=1),
            revision INTEGER NOT NULL DEFAULT 1 CHECK(revision>0), periods_json TEXT NOT NULL)""",
    }
