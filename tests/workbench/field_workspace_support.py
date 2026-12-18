"""AK-only Flask fixture, backed exclusively by pytest's temporary SQLite path."""

import uuid
from datetime import datetime
from io import BytesIO

import pytest
from flask import Blueprint, Flask, g, request

from tests._support.sqlite_connection import open_test_connection
from tests.workbench.execution_ledger_support import ledger_case as _ledger_fixture  # noqa: F401
from web.routes.workbench.execution import register_execution_routes
from web.routes.workbench.resources import register_resource_routes
from web.runtime_host import install_wall_clock

BASE = '/api/workbench/v1/execution'
# Field reads are POSTs; like GETs and previews they run on a query-only connection.
READS = {'workbench.field_tasks', 'workbench.field_task', 'workbench.field_file_template', 'workbench.field_file_export'}


def report_export_row(row, **overrides):
    """补齐生产完整 16 键（含末尾 2 个只读计划参考列），供测试调用 encode_reports。"""
    return {'planned_machine_label': None, 'planned_operator_label': None, **row, **overrides}


def success(response):
    assert response.status_code == 200, response.get_data(as_text=True)
    body = response.get_json()
    assert body['ok'] is True
    return body


def make_app(path):
    app = Flask('ak-field-only')
    install_wall_clock(app, datetime.now)
    app.config['TESTING'] = True
    bp = Blueprint('workbench', __name__)
    register_execution_routes(bp)
    register_resource_routes(bp)
    app.register_blueprint(bp)

    @app.before_request
    def database():
        g.db = open_test_connection(path)
        if request.method == 'GET' or request.path.endswith('/preview') or request.endpoint in READS:
            g.db.execute('PRAGMA query_only=ON')

    @app.teardown_request
    def close(error):
        g.db.close()

    return app


class FieldAPI:
    def __init__(self, case):
        self.case = case
        self.path = case.conn.execute('PRAGMA database_list').fetchone()[2]
        self.app = make_app(self.path)
        self.client = self.app.test_client()

    def read(self, suffix='/tasks', **scope):
        return success(self.client.post(BASE + suffix, json=scope))

    def detail(self, task):
        """A task as its detail shows it, with the write contexts and history the task list does not carry."""
        return self.read('/tasks/' + task['task_ref'], plan_ref=task['plan_ref'])['data']['task']

    def task(self, **scope):
        return self.detail(self.read(**scope)['data']['tasks'][0])

    def body(self, context, payload):
        return {'request_key': 'field-' + uuid.uuid4().hex, 'write_token': context['write_token'], 'input': payload}

    def create(self, values=None, task=None):
        """Record a report on ``task`` (the first listed task by default) with the write context of its detail."""
        task = self.task() if task is None else self.detail(task)
        body = self.body(task['execution']['write_context'], values or self.case.values(2))
        return success(self.client.post(BASE + '/tasks/' + task['task_ref'] + '/reports', json=body))

    def upload(self, content):
        """导入预检只收文件：不带页面范围与读票。"""
        return self.client.post(BASE + '/files/preview', data={'file': (BytesIO(content), 'field.xlsx')})

    def confirm_body(self, preview):
        return self.body(preview['data']['write_context'], {'preview_ref': preview['data']['preview_ref']})


def traced_statements(api):
    """在 ``api`` 之后每个请求的连接上依次记下执行的 SQL，返回这份记录；只给读库边界测试用，须在首个请求前调用。"""
    statements = []

    @api.app.before_request
    def trace():
        g.db.set_trace_callback(statements.append)

    return statements


@pytest.fixture(name='field_api')
def field_api(ledger_case):
    return FieldAPI(ledger_case)
