"""Immutable values shared by collection previews and file responses."""

from dataclasses import dataclass, field
from typing import Any, BinaryIO, ClassVar, Dict

from core.models.workbench_command import WorkbenchCommandRejected
from core.shared.strict_json import canonical_json

UPSERT_IMPORT_MODES = ("upsert",)


@dataclass(frozen=True)
class AtomicActionPreview:
    document: str
    source: object = field(default=None, repr=False, compare=False)
    _parsed: Dict[str, Any] = field(init=False, repr=False, compare=False)
    stale_message: ClassVar[str] = "预检结果、文件或相关数据已更新，没有写入数据。请重新预检并核对整批内容。"
    rejected_message: ClassVar[str] = "预检里有不通过的行，这一批没有写入任何数据。请改好后重新预检。"

    @classmethod
    def build(cls, operation, request, rows, notices=(), *, source=None, display_keys=()):
        """``request``, ``rows`` and ``notices`` are already JSON scalars and containers: file cells are typed by
        their codec and admitted by the domain before they reach a row, and stored values are projected as text and
        numbers. Notices belong to the confirmed document, just like the selected rows. ``display_keys`` name the row
        keys the preview shows (``as_dict``) that its document, which a ticket binds, leaves out: what a row shows
        either follows from facts the document binds or is current status of a row that writes nothing."""
        summary = {
            key: sum(row["result"] == key for row in rows)
            for key in ("new", "update", "unchanged", "delete", "rejected")
        }
        body = {
            "operation": operation,
            "request": request,
            "rows": rows,
            "summary": summary,
            "notices": list(notices),
        }
        document = (
            body
            if not display_keys
            else {
                **body,
                "rows": [{key: value for key, value in row.items() if key not in display_keys} for row in rows],
            }
        )
        instance = cls(canonical_json(document), source)
        object.__setattr__(instance, "_parsed", body)
        return instance

    def as_dict(self) -> Dict[str, Any]:
        return self._parsed

    def check_current(self, current: "AtomicActionPreview") -> Dict[str, Any]:
        """At confirmation the retained preview must equal, as a whole, the one rebuilt from current
        data, and have no rejected rows."""
        if self.document != current.document:
            raise WorkbenchCommandRejected("stale_write", self.stale_message)
        body = current.as_dict()
        if body["summary"]["rejected"]:
            raise WorkbenchCommandRejected("constraint_conflict", self.rejected_message)
        return body


@dataclass(frozen=True)
class StagedWriteSnapshot:
    """Two-stage write-context snapshot: lightweight scalar head checked before heavy reads, full facts after."""

    head_snapshot: Any
    full_snapshot: Any


@dataclass(frozen=True)
class FileDownload:
    filename: str
    mime_type: str
    content: bytes
    row_count: int


@dataclass(frozen=True)
class SpooledFileDownload:
    filename: str
    mime_type: str
    stream: BinaryIO
    row_count: int
