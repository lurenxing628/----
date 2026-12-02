"""Verify ready-to-run ZIP parts, exclusive byte limits, pure-payload boundaries and the current-database admission."""
import logging
import os
import re
import sqlite3
import zipfile
from contextlib import closing

import pytest

from core.infrastructure.backup import admit_backup
from core.infrastructure.database import ensure_schema, get_connection
from core.infrastructure.migration_state import CURRENT_SCHEMA_VERSION
from core.infrastructure.sqlite_integrity import BackupIntegrityError
from scripts import portable_release, ready_portable_delivery
from tests.app_runtime.test_portable_delivery import fixture_payload


def ready_inputs(tmp_path):
    payload = fixture_payload(tmp_path)
    for name in (portable_release.README, portable_release.ACCEPTANCE):
        (payload / name).write_text("obsolete portable instructions\n", encoding="utf-8-sig")
    database = tmp_path / "business" / "aps.db"
    database.parent.mkdir()
    ensure_schema(str(database), logging.getLogger(__name__))
    readme = tmp_path / "ready-instructions.txt"
    readme.write_bytes("排产系统离线版\n解压全部 ZIP 到同一目录。\r\n双击 APS\\Start.cmd。\n".encode())
    return payload, database, readme


def test_ready_parts_restore_complete_ascii_application_database_readme_and_licenses(tmp_path):
    payload, database, readme = ready_inputs(tmp_path)
    for name in ("LICENSE.txt", "tools/chrome109/LICENSE.chromium.html"):
        (payload / name).write_bytes(b"offline redistribution license\n")
    for index in range(3):
        (payload / f"library-part-{index}.bin").write_bytes(os.urandom(2048))
    sources = portable_release.admit_portable_payload(payload)
    mapped = {"排产系统.exe": "APS.exe", portable_release.LAUNCHER: "Start.cmd"}
    expected = {}
    for source in sources:
        relative = source.relative_to(payload).as_posix()
        if relative not in (portable_release.README, portable_release.ACCEPTANCE):
            expected["APS/" + mapped.get(relative, relative)] = source.read_bytes()
    readme_bytes = readme.read_text(encoding="utf-8-sig").replace("\n", "\r\n").encode("utf-8-sig")
    expected["APS/README.txt"] = readme_bytes
    with closing(sqlite3.connect(str(database))) as conn:
        expected_db_dump = tuple(conn.iterdump())

    output = tmp_path / "ready-delivery"
    # The database alone fills a part, so the random library files need further parts.
    maximum = ready_portable_delivery.write_archive(
        tmp_path / "database-only.zip", [(database, "APS/user-data/db/aps.db")], 80_000_000) + 2048
    parts = ready_portable_delivery.write_ready_portable_delivery(
        payload, database, readme, output, maximum_bytes=maximum)
    assert len(parts) > 1
    assert set(output.iterdir()) == set(parts) | {output / "README.txt"}
    assert (output / "README.txt").read_bytes() == readme_bytes
    restored = tmp_path / "direct-extract"
    seen = set()
    archived_db = None
    for part in parts:
        assert part.parent == output and part.suffix == ".zip"
        assert part.stat().st_size < maximum
        with zipfile.ZipFile(str(part)) as archive:
            assert archive.testzip() is None
            for entry in archive.infolist():
                assert entry.filename.isascii() and entry.filename.startswith("APS/")
                assert entry.compress_type == zipfile.ZIP_DEFLATED
                assert entry.filename not in seen, "Each source must occur in exactly one part"
                seen.add(entry.filename)
                if entry.filename == "APS/user-data/db/aps.db":
                    archived_db = archive.read(entry)
                else:
                    assert archive.read(entry) == expected[entry.filename]
            archive.extractall(str(restored))
    assert seen == set(expected) | {"APS/user-data/db/aps.db"}
    assert {file.relative_to(restored).as_posix() for file in restored.rglob("*") if file.is_file()} == seen
    for name, content in expected.items():
        assert (restored / name).read_bytes() == content
    restored_db = restored / "APS/user-data/db/aps.db"
    assert archived_db is not None and restored_db.read_bytes() == archived_db
    with closing(admit_backup(str(restored_db)).connection) as conn:
        assert conn.execute("SELECT version FROM SchemaVersion").fetchall() == [(CURRENT_SCHEMA_VERSION,)]
        assert tuple(conn.iterdump()) == expected_db_dump
    assert (payload / "排产系统.exe").is_file() and (payload / portable_release.LAUNCHER).is_file()
    assert not (payload / "user-data").exists()


