"""Prepare and archive a fresh Win7 portable payload; never package user data."""

from __future__ import annotations

import argparse
import os
import sys
import tempfile
import zipfile
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Dict, Iterable, List, Set, Tuple, Union
from urllib.parse import urljoin, urlsplit, urlunsplit

if __name__ == "__main__":
    sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from core.infrastructure.kernel_session import PORTABLE_SOLVER_REL_PATH
from core.infrastructure.runtime_paths import PORTABLE_MARKER_FILE as MARKER
from core.infrastructure.safe_files import open_fixed_file_for_write_binary
from scripts.workbench.asset_sources import css_references, local_path
from web.routes.workbench.assets import WorkbenchAssetsUnavailable, read_asset_manifest

REPO_ROOT = Path(__file__).resolve().parents[1]
LAUNCHER = "启动_排产系统_Chrome.bat"
LAUNCHER_SCRIPT = "aps-launcher.ps1"
README = "README_PORTABLE.txt"
ACCEPTANCE = "WIN7_ACCEPTANCE.txt"
ARCHIVE_ROOT = "APS_Portable"
DELIVERY_MAX_BYTES = 80_000_000
SQLITE_BINARIES = ("_sqlite3.pyd", "sqlite3.dll")
# The Go computation kernel is built into the onedir by build_win7_onedir.bat, at the path the frozen app runs it from.
# Workbench static assets are admitted from static/workbench/asset-manifest.json and CSS references via admit_workbench_static_assets.
ONEDIR_REQUIRED_FILES = (
    "排产系统.exe",
    "python38.dll",
    *SQLITE_BINARIES,
    "base_library.zip",
    "schema.sql",
    "tools/chrome109/chrome.exe",
    "tools/chrome109/locales/zh-CN.pak",
    "tools/chrome109/locales/en-US.pak",
    PORTABLE_SOLVER_REL_PATH,
)
REQUIRED_FILES = (
    *ONEDIR_REQUIRED_FILES,
    LAUNCHER,
    LAUNCHER_SCRIPT,
)
RUNTIME_ROOTS = frozenset({"user-data", "sample-context", "db", "logs", "backups", "chrome109_profile"})
FORBIDDEN_CHROME_SUBDIRS = ("tools/chrome109/user data", "tools/chrome109/default")
# Win32 refuses these characters, and ASCII control characters, in a file name.
WIN32_INVALID_NAME_CHARACTERS = frozenset('<>:"/\\|?*')
# Win32 opens the device for a name whose part before the first dot is one of these, ignoring case and trailing spaces.
WIN32_DEVICE_NAMES = frozenset(
    ("CON", "PRN", "AUX", "NUL") + tuple(prefix + str(number) for prefix in ("COM", "LPT") for number in range(1, 10))
)


def admit_delivery_name(name: str) -> str:
    """Admit the plain ``--name`` once, before any input is read, as a prefix for Win7 ``<name>_<NN>.zip`` files.

    Each part must be one ASCII file name. The name may hold no control or Win32-invalid character. Win32 opens a device for a file whose part before the
    first dot is a device name; without a dot in the name that part is ``<name>_<NN>``, which never is one.
    """
    stem, dot, _ = name.partition(".")
    if (
        not name
        or not name.isascii()
        or any(ord(character) < 32 or character in WIN32_INVALID_NAME_CHARACTERS for character in name)
        or (dot and stem.rstrip(" ").upper() in WIN32_DEVICE_NAMES)
    ):
        raise ValueError("Delivery name must be a single ASCII Win32 filename prefix: " + repr(name))
    return name


def admit_delivery_max_bytes(maximum_bytes: int) -> int:
    """Admit the exclusive per-ZIP byte limit for offline Win7 deliveries."""
    if not 0 < maximum_bytes <= DELIVERY_MAX_BYTES:
        raise ValueError(f"ZIP byte limit must be positive and at most {DELIVERY_MAX_BYTES:,}")
    return maximum_bytes


def delivery_zip_names(admitted_name: str, count: int) -> List[str]:
    """Number the ``count`` delivery ZIPs ``<admitted_name>_01.zip`` onwards."""
    return [f"{admitted_name}_{index:02d}.zip" for index in range(1, count + 1)]


