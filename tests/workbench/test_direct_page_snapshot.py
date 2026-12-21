"""Fresh calibration pagination keeps snapshot, detail and export bindings."""

import csv
import json
import re
from datetime import datetime, timedelta
from io import BytesIO, StringIO

import pytest
from flask import Blueprint, Flask, g
from openpyxl import load_workbook

from core.models.workbench_calibration import METHOD_VERSION
from core.services.workbench.calibration.service import WorkbenchCalibrationService
from tests.workbench.template_lineage_support import ledger_fixture as _ledger_fixture  # noqa: F401
from tests.workbench.template_lineage_support import lineage_case as _lineage_case  # noqa: F401
from web import public_token_registry
from web.routes.workbench.calibration import register_calibration_routes
from web.runtime_host import install_wall_clock


@pytest.mark.parametrize("suffix", ("", "/facets/operation_label"))
def test_calibration_captures_current_clock_in_snapshot_and_reuses_token_clock(lineage_case, suffix):
    from tests.workbench.execution_ledger_support import NOW

    case = lineage_case
    app = Flask("calibration-snapshot-clock")
    app.config.update(TESTING=True, SECRET_KEY="temporary-calibration-snapshot-clock")
    bp = Blueprint("calibration_snapshot_clock", __name__)
    register_calibration_routes(bp)
    app.register_blueprint(bp)

    @app.before_request
    def database():
        g.db = case.conn

    time_a = NOW
    time_b = NOW + timedelta(seconds=5)
    time_a_text = time_a.isoformat(timespec="seconds")
    time_b_text = time_b.isoformat(timespec="seconds")
    clock_state = {"now": time_a, "reads": 0}

    def current_clock():
        clock_state["reads"] += 1
        return clock_state["now"]

    install_wall_clock(app, current_clock)
    client, path = app.test_client(), "/api/workbench/v1/calibration" + suffix
    first = client.get(path)
    assert first.status_code == 200, first.get_json()
    body_a = first.get_json()
    assert body_a["meta"]["as_of"] == time_a_text
    assert clock_state["reads"] == 1
    if suffix == "":
        assert len(body_a["data"]["items"]) >= 1
        assert all(item["generated_at"] == time_a_text for item in body_a["data"]["items"])

    clock_state["now"] = time_b
    second = client.get(path)
    assert second.status_code == 200, second.get_json()
    body_b = second.get_json()
    assert body_b["meta"]["as_of"] == time_b_text
    assert clock_state["reads"] == 2
    if suffix == "":
        assert len(body_b["data"]["items"]) >= 1
        assert all(item["generated_at"] == time_b_text for item in body_b["data"]["items"])

    replayed = client.get(path, query_string={"snapshot_ref": body_a["meta"]["snapshot_ref"]})
    assert replayed.status_code == 200, replayed.get_json()
    body_replay = replayed.get_json()
    assert body_replay["data"] == body_a["data"]
    assert body_replay["meta"]["as_of"] == time_a_text
    assert clock_state["reads"] == 2
    if suffix == "":
        assert all(item["generated_at"] == time_a_text for item in body_replay["data"]["items"])