def test_archive_byte_limit_uses_closed_zip_size_and_is_exclusive(tmp_path):
    source = tmp_path / "input.bin"
    source.write_bytes(b"complete deflated archive contents" * 10)
    output = tmp_path / "good.zip"
    actual_size = ready_portable_delivery.write_archive(output, [(source, "APS/input.bin")], 80_000_000)
    assert actual_size == output.stat().st_size
    with zipfile.ZipFile(str(output)) as archive:
        assert archive.getinfo("APS/input.bin").compress_type == zipfile.ZIP_DEFLATED
        assert archive.read("APS/input.bin") == source.read_bytes()
    with pytest.raises(ValueError):
        ready_portable_delivery.write_archive(tmp_path / "at-limit.zip", [(source, "APS/input.bin")], actual_size)
    assert ready_portable_delivery.write_archive(
        tmp_path / "below-limit.zip", [(source, "APS/input.bin")], actual_size + 1) == actual_size


def test_oversized_single_file_and_limit_above_80mb_never_publish_a_delivery(tmp_path):
    payload, database, readme = ready_inputs(tmp_path)
    source = payload / "oversized.bin"
    source.write_bytes(os.urandom(32768))
    single_size = ready_portable_delivery.write_archive(
        tmp_path / "single-file.zip", [(source, "APS/oversized.bin")], 80_000_000)
    for maximum, name in ((single_size, "at-single-file-limit"), (80_000_001, "above-delivery-limit")):
        output = tmp_path / name
        with pytest.raises(ValueError):
            ready_portable_delivery.write_ready_portable_delivery(
                payload, database, readme, output, maximum_bytes=maximum)
        assert not output.exists(), "A rejected delivery must not publish partial ZIPs"
    assert source.stat().st_size == 32768


def test_outdated_v50_payload_schema_sql_is_rejected_without_publishing_delivery(tmp_path):
    payload, database, readme = ready_inputs(tmp_path)
    (payload / "schema.sql").write_text(
        "CREATE TABLE SchemaVersion (id INTEGER PRIMARY KEY CHECK(id = 1), version INTEGER NOT NULL);\n"
        "INSERT INTO SchemaVersion (id, version) VALUES (1, 50);\n",
        encoding="utf-8",
    )
    output = tmp_path / "outdated-schema-delivery"
    with pytest.raises(ValueError, match="Portable payload schema\\.sql does not match current repository schema\\.sql"):
        ready_portable_delivery.write_ready_portable_delivery(payload, database, readme, output)
    assert not output.exists()
    assert list(tmp_path.glob("aps_ready_delivery_*")) == []


def test_ready_delivery_reuses_runtime_rejections_and_requires_prepared_entries(tmp_path):
    cases = (
        ("user-data", "runtime/user data"),
        ("assets/nested/history.DB", "runtime/user data"),
        ("tools/chrome109/User Data/Default/Preferences", "runtime/user data"),
        ("missing-marker", "Portable directory is not prepared: " + re.escape(portable_release.MARKER)),
        ("missing-readme", "Portable directory is not prepared: " + re.escape(portable_release.README)),
        ("missing-acceptance", "Portable directory is not prepared: " + re.escape(portable_release.ACCEPTANCE)),
        ("empty-launcher", "Missing or empty portable payload: " + re.escape(portable_release.LAUNCHER)),
        ("历史_启动.bat", "exclusively the canonical top-level launcher \\.bat"),
    )
    for index, (name, message) in enumerate(cases):
        case = tmp_path / str(index)
        case.mkdir()
        payload, database, readme = ready_inputs(case)
        if name == "missing-marker":
            (payload / portable_release.MARKER).unlink()
        elif name == "missing-readme":
            (payload / portable_release.README).unlink()
        elif name == "missing-acceptance":
            (payload / portable_release.ACCEPTANCE).unlink()
        elif name == "empty-launcher":
            (payload / portable_release.LAUNCHER).write_bytes(b"")
        elif name == "user-data":
            (payload / name).mkdir()
        else:
            target = payload / name
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(b"existing runtime state")
        output = case / "delivery"
        with pytest.raises(ValueError, match=message):
            ready_portable_delivery.write_ready_portable_delivery(payload, database, readme, output)
        assert not output.exists()