def require_output_outside_payload(payload: Path, output: Path) -> None:
    """Refuse an output at or below an existing payload directory, also in another letter case.

    Callers pass a resolved ``payload`` and an absolute ``output`` path (resolved or lexical). Any output at or below
    ``payload`` has ``payload`` among its existing ancestors; comparing by file identity also covers case-insensitive
    hosts and links.
    """
    if not payload.exists():
        if output == payload or payload in output.parents:
            raise ValueError("Delivery output must be outside the portable payload directory")
        return
    if any(
        candidate.exists() and os.path.samefile(str(payload), str(candidate)) for candidate in (output, *output.parents)
    ):
        raise ValueError("Delivery output must be outside the portable payload directory")


def is_forbidden_runtime_path(rel_posix: str) -> bool:
    """Return True when a portable-relative POSIX path belongs to runtime/user state."""
    normalized = rel_posix.strip("/")
    if not normalized:
        return False
    parts = normalized.split("/")
    name = parts[-1].lower()
    rel_lower = normalized.lower()
    return (
        parts[0].lower() in RUNTIME_ROOTS
        or name.endswith((".db", ".sqlite", ".sqlite3", ".log", ".lock", ".lock.guard"))
        or ".db-" in name
        or name.startswith(("aps_runtime.", "aps_secret_key."))
        or any(rel_lower == prefix or rel_lower.startswith(prefix + "/") for prefix in FORBIDDEN_CHROME_SUBDIRS)
    )


def _assert_schema_sql_matches(target: Path) -> None:
    if target.read_bytes().replace(b"\r\n", b"\n") != (REPO_ROOT / "schema.sql").read_bytes().replace(b"\r\n", b"\n"):
        raise ValueError("Portable payload schema.sql does not match current repository schema.sql")


@dataclass(frozen=True)
class WorkbenchStaticClosure:
    styles: Tuple[str, ...]
    scripts: Tuple[str, ...]
    theme_script: str
    notices: Tuple[str, ...]
    css_assets: Tuple[str, ...]
    css_asset_urls: Tuple[str, ...]

    @property
    def expected_page_assets(self) -> Tuple[Tuple[str, str], ...]:
        return (
            ("script", "/static/" + self.theme_script),
            *(("style", "/static/" + rel) for rel in self.styles),
            *(("script", "/static/" + rel) for rel in self.scripts),
        )


def admit_workbench_static_assets(dist_dir: Path) -> WorkbenchStaticClosure:
    """Admit static/workbench/asset-manifest.json, its entries, notices, and CSS-referenced resources as non-empty files."""
    static_root = dist_dir / "static"
    try:
        manifest = read_asset_manifest(str(static_root))
    except WorkbenchAssetsUnavailable as exc:
        raise ValueError("Invalid or incomplete workbench asset manifest: " + str(exc)) from exc
    styles = tuple(manifest["styles"])
    scripts = tuple(manifest["scripts"])
    theme_script = str(manifest["theme_script"])
    for rel in (*styles, theme_script, *scripts):
        if (static_root / rel).stat().st_size == 0:
            raise ValueError("Empty workbench static asset: static/" + rel)

    raw_notices = manifest.get("notices")
    if not isinstance(raw_notices, list) or not raw_notices or any(not isinstance(item, str) for item in raw_notices):
        raise ValueError("Workbench asset manifest notices must be a non-empty list of paths")
    if len(raw_notices) != len(set(raw_notices)):
        raise ValueError("Workbench asset manifest notices contain duplicate entries")
    notices = tuple(raw_notices)
    for rel in notices:
        relative = PurePosixPath(rel)
        if (
            not rel.startswith("workbench/")
            or rel != relative.as_posix()
            or "\\" in rel
            or ".." in relative.parts
            or "?" in rel
            or "#" in rel
        ):
            raise ValueError("Invalid workbench notice path: " + rel)
        target = static_root / str(relative)
        if not target.is_file() or target.stat().st_size == 0:
            raise ValueError("Missing or empty workbench notice asset: static/" + rel)

    workbench_root = (static_root / "workbench").resolve()
    static_root_resolved = static_root.resolve()
    css_assets: List[str] = []
    seen_css_assets: Set[str] = set()
    css_asset_urls: List[str] = []
    seen_css_asset_urls: Set[str] = set()
    for style_rel in styles:
        sheet = static_root / style_rel
        text = sheet.read_text(encoding="utf-8")
        style_url = "/static/" + style_rel
        for ref in css_references(text):
            target = local_path(static_root, sheet.parent, ref)
            try:
                target.relative_to(workbench_root)
            except ValueError as exc:
                raise ValueError("CSS asset reference escapes static/workbench: " + ref) from exc
            if target.stat().st_size == 0:
                raise ValueError("Empty CSS-referenced static asset: " + ref)
            asset_rel = target.relative_to(static_root_resolved).as_posix()
            if asset_rel not in seen_css_assets:
                seen_css_assets.add(asset_rel)
                css_assets.append(asset_rel)
            parsed_url = urlsplit(urljoin(style_url, ref))
            asset_url = urlunsplit(("", "", parsed_url.path, parsed_url.query, ""))
            if asset_url not in seen_css_asset_urls:
                seen_css_asset_urls.add(asset_url)
                css_asset_urls.append(asset_url)

    return WorkbenchStaticClosure(
        styles=styles,
        scripts=scripts,
        theme_script=theme_script,
        notices=notices,
        css_assets=tuple(css_assets),
        css_asset_urls=tuple(css_asset_urls),
    )