def test_calibration_restores_page_once_and_keeps_scope_source_and_expiry(lineage_case, monkeypatch, record_property):
    case = lineage_case
    case.conn.execute("INSERT INTO PartOperations(part_no,seq,op_type_id,op_type_name,source,setup_us,unit_us) "
                      "VALUES ('P1',2,'T1','second template','internal',0,7200000000)")
    case.conn.commit()
    app = Flask("calibration-direct-page")
    install_wall_clock(app, datetime.now)
    app.config.update(TESTING=True, SECRET_KEY="temporary-calibration-direct-page")
    bp = Blueprint("calibration_direct_page", __name__)
    register_calibration_routes(bp)
    app.register_blueprint(bp)

    @app.before_request
    def database():
        g.db = case.conn

    client, path, calls = app.test_client(), "/api/workbench/v1/calibration", []
    original = WorkbenchCalibrationService.read

    def captured(reader, query, **kwargs):
        calls.append(query.number)
        return original(reader, query, **kwargs)

    query = {"page": 2, "size": 1}
    before = case.conn.total_changes
    with monkeypatch.context() as patch:
        patch.setattr(WorkbenchCalibrationService, "read", captured)
        response = client.get(path, query_string=query)
    assert response.status_code == 200, response.get_json()
    direct = response.get_json()
    assert calls == [2] and direct["data"]["page"] == {"number": 2, "size": 1, "total": 2, "pages": 2}
    assert len(direct["data"]["items"]) == 1
    assert direct["meta"]["source"] == "production" and response.headers["Cache-Control"] == "no-store"
    record_property("direct_page", 2)
    record_property("fact_query_calls", len(calls))
    record_property("data_fields", sorted(direct["data"]))
    token = direct["meta"]["snapshot_ref"]
    from web.routes.workbench import read_context

    resolves, original_resolve = [], read_context.resolve_public_token

    def resolved(*args, **kwargs):
        resolves.append(args[1])
        return original_resolve(*args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(read_context, "resolve_public_token", resolved)
        repeated = client.get(path, query_string={**query, "snapshot_ref": token}).get_json()
    assert resolves == [token]
    assert repeated["data"] == direct["data"] and repeated["meta"].keys() == direct["meta"].keys()
    assert repeated["meta"]["request_ref"] != direct["meta"]["request_ref"]
    assert all(repeated["meta"][key] == value for key, value in direct["meta"].items() if key != "request_ref")
    selected = direct["data"]["items"][0]["suggestion_ref"]
    for target in (path + "/export", path + "/" + selected):
        missing = client.get(target, query_string=query)
        assert missing.status_code == 400 and missing.get_json()["error"]["code"] == "snapshot_required"
        bound = client.get(target, query_string={**query, "snapshot_ref": token})
        assert bound.status_code == 200, bound.get_json()
    for format_name in ("csv", "xlsx"):
        exported = client.get(path + "/export", query_string={**query, "snapshot_ref": token, "format": format_name})
        assert exported.status_code == 200
        if format_name == "csv":
            values = list(csv.reader(StringIO(exported.data.decode("utf-8-sig"))))
        else:
            workbook = load_workbook(BytesIO(exported.data), read_only=True)
            try:
                values = list(workbook.worksheets[0].values)
            finally:
                workbook.close()
        assert len(values[0]) == 22 and tuple(values[0][3:5]) == ("工序名称", "工序来源")
        assert len(values) == 3 and all(len(row) == 22 and row[4] == "自制" for row in values[1:])
    wrong_scope = client.get(path, query_string={**query, "source": "external", "snapshot_ref": token})
    assert wrong_scope.status_code == 409 and wrong_scope.get_json()["error"]["code"] == "snapshot_stale"
    beyond_bound = client.get(path, query_string={"page": 3, "size": 1, "snapshot_ref": token})
    assert beyond_bound.status_code == 409 and beyond_bound.get_json()["error"]["code"] == "snapshot_stale"
    clamped = client.get(path, query_string={"page": 9, "size": 1}).get_json()
    assert clamped["data"]["page"] == {"number": 2, "size": 1, "total": 2, "pages": 2}
    assert len(clamped["data"]["items"]) == 1
    empty_clamped = client.get(path, query_string={"page": 5, "size": 1, "query": "NO_SUCH_CALIBRATION"}).get_json()
    assert empty_clamped["data"]["page"] == {"number": 1, "size": 1, "total": 0, "pages": 1}
    assert empty_clamped["data"]["items"] == []
    now = public_token_registry.time.time()
    with monkeypatch.context() as patch:
        patch.setattr(public_token_registry.time, "time", lambda: now + 901)
        expired = client.get(path, query_string={**query, "snapshot_ref": token})
    assert expired.status_code == 409 and expired.get_json()["error"]["code"] == "snapshot_stale"
    assert case.conn.total_changes == before


def test_token_bindings_share_facts_preserve_types_and_own_their_lifetime(monkeypatch):
    import pytest

    from core.errors import ValidationError
    from core.models.content import content_text
    from core.models.workbench_command import WorkbenchCommandRejected
    from web.routes.workbench import read_context, write_context

    app = Flask("direct-token-values")
    clock = [1000.0]
    monkeypatch.setattr(public_token_registry.time, "time", lambda: clock[0])
    with app.app_context():
        snapshot = content_text({"facts": list(range(1000))})
        issue_context = write_context.issue_write_context.for_snapshot(snapshot)
        tokens = [issue_context(str(index), ["save"])["write_token"] for index in range(100)]
        reopened = write_context.issue_write_context.for_snapshot(str(snapshot))
        assert [reopened(str(index), ["save"])["write_token"] for index in range(100)] == tokens
        bindings = [public_token_registry.resolve_public_token(write_context._SCOPE, token, message="expired", field="token")
                    for token in tokens]
        # The bindings keep only the 16-byte digest of the facts, never the facts themselves.
        assert all(binding.snapshot == read_context.fact_value(snapshot) for binding in bindings)
        assert len(bindings[0].snapshot[1]) == 16
        indexes = public_token_registry._registry()[write_context._SCOPE]["by_value"]
        assert len(indexes) == 1 and len(next(iter(indexes.values()))) == 100
        assert write_context.issue_write_context("0", ["save"], snapshot)["write_token"] == tokens[0]
        # An independent retained reference survives expiry of the original read token.
        read = read_context.bind_read_snapshot({"kind": "source"}, snapshot, as_of=datetime(2026, 10, 18, 4, 0))
        binding = read_context.resolve_read_snapshot(read["snapshot_ref"])
        clock[0] += 800
        retained = public_token_registry.issue_public_token("retained", binding, key="one", ttl_seconds=900)
        clock[0] += 101
        with pytest.raises(ValidationError):
            public_token_registry.resolve_public_token(read_context._SCOPE, read["snapshot_ref"], message="expired", field="token")
        assert public_token_registry.resolve_public_token("retained", retained, message="expired", field="token") is binding
        with pytest.raises(WorkbenchCommandRejected):
            write_context.admit_write_context(tokens[0], "0", "save").confirm(snapshot)


def test_direct_token_reissue_keeps_old_expiry_and_lru_drops_empty_groups(monkeypatch):
    import pytest

    from core.errors import ValidationError

    app = Flask("direct-token-expiry")
    clock = [1000.0]
    monkeypatch.setattr(public_token_registry.time, "time", lambda: clock[0])
    with app.app_context():
        value = object()
        issuer = public_token_registry.PublicTokenIssuer("values", group="facts", ttl_seconds=100)
        first, expiry = issuer.issue_with_expiry(value, key="row")
        clock[0] = 1060
        second, next_expiry = issuer.issue_with_expiry(value, key="row")
        assert first != second and expiry == 1100 and next_expiry == 1160
        assert public_token_registry.resolve_public_token("values", first, message="expired", field="token") is value
        clock[0] = 1100
        with pytest.raises(ValidationError):
            public_token_registry.resolve_public_token("values", first, message="expired", field="token")
        assert public_token_registry.resolve_public_token("values", second, message="expired", field="token") is value
        state = public_token_registry._registry()["values"]
        public_token_registry.drop_public_token("values", second)
        assert not state["by_value"]
        current, _ = public_token_registry.issue_public_token_with_expiry("values", value, key="row", group="facts", ttl_seconds=100)
        assert issuer.issue_with_expiry(value, key="row")[0] == current
        monkeypatch.setattr(public_token_registry, "_MAX_SCOPE_TOKENS", 2)
        issue = lambda value: public_token_registry.issue_public_token("lru", value, key=value, ttl_seconds=100)  # noqa: E731
        resolve = lambda token: public_token_registry.resolve_public_token("lru", token, message="expired", field="token")  # noqa: E731
        old = issue("old")
        clock[0] += 1
        active = issue("active")
        clock[0] += 1
        lru = public_token_registry._registry()["lru"]
        assert list(lru["tokens"]) == [old, active]
        # Reusing the least recently used token at the limit moves it to the recent end and evicts nothing.
        assert issue("old") == old and list(lru["tokens"]) == [active, old]
        third = issue("third")
        assert list(lru["tokens"]) == [old, third]
        with pytest.raises(ValidationError):
            resolve(active)
        # Resolving moves a token to the recent end as well.
        resolve(old)
        assert list(lru["tokens"]) == [third, old]
        issue("fourth")
        assert resolve(old) == "old" and len(lru["tokens"]) == 2
        with pytest.raises(ValidationError):
            resolve(third)


def test_new_read_times_and_write_subjects_share_one_registered_fact_digest(monkeypatch):
    import hashlib

    import pytest

    from core.models.workbench_command import WorkbenchCommandRejected
    from web.routes.workbench import read_context, write_context

    app, clock = Flask("canonical-binding-retention"), [1000.0]
    monkeypatch.setattr(public_token_registry.time, "time", lambda: clock[0])
    with app.app_context():
        text = "canonical manufacturing facts " * 1000
        read_tokens, write_tokens = [], []
        for index in range(6):
            copied = ("fresh:" + text)[6:]
            assert copied == text and copied is not text
            read = read_context.bind_read_snapshot({"kind": "batch"}, copied, as_of="2026-10-18T04:00:0" + str(index))
            read_tokens.append(read["snapshot_ref"])
            write_tokens.append(write_context.issue_write_context(str(index), ["save"], copied)["write_token"])
        reads = [read_context.resolve_read_snapshot(token) for token in read_tokens]
        writes = [public_token_registry.resolve_public_token(write_context._SCOPE, token, message="expired", field="token")
                  for token in write_tokens]
        assert len(set(read_tokens)) == len(read_tokens)
        digest = ("text", hashlib.blake2b(text.encode("utf-8"), digest_size=16).digest())
        assert all(row.fingerprint == digest for row in reads) and all(row.snapshot == digest for row in writes)
        # Every read time and every write subject joins the one registered group of that digest.
        registry = public_token_registry._registry()
        assert list(registry[read_context._SCOPE]["by_value"]) == [digest]
        assert list(registry[write_context._SCOPE]["by_value"]) == [digest]
        for index, token in enumerate(write_tokens):
            write_context.admit_write_context(token, str(index), "save").confirm(text)
        with pytest.raises(WorkbenchCommandRejected):
            write_context.admit_write_context(write_tokens[0], "0", "save").confirm(text + " changed")
        assert read_context.rebind_read_snapshot({"kind": "batch"}, text, read_tokens[0])["snapshot_ref"] == read_tokens[0]
        clock[0] = 1451.0
        refreshed = write_context.issue_write_context("0", ["save"], ("fresh:" + text)[6:])["write_token"]
        assert refreshed != write_tokens[0]
        renewed = public_token_registry.resolve_public_token(write_context._SCOPE, refreshed, message="expired", field="token")
        assert renewed.snapshot == digest and list(registry[write_context._SCOPE]["by_value"]) == [digest]
        write_context.admit_write_context(write_tokens[0], "0", "save").confirm(text)
        clock[0] = 1900.0
        with pytest.raises(WorkbenchCommandRejected):
            write_context.admit_write_context(write_tokens[0], "0", "save").confirm(text)
        write_context.admit_write_context(refreshed, "0", "save").confirm(text)


def test_eviction_that_empties_the_issuers_group_registers_the_group_again(monkeypatch):
    from core.errors import ValidationError

    app, clock = Flask("lru-detached-group"), [1000.0]
    monkeypatch.setattr(public_token_registry.time, "time", lambda: clock[0])
    monkeypatch.setattr(public_token_registry, "_MAX_SCOPE_TOKENS", 1)
    with app.app_context():
        issuer = public_token_registry.PublicTokenIssuer("lru-group", group=("facts", "same"), ttl_seconds=100)
        first, _ = issuer.issue_with_expiry("one", key="first")
        state = public_token_registry._registry()["lru-group"]
        assert state["by_value"] == {("facts", "same"): {"first": first}}
        # Registering the second token evicts the first, which empties and removes their group; the second
        # token then registers the group again on its own.
        second, _ = issuer.issue_with_expiry("two", key="second")
        assert list(state["tokens"]) == [second]
        assert state["by_value"] == {("facts", "same"): {"second": second}}
        assert issuer.issue_with_expiry("two", key="second")[0] == second
        with pytest.raises(ValidationError):
            public_token_registry.resolve_public_token("lru-group", first, message="expired", field="token")


def test_expired_tokens_leave_the_heap_and_dropped_ones_trigger_one_rebuild(monkeypatch):
    app, clock = Flask("lazy-expiry-heap"), [1000.0]
    monkeypatch.setattr(public_token_registry.time, "time", lambda: clock[0])
    with app.app_context():
        issue = lambda value: public_token_registry.issue_public_token("heap", value, key=value, ttl_seconds=100)  # noqa: E731
        expiring = issue("expiring")
        clock[0] += 101
        fresh = issue("fresh")
        state = public_token_registry._registry()["heap"]
        # The expired heap top leaves the tokens and its key leaves the reverse index with it.
        assert expiring not in state["tokens"] and dict(state["by_value"][None]) == {"fresh": fresh}
        tokens = [issue("value-" + str(index)) for index in range(99)]
        for token in tokens:
            public_token_registry.drop_public_token("heap", token)
        assert len(state["expiries"]) == 100 and len(state["tokens"]) == 1
        issue("after")
        assert len(state["expiries"]) == len(state["tokens"]) == 2


def test_group_binding_runs_under_lock_joins_the_equal_group_and_failure_leaves_no_group(monkeypatch):
    import pytest

    app, held = Flask("canonical-binding-lock"), []
    original_lock = public_token_registry._LOCK

    class ObservedLock:
        def __enter__(self):
            original_lock.acquire()
            held.append(True)

        def __exit__(self, *args):
            held.pop()
            original_lock.release()

    monkeypatch.setattr(public_token_registry, "_LOCK", ObservedLock())
    with app.app_context():
        first = public_token_registry.PublicTokenIssuer("bound-lock", group=("facts", "same"), ttl_seconds=100)
        old, _ = first.issue_bound_with_expiry(lambda group: group, key="old")
        copied = tuple(["facts", "same"])
        second = public_token_registry.PublicTokenIssuer("bound-lock", group=copied, ttl_seconds=100)

        def bind(group):
            assert held and group is copied
            return {"facts": group}

        new, _ = second.issue_bound_with_expiry(bind, key="new")
        assert public_token_registry.resolve_public_token("bound-lock", new, message="expired", field="token") == {
            "facts": public_token_registry.resolve_public_token("bound-lock", old, message="expired", field="token")}
        # An equal group is the same reverse-index group: both keys live in it.
        assert public_token_registry._registry()["bound-lock"]["by_value"] == {("facts", "same"): {"old": old, "new": new}}
        failed = public_token_registry.PublicTokenIssuer("bound-failure", group=("facts", "different"), ttl_seconds=100)

        def fail(_group):
            raise RuntimeError("binding failed")

        with pytest.raises(RuntimeError, match="binding failed"):
            failed.issue_bound_with_expiry(fail, key="row")
        state = public_token_registry._registry()["bound-failure"]
        assert not state["tokens"] and not state["by_value"]
        recovered, _ = failed.issue_bound_with_expiry(lambda group: group, key="row")
        assert public_token_registry.resolve_public_token("bound-failure", recovered, message="expired", field="token") == ("facts", "different")


@pytest.mark.parametrize("source,label", (("internal", "自制"), ("external", "外协"), ("unknown", "未确认")))
def test_calibration_export_source_labels_are_shared_by_csv_and_xlsx(source, label):
    from core.services.workbench.calibration.export import _cell

    assert _cell("source", source) == label


@pytest.mark.parametrize("basis,label", (
    ("old_unknown", "旧定额未填写"), ("old_zero", "旧定额为 0"), ("suggestion_unavailable", "暂无建议"),
    ("relative", "按旧定额计算相对偏差"),
))
def test_calibration_export_writes_every_deviation_basis_in_chinese(basis, label):
    from core.services.workbench.calibration.export import _cell

    assert _cell("deviation_basis", basis) == label


def test_calibration_export_files_show_deviation_state_and_exclusion_reasons_in_chinese(lineage_case):
    from tests.workbench.template_lineage_support import completed, create

    case = lineage_case
    # 旧定额 5 小时、5 条完工记录的中位数 3 小时：偏差是 -40%，文件照写带正负的数，不写筛选用的绝对值。
    case.conn.execute("UPDATE PartOperations SET unit_us=18000000000 WHERE id=?", (case.template_id,))
    case.conn.commit()
    create(case, "CAL-UNREPORTED-001")
    completed(case, [1, 2, 3, 4, 5], prefix="CAL-ELIGIBLE", version=2)
    app = Flask("calibration-export-chinese")
    install_wall_clock(app, datetime.now)
    app.config.update(TESTING=True, SECRET_KEY="temporary-calibration-export-chinese")
    bp = Blueprint("calibration_export_chinese", __name__)
    register_calibration_routes(bp)
    app.register_blueprint(bp)

    @app.before_request
    def database():
        g.db = case.conn

    client = app.test_client()

    def download(token):
        tables = {}
        for format_name in ("csv", "xlsx"):
            exported = client.get("/api/workbench/v1/calibration/export",
                                  query_string={"snapshot_ref": token, "format": format_name})
            assert exported.status_code == 200, exported.get_json()
            if format_name == "csv":
                tables[format_name] = list(csv.reader(StringIO(exported.data.decode("utf-8-sig"))))
            else:
                book = load_workbook(BytesIO(exported.data), read_only=True)
                try:
                    tables[format_name] = [["" if cell is None else str(cell) for cell in row]
                                           for row in book["校准建议"].iter_rows(values_only=True)]
                finally:
                    book.close()
        return tables

    tables = download(client.get("/api/workbench/v1/calibration").get_json()["meta"]["snapshot_ref"])
    # 两种文件写同一套中文：偏差计算状态不写代码，剔除原因按详情页写法注条数，不写带代码的原始结构。
    expected = [("按旧定额计算相对偏差",
                 "尚无逐次报工记录，暂不能计算单件工时。（2 条记录）；"
                 "这条报工记录没有记下它是按哪道模板工序、哪个版本建的；同零件或同工序号不算对得上。（1 条记录）")]
    for header, *rows in tables.values():
        assert "计算方法编号" in header
        assert [(row[header.index("偏差计算状态")], row[header.index("剔除原因")]) for row in rows] == expected
        assert [float(row[header.index("偏差百分比")]) for row in rows] == [-40]
        # 生成时间与数据截至写空格分隔的工厂本地时刻。
        assert all(re.fullmatch(r"\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}", row[header.index(name)])
                   for row in rows for name in ("生成时间", "数据截至"))

    # 带筛选导出：筛选范围按页面筛选栏与表头写中文，限定零件写图号与零件名，列筛选写页面筛选框里的字；
    # “全选”的列（不显示、没有值）页面不算已筛选，也不写；来源限制写中文原因。
    (item,) = client.get("/api/workbench/v1/calibration").get_json()["data"]["items"]
    (option,) = client.get("/api/workbench/v1/calibration/facets/absolute_deviation_percent").get_json()["data"]["options"]
    scope = {"query": "Part", "part_ref": item["part_ref"], "source": "internal", "status": "suggested", "sort": "sample_count",
             "direction": "desc", "column_filters": json.dumps({
                 "absolute_deviation_percent": {"mode": "include", "values": [option["key"]]},
                 "status": {"mode": "exclude", "values": []}})}
    token = client.get("/api/workbench/v1/calibration", query_string=scope).get_json()["meta"]["snapshot_ref"]
    exported = client.get("/api/workbench/v1/calibration/export",
                          query_string={**scope, "snapshot_ref": token, "format": "xlsx"})
    assert exported.status_code == 200, exported.get_json()
    book = load_workbook(BytesIO(exported.data), read_only=True)
    try:
        metadata = {row[0]: row[1] for row in book["范围与计算方式"].iter_rows(values_only=True)}
    finally:
        book.close()
    assert option["label"].endswith(" %")
    assert metadata["筛选范围"] == (
        "计算方法编号：" + METHOD_VERSION + " · 搜索：Part · 限定零件：P1 · Part · 工序来源：自制 · 状态：已有建议"
        " · 排序：可用记录数 · 顺序：降序 · 筛选偏差：只显示 " + option["label"])
    assert metadata["来源限制"] == "部分完工记录未关联工艺模板，未参与校准。"

    # 旧定额没填、还没有完工记录的模板：两种文件里三个缺值格与页面表格同词，不写笼统的“暂无数据”。
    case.conn.execute("INSERT INTO PartOperations(part_no,seq,op_type_id,op_type_name,source,setup_us,unit_us) "
                      "VALUES ('P1',2,'T1','Turning','internal',0,NULL)")
    case.conn.commit()
    listing = client.get("/api/workbench/v1/calibration").get_json()
    (pending,) = [row for row in listing["data"]["items"] if row["old_unit_hours"] is None]
    assert (pending["suggested_unit_hours"], pending["deviation_percent"], pending["status"]) == (None, None, "insufficient_data")
    missing = ("旧单件定额（小时）", "建议单件定额（小时）", "偏差百分比")
    for header, *rows in download(listing["meta"]["snapshot_ref"]).values():
        (row,) = [row for row in rows if row[header.index("模板工序编号")] == pending["template_operation_ref"]]
        assert [row[header.index(name)] for name in missing] == ["未填写", "暂无建议", "未计算"]


def test_calibration_filter_values_read_back_the_labels_their_cells_show(lineage_case):
    """列筛选只存单元格身份键：按键读回的字与造格时页面显示的字相同，含缺值和带单位两种。"""
    from core.models.workbench_calibration import TABLE_COLUMNS
    from core.services.workbench.calibration.table import column_cell, filter_value_label
    from tests.workbench.template_lineage_support import calibration, completed

    case = lineage_case
    case.conn.execute("UPDATE PartOperations SET unit_us=5400000000 WHERE id=?", (case.template_id,))
    case.conn.execute(
        "INSERT INTO PartOperations(part_no,seq,op_type_id,op_type_name,source,setup_us,unit_us) "
        "VALUES ('P1',2,'T1','Turning','internal',0,NULL)"
    )
    case.conn.commit()
    completed(case, [1.2, 1.2, 1.2, 1.2, 1.2])

    evaluated = calibration(case).rows
    (suggested,) = [row for row in evaluated if row.status == "suggested"]
    (pending,) = [row for row in evaluated if row.old_unit_us is None]
    assert (suggested.old_unit_us, suggested.suggested_unit_us) == (5_400_000_000, 4_320_000_000)
    assert (pending.suggested_unit_us, pending.status) == (None, "insufficient_data")
    for row in (pending, suggested):
        for column in TABLE_COLUMNS:
            cell = column_cell(row, column)
            assert filter_value_label(column, cell.key) == cell.label, column
    assert [
        column_cell(pending, column).label
        for column in ("old_unit_hours", "suggested_unit_hours", "absolute_deviation_percent")
    ] == ["未填写", "暂无建议", "未计算"]
    assert column_cell(suggested, "absolute_deviation_percent").label == "-20 %"


_CALIBRATION_DUPLICATE = "筛选条件里有重复的列，请重新选择。"


@pytest.mark.parametrize("suffix,query,message", [
    ("/facets/operation_label", {"scope": '{"query": "a", "query": "b"}'}, _CALIBRATION_DUPLICATE),
    ("/facets/operation_label", {"scope": '{"query": NaN}'}, "列筛选内容读不出来，筛选没有变化。请点「清除筛选」后重新选择。"),
    ("/facet-selection/status", {"scope": '{"column_filters": {"part_no": {"mode": "include", "values": [1e999]}}}'},
     "列筛选内容读不出来，筛选没有变化。请点「清除筛选」后重新选择。"),
    ("", {"column_filters": '{"status": {"mode": "include", "values": []}, "status": {"mode": "exclude", "values": []}}'},
     _CALIBRATION_DUPLICATE),
    ("", {"column_filters": '{"status": {"mode": "include", "values": [Infinity]}}'},
     "列筛选内容读不出来，当前筛选没有变化。请点「清除筛选」后重新选择。"),
    ("/export", {"column_filters": '{"status": -Infinity}', "snapshot_ref": "x"},
     "列筛选内容读不出来，当前筛选没有变化。请点「清除筛选」后重新选择。"),
    ("", {"column_filters": '{"status": '}, "列筛选内容读不出来，当前筛选没有变化。请点「清除筛选」后重新选择。"),
])
def test_calibration_query_json_rejects_duplicate_keys_and_nonfinite_numbers_with_route_texts(suffix, query, message):
    app = Flask("calibration-strict-json")
    app.config.update(TESTING=True, SECRET_KEY="temporary-calibration-strict-json")
    bp = Blueprint("calibration_strict_json", __name__)
    register_calibration_routes(bp)
    app.register_blueprint(bp)
    response = app.test_client().get("/api/workbench/v1/calibration" + suffix, query_string=query)
    body = response.get_json()
    assert response.status_code == 400 and body["ok"] is False and body["error"]["code"] == "invalid_input", body
    assert body["error"]["message"] == message


def test_calibration_list_uses_execution_states_with_zero_schedule_or_unselected_report_queries(
    lineage_case, monkeypatch
):
    from core.models.workbench_calibration import CalibrationQuery
    from core.services.workbench.calibration import samples as calibration_samples
    from core.services.workbench.calibration.facts import evaluate_calibration
    from core.services.workbench.calibration.service import calibration_workspace, suggestion_detail
    from data.repositories.workbench_calibration_query_repo import WorkbenchCalibrationQueryRepository
    from data.repositories.workbench_execution_repo import WorkbenchExecutionRepository
    from tests.workbench.execution_ledger_support import NOW
    from tests.workbench.template_lineage_support import completed, create

    case = lineage_case
    create(case, "CAL-UNREPORTED-001")
    create(case, "CAL-UNREPORTED-002")
    completed(case, [1, 2, 3, 4, 5], prefix="CAL-ELIGIBLE", version=2)

    op_calls, task_calls, rev_calls, selected_ref_calls = [], [], [], []
    orig_ops = WorkbenchExecutionRepository.operation_rows
    orig_selected_refs = WorkbenchCalibrationQueryRepository.selected_report_refs
    orig_content = calibration_samples.content_text

    monkeypatch.setattr(
        WorkbenchExecutionRepository,
        "operation_rows",
        lambda repo, refs: (op_calls.append(list(refs)), orig_ops(repo, refs))[1],
    )
    orig_tasks = WorkbenchExecutionRepository.in_use_task_rows
    monkeypatch.setattr(
        WorkbenchExecutionRepository,
        "in_use_task_rows",
        lambda repo, refs, plan_ref: (task_calls.append(list(refs)), orig_tasks(repo, refs, plan_ref))[1],
    )
    monkeypatch.setattr(
        WorkbenchCalibrationQueryRepository,
        "selected_report_refs",
        lambda repo, refs, *, limit: (selected_ref_calls.append(list(refs)), orig_selected_refs(repo, refs, limit=limit))[1],
    )
    monkeypatch.setattr(
        calibration_samples,
        "content_text",
        lambda value, **kw: (rev_calls.append(value), orig_content(value, **kw))[1],
    )

    service = WorkbenchCalibrationService(case.conn)
    with service.read_snapshot():
        read = service.read(CalibrationQuery())
        assert op_calls == [] and task_calls == []
        assert selected_ref_calls == [] and rev_calls == []
    evaluated = evaluate_calibration(read, as_of=NOW)
    list_data = calibration_workspace(
        evaluated,
        CalibrationQuery(),
        clamp_page=True,
        check_suggestion_ref=None,
        generated_at=NOW.isoformat(timespec="seconds"),
    )
    assert op_calls == [] and task_calls == []
    assert selected_ref_calls == [] and rev_calls == []
    assert all(
        not {"sample_refs", "sample_revisions", "exclusion_reasons", "template_snapshot"}.intersection(item)
        for item in list_data["items"]
    )
    suggestion_ref = list_data["items"][0]["suggestion_ref"]

    rev_calls.clear()
    with service.read_snapshot() as ledger_scope:
        detail = service.read_detail(
            ledger_scope,
            CalibrationQuery(),
            suggestion_ref,
            bind_snapshot=lambda _c: {"snapshot_ref": "s", "as_of": "2026-09-09T12:00:00"},
        )
    detail_data = suggestion_detail(detail, CalibrationQuery(), as_of=NOW)
    assert len(detail_data["samples"]) == 8 and len(rev_calls) == 1 + len(detail_data["samples"])
    assert {"sample_refs", "sample_revisions", "exclusion_reasons", "template_snapshot"}.issubset(
        detail_data["suggestion"]
    )
    assert all(isinstance(row["sample_revision"], str) and row["sample_revision"] for row in detail_data["samples"])

    app = Flask("calibration-routes-direct")
    install_wall_clock(app, datetime.now)
    app.config.update(TESTING=True, SECRET_KEY="temporary-calibration-routes-direct")
    bp = Blueprint("calibration_routes_direct", __name__)
    register_calibration_routes(bp)
    app.register_blueprint(bp)

    @app.before_request
    def database():
        g.db = case.conn

    client = app.test_client()
    stale = client.get("/api/workbench/v1/calibration", query_string={"snapshot_ref": "invalid"})
    assert stale.status_code == 409
    ok_list = client.get("/api/workbench/v1/calibration")
    assert ok_list.status_code == 200
    token = ok_list.get_json()["meta"]["snapshot_ref"]
    ok_facets = client.get("/api/workbench/v1/calibration/facets/operation_label")
    assert ok_facets.status_code == 200
    ok_detail = client.get(f"/api/workbench/v1/calibration/{suggestion_ref}", query_string={"snapshot_ref": token})
    assert ok_detail.status_code == 200


def test_shared_receipt_classification_route_boundaries_and_dashboard_stored_rows(schema_conn, tmp_path):
    from urllib.parse import unquote

    from core.models.workbench_dashboard import empty_handling
    from core.services.workbench.dashboard.policy import read_stored
    from core.shared.strict_json import canonical_json
    from data.repositories.workbench_dashboard_repo import WorkbenchDashboardRepository
    from web.routes.workbench.batches import register_batch_routes
    from web.routes.workbench.calendars import register_calendar_routes
    from web.routes.workbench.materials import register_material_routes
    from web.routes.workbench.resources import register_resource_routes
    from web.routes.workbench.system_routes import register_system_maintenance_routes

    log_dir = tmp_path / "logs"
    backup_dir = tmp_path / "backups"
    log_dir.mkdir(parents=True, exist_ok=True)
    backup_dir.mkdir(parents=True, exist_ok=True)

    app = Flask("shard-d-route-contracts")
    install_wall_clock(app, datetime.now)
    app.config.update(
        TESTING=True,
        SECRET_KEY="temporary-shard-d-route-contracts",
        DATABASE_PATH=str(tmp_path / "schema.db"),
        LOG_DIR=str(log_dir),
        BACKUP_DIR=str(backup_dir),
        WORKBENCH_SYSTEM_JOURNAL_DIR=str(tmp_path / "journal"),
    )
    bp = Blueprint("shard_d_routes", __name__)
    register_material_routes(bp)
    register_resource_routes(bp)
    register_calendar_routes(bp)
    register_batch_routes(bp)
    register_system_maintenance_routes(bp)
    app.register_blueprint(bp)

    @app.before_request
    def _bind_db():
        g.db = schema_conn

    client = app.test_client()

    # #41: 物料、资料、日历命令入口按领域主语参数化且非法 request_key 不污染 g.workbench_request_key
    for path, subject in (
        ("/api/workbench/v1/entities/material/create", "物料"),
        ("/api/workbench/v1/entities/machine/create", "资料"),
        ("/api/workbench/v1/calendar/upsert", "日历"),
    ):
        resp = client.post(path, json={"only": "incomplete"})
        assert resp.status_code == 400
        assert f"{subject}还没有保存" in resp.get_json()["error"]["message"]

    # #43: batch_detail 拒绝重复同名 snapshot_ref 参数
    dup_resp = client.get(
        "/api/workbench/v1/entities/batch/" + ("a" * 48),
        query_string=[("snapshot_ref", "first"), ("snapshot_ref", "second")],
    )
    assert dup_resp.status_code == 400
    assert dup_resp.get_json()["error"]["code"] == "invalid_input"

    # #40: 系统诊断包文件名不再伪称“已脱敏”
    logs_resp = client.get("/api/workbench/v1/system/logs")
    assert logs_resp.status_code == 200
    snap_ref = logs_resp.get_json()["meta"]["snapshot_ref"]
    zip_resp = client.get("/api/workbench/v1/system/logs/export/zip", query_string={"snapshot_ref": snap_ref})
    assert zip_resp.status_code == 200
    disposition = unquote(zip_resp.headers["Content-Disposition"])
    assert "系统诊断包.zip" in disposition
    assert "已脱敏" not in disposition

    # #48: WorkbenchDashboardRepository.stored_rows 不再产出假字段
    batch_ref = "b" * 48
    schema_conn.execute(
        "INSERT INTO WorkbenchEntityRefs(ref,kind,entity_key,active,revision) VALUES (?,?,?,?,?)",
        (batch_ref, "batch", "B-DASH-01", 1, 1),
    )
    item_ref = schema_conn.execute(
        "SELECT item_ref FROM WorkbenchDashboardItems WHERE category='delivery' AND batch_ref=?",
        (batch_ref,),
    ).fetchone()[0]
    handling = {**empty_handling(), "status": "following", "owner": "张三"}
    origin = {"item_ref": item_ref, "category": "delivery", "source": {"batch_ref": batch_ref}}
    schema_conn.execute(
        "INSERT INTO WorkbenchDashboardStates(item_ref,revision,handling_json,origin_json,updated_at) VALUES (?,?,?,?,?)",
        (
            item_ref,
            1,
            canonical_json(handling),
            canonical_json(origin),
            "2026-10-16T08:00:00",
        ),
    )
    repo = WorkbenchDashboardRepository(schema_conn)
    raw_row, = list(repo.stored_rows(10))
    assert not {"_stored_body_bytes", "_tail_after_json", "_receipt_ref"}.intersection(raw_row)
    stored, identities = read_stored(repo)
    assert stored[item_ref]["handling"]["status"] == "following"
    assert identities[item_ref]["item_ref"] == item_ref


def test_admitted_write_context_confirm_rechecks_token_liveness_after_lock_wait(monkeypatch):
    """第 0 步纯内存准入后、进写锁等待期间若写票过期，.confirm() 即使面对未变化的事实也必须拒绝 stale_write。"""
    from core.models.workbench_command import WorkbenchCommandRejected
    from web.routes.workbench import write_context

    app, clock = Flask("admitted-confirm-expiry"), [2000.0]
    monkeypatch.setattr(public_token_registry.time, "time", lambda: clock[0])
    with app.app_context():
        facts = {"version": 1, "qty": 10}
        token = write_context.issue_write_context("batch-1", ["batch.update"], facts)["write_token"]
        ticket = write_context.admit_write_context(token, "batch-1", "batch.update")
        ticket.confirm(facts)
        # 模拟等锁期间超过写票 15 分钟 TTL。
        clock[0] += 15 * 60 + 1
        with pytest.raises(WorkbenchCommandRejected) as expired:
            ticket.confirm(facts)
        assert expired.value.code == "stale_write"