def test_windows_entry_mapping_collisions_and_unmapped_unicode_paths_are_rejected(tmp_path):
    for index, name in enumerate(("aps.EXE", "START.cmd", "说明.txt")):
        case = tmp_path / str(index)
        case.mkdir()
        payload, database, readme = ready_inputs(case)
        (payload / name).write_bytes(b"must not overwrite a mapped entry")
        output = case / "delivery"
        with pytest.raises(ValueError):
            ready_portable_delivery.write_ready_portable_delivery(payload, database, readme, output)
        assert not output.exists()
        assert (payload / name).read_bytes() == b"must not overwrite a mapped entry"


def test_output_below_the_payload_spelled_in_another_letter_case_is_refused(tmp_path):
    payload, database, readme = ready_inputs(tmp_path)
    swapped = payload.with_name(payload.name.swapcase())
    if not swapped.exists():
        pytest.skip("The host file system distinguishes letter case")
    snapshot = sorted(payload.rglob("*"))
    for output in (swapped, swapped / "delivery", swapped / "nested" / "delivery"):
        with pytest.raises(ValueError, match="Delivery output must be outside the portable payload directory"):
            ready_portable_delivery.write_ready_portable_delivery(payload, database, readme, output)
    assert sorted(payload.rglob("*")) == snapshot
    assert list(tmp_path.glob("**/aps_ready_delivery_*")) == []


def _outdated_database(database):
    with closing(sqlite3.connect(str(database))) as conn:
        conn.execute("UPDATE SchemaVersion SET version = 50 WHERE id = 1")
        conn.commit()


@pytest.mark.parametrize(
    ("case", "error", "message"),
    (
        ("outdated", BackupIntegrityError, "SchemaVersion=50"),
        ("empty", BackupIntegrityError, "SchemaVersion=0"),
        ("device-name", ValueError, "single ASCII Win32 filename prefix"),
    ),
)
def test_initial_database_and_zip_name_are_admitted_before_any_delivery_is_published(tmp_path, case, error, message):
    payload, database, readme = ready_inputs(tmp_path)
    name = "APS_Win7_x64"
    if case == "outdated":
        _outdated_database(database)
    elif case == "empty":
        database.write_bytes(b"")
    else:
        # The ZIP name is a plain argument: it is refused before the initial database is even opened.
        name = "CON.v1"
        database.write_bytes(b"")
    output = tmp_path / "delivery"
    with pytest.raises(error, match=message):
        ready_portable_delivery.write_ready_portable_delivery(payload, database, readme, output, name=name)
    assert not output.exists()