def require_payload_files(dist_dir: Path, names: Iterable[str]) -> None:
    for relative in names:
        target = dist_dir / relative
        if not target.is_file() or target.stat().st_size == 0:
            raise ValueError("Missing or empty portable payload: " + relative)
        if relative == "schema.sql":
            _assert_schema_sql_matches(target)


def _scan_payload_tree(dist_dir: Path) -> Tuple[List[Path], Set[str], Dict[str, Path]]:
    """Single-pass scan rejecting incomplete packages and runtime state."""
    files: List[Path] = []
    dirs: Set[str] = set()
    seen_files: Dict[str, Path] = {}
    for path in sorted(dist_dir.rglob("*")):
        relative = path.relative_to(dist_dir)
        rel_posix = relative.as_posix()
        if is_forbidden_runtime_path(rel_posix):
            raise ValueError("Portable payload contains runtime/user data: " + str(relative))
        if path.is_dir():
            dirs.add(rel_posix)
        elif path.is_file():
            files.append(path)
            seen_files[rel_posix] = path
    for relative in REQUIRED_FILES:
        target = seen_files.get(relative)
        if target is None or target.stat().st_size == 0:
            raise ValueError("Missing or empty portable payload: " + relative)
        if relative == "schema.sql":
            _assert_schema_sql_matches(target)
    closure = admit_workbench_static_assets(dist_dir)
    managed_workbench_files = {
        "static/workbench/asset-manifest.json",
        *(
            "static/" + rel
            for rel in (
                *closure.styles,
                *closure.scripts,
                closure.theme_script,
                *closure.notices,
                *closure.css_assets,
            )
        ),
    }
    unmanaged_workbench_files = [
        rel for rel in seen_files if rel.startswith("static/workbench/") and rel not in managed_workbench_files
    ]
    if unmanaged_workbench_files:
        raise ValueError(
            "Portable payload contains unmanaged static/workbench files: " + ", ".join(unmanaged_workbench_files)
        )
    top_level_files = [path for path in files if len(path.relative_to(dist_dir).parts) == 1]
    top_level_bats = [path.name for path in top_level_files if path.suffix.lower() == ".bat"]
    if top_level_bats != [LAUNCHER]:
        raise ValueError(
            "Portable payload must contain exclusively the canonical top-level launcher .bat: "
            + ", ".join(top_level_bats)
        )
    top_level_app_exes = [
        path.name for path in top_level_files if path.suffix.lower() == ".exe" and path.name.lower() != "chrome.exe"
    ]
    if len(top_level_app_exes) != 1:
        raise ValueError(
            "Portable payload must contain exactly one top-level application .exe: " + ", ".join(top_level_app_exes)
        )
    return files, dirs, seen_files


def admit_portable_payload_tree(dist_dir: Path) -> Tuple[List[Path], Set[str]]:
    """Admit a prepared portable directory in one scan, returning ``(admitted_files, admitted_dirs)``."""
    files, dirs, seen_files = _scan_payload_tree(dist_dir)
    for name in (MARKER, README, ACCEPTANCE):
        target = seen_files.get(name)
        if target is None or target.stat().st_size == 0:
            raise ValueError("Portable directory is not prepared: " + name)
    return files, dirs


