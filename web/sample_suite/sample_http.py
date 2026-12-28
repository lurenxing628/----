"""Complex-sample client: the same HTTP reads and write receipts as the UI."""

import json
import time
import uuid
from pathlib import Path
from typing import Dict, Tuple
from urllib.error import HTTPError
from urllib.request import Request

from core.shared.refs import new_ref
from web.local_http import urlopen_local

BASE = "/api/workbench/v1"


class SampleAPIError(RuntimeError):
    def __init__(self, path, status, body):
        self.path, self.status, self.body = path, status, body
        super().__init__(f"{path} returned {status}: {body}")


class SampleClient:
    def __init__(self, base_url, timeout=120, request_prefix="complex-sample-"):
        self.base_url, self.timeout = base_url.rstrip("/"), timeout
        self.request_prefix = request_prefix
        self.request_count = 0

    def request_key(self) -> str:
        return self.request_prefix + uuid.uuid4().hex

    def download(self, path: str) -> Tuple[bytes, Dict[str, str]]:
        request = Request(self.base_url + path, method="GET")
        self.request_count += 1
        try:
            response = urlopen_local(request, timeout=self.timeout)
        except HTTPError as exc:
            with exc:
                raw = exc.read().decode("utf-8")
                body = json.loads(raw) if exc.headers.get_content_type() == "application/json" else raw
            raise SampleAPIError(path, exc.code, body) from exc
        with response:
            content = response.read()
            headers = {key.lower(): value for key, value in response.headers.items()}
            actual = response.getcode()
        if actual != 200:
            raise SampleAPIError(path, actual, content)
        return content, headers

    def document(self, path, value=None, status=200):
        data = None if value is None else json.dumps(value, ensure_ascii=False).encode("utf-8")
        request = Request(
            self.base_url + path, data=data, headers={"Content-Type": "application/json"} if data is not None else {}
        )
        self.request_count += 1
        try:
            response = urlopen_local(request, timeout=self.timeout)
        except HTTPError as exc:
            response = exc
        with response:
            content = response.read()
            actual = response.getcode()
        body = json.loads(content.decode("utf-8"))
        if actual != status or body.get("ok") is False:
            raise SampleAPIError(path, actual, body)
        return body

    def get(self, path):
        return self.document(path)["data"]

    def post(self, path, value, status=200):
        return self.document(path, value, status)

    def new_ref(self) -> str:
        return new_ref()

    def command_plain(self, path, value, status=200):
        return self.post(path, {"request_key": self.request_key(), "input": value}, status=status)

    def command_preview(self, path, preview_ref, payload=None, status=200):
        value = {"preview_ref": preview_ref} if payload is None else {**payload, "preview_ref": preview_ref}
        return self.post(path, {"request_key": self.request_key(), "input": value}, status=status)

    def command_changes(self, path, payload, status=200):
        return self.post(path, {"request_key": self.request_key(), "input": payload}, status=status)

    def create(self, kind, payload):
        return self.command_plain(BASE + "/entities/" + kind + "/create", payload)["data"]["entity_ref"]


class SampleProgress:
    def __init__(self, output, client):
        self.output = Path(output) if output is not None else None
        self.client, self.started = client, time.monotonic()
        self.report = {
            "sample": "complex-v1",
            "state": "injecting",
            "steps": [],
            "base_url": client.base_url,
            "injection_http_timeout_seconds": client.timeout,
            "unsupported": ["自制连续组：当前产品没有该业务写入入口。"],
        }
        self.save(create=True)

    def save(self, create=False):
        self.report.update(
            elapsed_seconds=round(time.monotonic() - self.started, 3), request_count=self.client.request_count
        )
        if self.output is not None:
            self.output.parent.mkdir(parents=True, exist_ok=True)
            with self.output.open("x" if create else "w", encoding="utf-8") as stream:
                json.dump(self.report, stream, ensure_ascii=False, indent=2)

    def step(self, name, function):
        row = {"name": name, "state": "running"}
        self.report["steps"].append(row)
        self.save()
        started = time.monotonic()
        try:
            result = function()
            row.update(state="complete", result=result)
            return result
        except Exception as exc:
            row.update(state="failed", error=str(exc))
            if isinstance(exc, SampleAPIError):
                row.update(path=exc.path, status=exc.status, response=exc.body)
            self.report["state"] = "failed"
            raise
        finally:
            row["elapsed_seconds"] = round(time.monotonic() - started, 3)
            self.save()