def test_ready_delivery_packages_consistent_wal_snapshot_and_runs_lightweight_prechecks_first(tmp_path, monkeypatch):
    payload, database, readme = ready_inputs(tmp_path)
    existing_output = tmp_path / "existing-output"
    existing_output.mkdir()
    blank_readme = tmp_path / "blank-readme.txt"
    blank_readme.write_text("   \n", encoding="utf-8")

    with monkeypatch.context() as precheck_patch:
        precheck_patch.setattr(ready_portable_delivery, "admit_portable_payload",
                               lambda *_args, **_kwargs: pytest.fail("admit_portable_payload ran before lightweight precheck"))
        precheck_patch.setattr(ready_portable_delivery, "admit_backup",
                               lambda *_args: pytest.fail("admit_backup ran before lightweight precheck"))
        with pytest.raises(ValueError, match="Delivery output must be outside"):
            ready_portable_delivery.write_ready_portable_delivery(payload, database, readme, payload / "nested")
        with pytest.raises(ValueError, match="Delivery output already exists"):
            ready_portable_delivery.write_ready_portable_delivery(payload, database, readme, existing_output)
        with pytest.raises(ValueError, match="Ready-to-extract instructions are empty"):
            ready_portable_delivery.write_ready_portable_delivery(payload, database, blank_readme, tmp_path / "unused")

    # Keep an active WAL connection open so the committed row resides in aps.db-wal rather than the main aps.db file.
    close_events = []
    real_admit = ready_portable_delivery.admit_backup
    real_archive_groups = ready_portable_delivery.archive_groups

    class _CloseCountingConn:
        def __init__(self, inner):
            self._inner = inner

        def backup(self, *args, **kwargs):
            return self._inner.backup(*args, **kwargs)

        def close(self):
            close_events.append("close")
            return self._inner.close()

    monkeypatch.setattr(
        ready_portable_delivery,
        "admit_backup",
        lambda db_path: type("Admitted", (), {"connection": _CloseCountingConn(real_admit(db_path).connection)})(),
    )
    def _checked_archive_groups(*args, **kwargs):
        assert close_events == ["close"], f"expected admitted connection closed once before archive_groups, got {close_events}"
        return real_archive_groups(*args, **kwargs)

    monkeypatch.setattr(ready_portable_delivery, "archive_groups", _checked_archive_groups)

    writer = get_connection(str(database))
    try:
        writer.execute("PRAGMA journal_mode=WAL")
        writer.execute("INSERT INTO SystemConfig(config_key, config_value) VALUES ('wal_snapshot_marker', 'in_wal')")
        writer.commit()
        assert database.read_bytes()[18:20] == b"\x02\x02"
        assert (database.parent / "aps.db-wal").stat().st_size > 0
        parts = ready_portable_delivery.write_ready_portable_delivery(payload, database, readme, tmp_path / "wal-out")
    finally:
        writer.close()

    assert close_events == ["close"]
    restored = tmp_path / "wal-extracted"
    for part in parts:
        with zipfile.ZipFile(str(part)) as archive:
            archive.extractall(str(restored))
    restored_db = restored / "APS/user-data/db/aps.db"
    assert restored_db.read_bytes()[18:20] == b"\x01\x01"
    with closing(admit_backup(str(restored_db)).connection) as conn:
        row = conn.execute("SELECT config_value FROM SystemConfig WHERE config_key = 'wal_snapshot_marker'").fetchone()
        assert row == ("in_wal",)


@pytest.mark.skipif(os.name == "nt", reason="A Windows file name cannot contain a literal backslash")
def test_initial_database_whose_file_name_has_a_literal_backslash_is_admitted(tmp_path):
    payload, database, readme = ready_inputs(tmp_path)
    with closing(get_connection(str(database))) as conn, conn:
        conn.execute("INSERT INTO SystemConfig(config_key, config_value) VALUES ('backslash_marker', 'kept')")
    named = database.with_name("initial\\aps.db")
    database.rename(named)
    assert "\\" in str(named) and not (named.parent / "initial").exists()
    content = named.read_bytes()
    parts = ready_portable_delivery.write_ready_portable_delivery(payload, named, readme, tmp_path / "delivery")
    restored = tmp_path / "backslash-extracted"
    for part in parts:
        with zipfile.ZipFile(str(part)) as archive:
            archive.extractall(str(restored))
    assert named.read_bytes() == content
    with closing(admit_backup(str(restored / "APS/user-data/db/aps.db")).connection) as conn:
        row = conn.execute("SELECT config_value FROM SystemConfig WHERE config_key = 'backslash_marker'").fetchone()
        assert row == ("kept",)
