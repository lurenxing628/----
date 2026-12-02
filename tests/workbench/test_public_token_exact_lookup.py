"""Opaque public tokens resolve only as the exact issued string."""

import pytest
from flask import Flask

from core.errors import ValidationError
from tests.workbench.batch_support import BASE, assert_error, batch_database, list_data
from web import public_token_registry

_batch_fixture = batch_database


@pytest.fixture(name="registry_app")
def isolated_registry_app():
    app = Flask(__name__)
    with app.app_context():
        yield app


def _resolve(token):
    return public_token_registry.resolve_public_token("exact", token, message="expired", field="token")


def test_padded_or_non_text_token_is_rejected_without_touching_the_issued_one(registry_app):
    token = public_token_registry.issue_public_token("exact", {"facts": 1}, ttl_seconds=60, key="subject")
    for variant in (" " + token, token + " ", "\t" + token + "\n", token.encode("ascii"), None, "", 0, [token]):
        with pytest.raises(ValidationError):
            _resolve(variant)
    # 删除也只认签发的原串：带空格的那一串删不掉真票。
    public_token_registry.drop_public_token("exact", " " + token + " ")
    assert _resolve(token) == {"facts": 1}
    public_token_registry.drop_public_token("exact", token)
    with pytest.raises(ValidationError):
        _resolve(token)


def test_padded_read_snapshot_is_stale_instead_of_echoed_back(batch_client):
    token = list_data(batch_client)["meta"]["snapshot_ref"]
    for padded in (" " + token, token + " "):
        assert_error(batch_client.get(BASE, query_string={"snapshot_ref": padded}), "snapshot_stale", 409)
    reread = list_data(batch_client, snapshot_ref=token)
    assert reread["meta"]["snapshot_ref"] == token