def admit_portable_payload(dist_dir: Path) -> List[Path]:
    """Admit a prepared portable directory: required files, current schema, clean root, and marker/docs."""
    files, _ = admit_portable_payload_tree(dist_dir)
    return files


def prepare_portable_directory(dist_dir: Path) -> None:
    """Stage the portable launcher, instructions and marker; the whole tree is checked once when it is archived."""
    require_payload_files(dist_dir, ONEDIR_REQUIRED_FILES)
    assets_dir = REPO_ROOT / "assets"
    # Win7 cmd.exe expects ASCII + CRLF for .bat; PowerShell launcher stays ASCII + LF;
    # Win7 Notepad needs UTF-8 BOM and CRLF line endings to display the Chinese readme reliably.
    contents = {
        LAUNCHER: (assets_dir / LAUNCHER).read_text(encoding="ascii").replace("\n", "\r\n").encode("ascii"),
        LAUNCHER_SCRIPT: (assets_dir / LAUNCHER_SCRIPT).read_text(encoding="ascii").encode("ascii"),
        README: (assets_dir / README).read_text(encoding="utf-8").replace("\n", "\r\n").encode("utf-8-sig"),
        ACCEPTANCE: (assets_dir / ACCEPTANCE).read_text(encoding="utf-8").replace("\n", "\r\n").encode("utf-8-sig"),
        MARKER: b"APS portable directory, format 1. Do not remove this file.\n",
    }
    for name, data in contents.items():
        # The fixed-file primitive refuses a directory or other non-regular file under a fixed name.
        with open_fixed_file_for_write_binary(dist_dir / name, append=False) as stream:
            stream.write(data)


def _require_replaceable_archive_output(raw_output: Union[str, Path]) -> Path:
    raw_text = os.fspath(raw_output)
    sep_chars = os.sep + (os.altsep or "")
    if not raw_text or raw_text[-1] in sep_chars:
        raise ValueError("Portable archive output path is not a replaceable file: " + raw_text)
    normalized = raw_text.replace(os.altsep, os.sep) if os.altsep else raw_text
    tail_segment = normalized.rsplit(os.sep, 1)[-1]
    if not tail_segment or tail_segment in (".", ".."):
        raise ValueError("Portable archive output path is not a replaceable file: " + raw_text)
    output_path = Path(os.path.abspath(raw_text))
    if output_path.is_dir() or (output_path.exists() and not output_path.is_file()):
        raise ValueError("Portable archive output path is not a replaceable file: " + raw_text)
    if any(parent.exists() and not parent.is_dir() for parent in output_path.parents):
        raise ValueError("Portable archive output path is not a replaceable file: " + raw_text)
    return output_path


def write_portable_archive(dist_dir: Path, output: Union[str, Path]) -> None:
    lexical_output = _require_replaceable_archive_output(output)
    resolved_dist = dist_dir.resolve()
    require_output_outside_payload(resolved_dist, lexical_output)
    files = admit_portable_payload(resolved_dist)
    lexical_output.parent.mkdir(parents=True, exist_ok=True)
    fd, temp_name = tempfile.mkstemp(prefix="aps_portable_", suffix=".zip", dir=str(lexical_output.parent))
    os.close(fd)
    temp_path = Path(temp_name)
    try:
        with zipfile.ZipFile(str(temp_path), "w", compression=zipfile.ZIP_DEFLATED) as archive:
            for path in files:
                archive.write(str(path), ARCHIVE_ROOT + "/" + path.relative_to(resolved_dist).as_posix())
        with zipfile.ZipFile(str(temp_path)) as archive:
            failed = archive.testzip()
            if failed:
                raise ValueError("Portable ZIP integrity check failed: " + failed)
        os.replace(str(temp_path), str(lexical_output))
    finally:
        if temp_path.exists():
            temp_path.unlink()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("check-sqlite", "prepare", "archive"))
    parser.add_argument("dist_dir", type=Path)
    parser.add_argument("output", nargs="?")
    args = parser.parse_args()
    if args.action == "check-sqlite":
        require_payload_files(args.dist_dir, SQLITE_BINARIES)
    elif args.action == "prepare":
        prepare_portable_directory(args.dist_dir)
    else:
        if args.output is None:
            parser.error("archive requires an output ZIP path")
        write_portable_archive(args.dist_dir, args.output)
        print("[portable] ZIP verified: " + str(args.output))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
