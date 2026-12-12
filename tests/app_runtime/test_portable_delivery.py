"""Exercise complete delivery parts, byte limits, and user-data exclusions."""
import csv
import io
import json
import os
import re
import shutil
import subprocess
import sys
import zipfile
from pathlib import Path

import pytest

from scripts import portable_delivery, portable_release

ROOT = Path(__file__).resolve().parents[2]
TOOL_DIR = ROOT / "output/delivery-20261007/tools/extra"
POWERSHELL = Path("C:/Windows/System32/WindowsPowerShell/v1.0/powershell.exe")


def _find_host_sevenzip():
    if os.name == "nt" and (TOOL_DIR / "x64/7za.exe").is_file():
        return str(TOOL_DIR / "x64/7za.exe")
    if os.name == "nt":
        return shutil.which("7za") or shutil.which("7zz") or shutil.which("7z")
    return shutil.which("7zz") or shutil.which("7za") or shutil.which("7z")


def _host_sevenzip() -> str:
    extractor = _find_host_sevenzip()
    assert extractor, "Host 7-Zip (7zz/7za/7z) is required to build real test volumes"
    return extractor


def _stage_windows_sevenzip_tools(tools: Path) -> Path:
    (tools / "x64").mkdir(parents=True, exist_ok=True)
    if all((TOOL_DIR / name).is_file() for name in ("x64/7za.exe", "License.txt", "readme.txt")):
        for name in ("x64/7za.exe", "License.txt", "readme.txt"):
            shutil.copyfile(str(TOOL_DIR / name), str(tools / name))
        return tools
    extractor = shutil.which("7za") or shutil.which("7zz")
    if not extractor:
        pytest.skip("Standalone Windows 7-Zip (7za/7zz) is required when offline TOOL_DIR is absent")
    extractor_path = Path(extractor)
    shutil.copyfile(str(extractor_path), str(tools / "x64/7za.exe"))
    for name in ("License.txt", "readme.txt"):
        source = extractor_path.parent / name
        if source.is_file() and source.stat().st_size > 0:
            shutil.copyfile(str(source), str(tools / name))
        else:
            (tools / name).write_bytes(b"delivery tool fixture")
    return tools


def _build_real_volumes(
    payload: Path,
    volumes_dir: Path,
    *,
    split_bytes: int = 16384,
    min_volumes: int = 2,
) -> list:
    volumes_dir.mkdir(parents=True, exist_ok=True)
    for stale in volumes_dir.glob("APS_Portable.7z.*"):
        stale.unlink()
    staging_dir = volumes_dir / "_staging_volumes"
    if staging_dir.exists():
        shutil.rmtree(staging_dir)
    staging_dir.mkdir()
    try:
        result = subprocess.run(
            [
                _host_sevenzip(),
                "a",
                "-t7z",
                "-mx=0",
                f"-v{split_bytes}b",
                str(staging_dir / "APS_Portable.7z"),
                payload.name,
            ],
            cwd=str(payload.parent),
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
        )
        assert result.returncode == 0, result.stdout.decode("utf-8", "replace")
        staged_volumes = sorted(staging_dir.glob("APS_Portable.7z.*"))
        assert len(staged_volumes) >= min_volumes
        volumes = []
        for volume in staged_volumes:
            target = volumes_dir / volume.name
            volume.rename(target)
            volumes.append(target)
        return volumes
    finally:
        if staging_dir.exists():
            shutil.rmtree(staging_dir)


def _prepare_delivery_tools_and_packaging(tmp_path: Path, monkeypatch) -> Path:
    packaging = tmp_path / "source/packaging/win7"
    packaging.mkdir(parents=True, exist_ok=True)
    for name in ("Install.cmd", "Install.ps1", "Start.cmd", "Start.ps1", "SampleOn.cmd", "SampleOff.cmd"):
        (packaging / name).write_text("fixture " + name + "\n", encoding="ascii")
    monkeypatch.setattr(portable_delivery, "REPO", tmp_path / "source")
    tools = tmp_path / "tools"
    if os.name == "nt":
        return _stage_windows_sevenzip_tools(tools)
    (tools / "x64").mkdir(parents=True, exist_ok=True)
    for name in ("x64/7za.exe", "License.txt", "readme.txt"):
        (tools / name).write_bytes(b"MZdelivery tool fixture" if name.endswith(".exe") else b"delivery tool fixture")
    return tools


def fixture_payload(tmp_path):
    payload = tmp_path / "APS_Portable"
    schema_bytes = (ROOT / "schema.sql").read_bytes()
    for name in portable_release.REQUIRED_FILES:
        target = payload / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(schema_bytes if name == "schema.sql" else b"offline delivery fixture")
    (payload / portable_release.LAUNCHER).write_bytes(b"@echo off\r\nexit /b 0\r\n")
    (payload / portable_release.MARKER).write_bytes(b"APS portable directory\n")
    (payload / portable_release.README).write_bytes(b"\xef\xbb\xbfportable readme\r\n")
    (payload / portable_release.ACCEPTANCE).write_bytes(b"\xef\xbb\xbfwin7 acceptance\r\n")
    return payload


def invoke_delivery(monkeypatch, payload, volumes, tool_dir, output):
    monkeypatch.setattr(sys, "argv", ["portable_delivery", str(payload), str(volumes), str(tool_dir), str(output)])
    portable_delivery.main()


def test_archive_byte_limit_is_exclusive_and_contents_roundtrip(tmp_path):
    source = tmp_path / "input.bin"
    source.write_bytes(b"complete payload")
    package = tmp_path / "good.zip"
    archive_record = portable_delivery.archive(package, [(source, "payload/input.bin")], 80_000_000)
    assert archive_record == {"Path": "good.zip", "Bytes": package.stat().st_size}
    with zipfile.ZipFile(str(package)) as archive:
        assert archive.testzip() is None
        assert archive.read("payload/input.bin") == source.read_bytes()
    with pytest.raises(ValueError, match="reaches or exceeds"):
        portable_delivery.archive(tmp_path / "at-limit.zip", [(source, "payload/input.bin")], archive_record["Bytes"])


def test_admitted_delivery_name_numbers_ascii_parts_from_one():
    assert portable_release.delivery_zip_names(portable_release.admit_delivery_name("CON"), 1) == ["CON_01.zip"]
    names = portable_release.delivery_zip_names(portable_release.admit_delivery_name("APS_Win7_x64"), 12)
    assert len(names) == 12
    assert names[:2] == ["APS_Win7_x64_01.zip", "APS_Win7_x64_02.zip"] and names[-1] == "APS_Win7_x64_12.zip"


@pytest.mark.parametrize("name", ["CON.v1", "nul .v1", "APS?2026", "交付"])
def test_delivery_name_admission_rejects_win32_device_stems_and_invalid_characters(name):
    with pytest.raises(ValueError, match="single ASCII Win32 filename prefix"):
        portable_release.admit_delivery_name(name)


@pytest.mark.parametrize("runtime_name", ["user-data", "sample-context"])
def test_runtime_context_is_not_packaged(tmp_path, monkeypatch, runtime_name):
    payload = fixture_payload(tmp_path)
    (payload / runtime_name).mkdir()
    output = tmp_path / "release"
    with pytest.raises(ValueError, match="runtime/user data|sample context"):
        invoke_delivery(monkeypatch, payload, tmp_path / "volumes", tmp_path / "tools", output)
    assert not output.exists()


def test_parts_keep_switches_and_can_be_recovered_without_password_manifest(tmp_path, monkeypatch):
    payload = fixture_payload(tmp_path)
    tools = _prepare_delivery_tools_and_packaging(tmp_path, monkeypatch)
    volumes = tmp_path / "volumes"
    volume_files = _build_real_volumes(payload, volumes)
    output = tmp_path / "release"
    resolved_payload = payload.resolve()
    payload_rglob_calls = []
    bootstrap_rglob_calls = []
    real_rglob = Path.rglob

    def counted_rglob(self, pattern):
        if self == resolved_payload:
            payload_rglob_calls.append(pattern)
        elif self.name == "bootstrap":
            bootstrap_rglob_calls.append(pattern)
        return real_rglob(self, pattern)

    with monkeypatch.context() as scan_patch:
        scan_patch.setattr(Path, "rglob", counted_rglob)
        invoke_delivery(monkeypatch, payload, volumes, tools, output)
    assert payload_rglob_calls == ["*"]
    assert bootstrap_rglob_calls == ["*"]
    assert not (output / "SHA256SUMS.txt").exists()
    assert not (output / "bootstrap").exists()
    outer_readme = (output / "README.txt").read_bytes()
    assert outer_readme.startswith(b"\xef\xbb\xbf")
    readme_body = outer_readme[3:]
    assert b"\r\n" in readme_body
    assert b"\n" not in readme_body.replace(b"\r\n", b"")
    assert b"\r" not in readme_body.replace(b"\r\n", b"")
    for index in range(1, len(volume_files) + 1):
        with zipfile.ZipFile(str(output / f"APS_Win7_x64_{index:02d}.zip")) as archive:
            assert archive.testzip() is None
            assert archive.read(f"payload/APS_Portable.7z.{index:03d}") == (volumes / f"APS_Portable.7z.{index:03d}").read_bytes()
            assert all(item.filename.isascii() for item in archive.infolist())
            if index == 1:
                assert archive.read("README.txt") == outer_readme
                for name in ("Start.cmd", "Start.ps1", "SampleOn.cmd", "SampleOff.cmd"):
                    assert archive.read(name).endswith(b"\r\n")
                manifest = list(csv.DictReader(io.StringIO(archive.read("files.csv").decode("utf-8-sig"))))
                assert len(manifest) == len(portable_release.admit_portable_payload(payload))
                assert all(set(row) == {"Path", "Bytes"} for row in manifest)
                support = {
                    row["Path"]: int(row["Bytes"])
                    for row in csv.DictReader(io.StringIO(archive.read("support.csv").decode("utf-8-sig")))
                }
                assert support["README.txt"] == len(outer_readme)
    info = json.loads((output / "delivery.json").read_text(encoding="utf-8"))
    assert len(info["archives"]) == len(volume_files)
    assert all(entry["Bytes"] < 80_000_000 for entry in info["archives"])
    assert all(set(entry) == {"Path", "Bytes"} for entry in info["archives"])


def test_mismatched_v50_volumes_and_missing_marker_are_rejected_without_residue(tmp_path, monkeypatch):
    tools = _prepare_delivery_tools_and_packaging(tmp_path, monkeypatch)

    # 1) payload 带当前 schema.sql，而分卷由旧版（SchemaVersion=50）schema.sql 打包而成 -> 必须拒绝且零残留。
    payload = fixture_payload(tmp_path / "current")
    stale_stage = tmp_path / "stale"
    stale_payload = fixture_payload(stale_stage)
    (stale_payload / "schema.sql").write_text(
        "CREATE TABLE SchemaVersion (id INTEGER PRIMARY KEY CHECK(id = 1), version INTEGER NOT NULL);\n"
        "INSERT INTO SchemaVersion (id, version) VALUES (1, 50);\n",
        encoding="utf-8",
    )
    stale_volumes = tmp_path / "stale_volumes"
    _build_real_volumes(stale_payload, stale_volumes, split_bytes=512)
    output_stale = tmp_path / "release_stale"
    with pytest.raises(ValueError, match="schema\\.sql does not match|do not match admitted payload"):
        invoke_delivery(monkeypatch, payload, stale_volumes, tools, output_stale)
    assert not output_stale.exists()
    assert list(tmp_path.glob("aps_portable_delivery_*")) == []

    # 2) payload 带当前 schema.sql，分卷内单个文件内容与 payload 不一致 -> 必须拒绝且零残留。
    drifted_stage = tmp_path / "drifted"
    drifted_payload = fixture_payload(drifted_stage)
    (drifted_payload / "aps-launcher.ps1").write_bytes(b"drifted launcher script")
    drifted_volumes = tmp_path / "drifted_volumes"
    _build_real_volumes(drifted_payload, drifted_volumes)
    output_drifted = tmp_path / "release_drifted"
    with pytest.raises(ValueError, match="portable volumes do not match admitted payload"):
        invoke_delivery(monkeypatch, payload, drifted_volumes, tools, output_drifted)
    assert not output_drifted.exists()
    assert list(tmp_path.glob("aps_portable_delivery_*")) == []

    # 3) 缺少 aps-portable.txt 便携标记 -> 必须拒绝且零残留。
    no_marker_payload = fixture_payload(tmp_path / "no_marker")
    (no_marker_payload / portable_release.MARKER).unlink()
    good_volumes = tmp_path / "good_volumes"
    _build_real_volumes(payload, good_volumes)
    output_no_marker = tmp_path / "release_no_marker"
    with pytest.raises(ValueError, match="Portable directory is not prepared: " + re.escape(portable_release.MARKER)):
        invoke_delivery(monkeypatch, no_marker_payload, good_volumes, tools, output_no_marker)
    assert not output_no_marker.exists()
    assert list(tmp_path.glob("aps_portable_delivery_*")) == []


    # 4) 根目录出现第二个 .bat（如历史残留启动脚本）-> 单包归档与标准分卷交付都在准入源头拒绝且零残留。
    extra_bat_payload = fixture_payload(tmp_path / "extra_bat")
    portable_release.prepare_portable_directory(extra_bat_payload)
    (extra_bat_payload / "历史_启动.bat").write_bytes(b"@echo off\r\nexit /b 0\r\n")
    archive_extra_bat = tmp_path / "extra_bat.zip"
    with pytest.raises(ValueError, match="exclusively the canonical top-level launcher \\.bat"):
        portable_release.write_portable_archive(extra_bat_payload, archive_extra_bat)
    assert not archive_extra_bat.exists()
    output_extra_bat = tmp_path / "release_extra_bat"
    with pytest.raises(ValueError, match="exclusively the canonical top-level launcher \\.bat"):
        invoke_delivery(monkeypatch, extra_bat_payload, good_volumes, tools, output_extra_bat)
    assert not output_extra_bat.exists()
    assert list(tmp_path.glob("aps_portable_delivery_*")) == []


def test_install_ps1_contract_verifies_manifest_marker_and_verifyonly_listing():
    raw = (ROOT / "packaging/win7/Install.ps1").read_bytes()
    assert raw.isascii()
    assert not raw.startswith(b"\xef\xbb\xbf")
    assert b"\r" not in raw
    text = raw.decode("ascii")
    assert not re.search(r"(?im)\s-(?:not)?in\s|::new\(|\[ordered\]|^\s*(?:class|enum|using)\s", text)
    assert ".Where(" not in text and ".ForEach(" not in text
    assert "DEPLOYED.txt" not in text
    for forbidden in (
        "'user-data'",
        "'sample-context'",
        "'db'",
        "'logs'",
        "'backups'",
        "'chrome109_profile'",
        "'tools/chrome109/user data'",
        "'tools/chrome109/default'",
    ):
        assert forbidden in text
    # 单次 Get-Item 元数据检查、短暂存目录名（_p./_i. 11 字符）、单遍解压树校验与非静默清理告警。
    assert "$item=Get-Item -LiteralPath $File -Force -ErrorAction SilentlyContinue" in text
    assert "payload.installing." not in text
    assert ".installing." not in text
    assert "$pieceParent=" not in text
    assert "catch{}" not in text
    assert text.count("Cleanup warning:") == 2
    assert text.count("Get-ChildItem -LiteralPath $app -Recurse -Force") == 1
    assert "function AssertNo7zWarnings(" in text
    assert "There are data after the end of archive" in text
    assert "AssertNo7zWarnings $testOut 'Compressed payload integrity warning'" in text
    assert "AssertNo7zWarnings $extractOut 'Archive warning; original user data was not modified'" in text
    assert (
        text.index("Join-Path $root ('_p.'+[Guid]::NewGuid().ToString('N').Substring(0,8))")
        < text.index("}else{\n   Check $piece ([long]$part.Bytes)")
        < text.index("$files=ReadCsv (Join-Path $root 'files.csv')")
        < text.index("foreach($req in @('aps-portable.txt','schema.sql','aps-launcher.ps1')){")
        < text.index("if($batCount -ne 1){throw")
        < text.index("if($VerifyOnly){")
        < text.index("& $tool l -slt -sccUTF-8 $first")
        < text.index("if($LASTEXITCODE -ne 0){throw 'Compressed payload listing failed'}")
        < text.index("if($line -eq '----------'){$inEntries=$true}")
        < text.index("if((-not $inEntries) -or ($archiveFiles.Count -ne $expectedFiles.Count)){throw")
        < text.index("& $tool t $first -bsp0")
        < text.index("$staging=Join-Path $stagingParent ('_i.'+[Guid]::NewGuid().ToString('N').Substring(0,8))")
        < text.index("foreach($entry in @(Get-ChildItem -LiteralPath $app -Recurse -Force)){")
        < text.index("[IO.Directory]::Move($staging,$Destination)")
        < text.index("Write-Output ('SUCCESS: '+$files.Count+' files verified.")
        < text.index("Start-Process -FilePath 'explorer.exe'")
    )
    package_ps1 = (ROOT / ".limcode/skills/aps-package-win7/scripts/package_win7.ps1").read_text(encoding="ascii")
    assert "Resolve-DistDir" not in package_ps1
    assert "Get-DistAppExes" not in package_ps1
    assert package_ps1.count("25490, 20135, 31995, 32479") == 1
    assert "$script:AppExeName" in package_ps1


@pytest.mark.parametrize(
    "forbidden_dir",
    ["user-data", "sample-context", "db", "logs", "backups", "chrome109_profile", "tools/chrome109/User Data", "tools/chrome109/Default"],
)
def test_empty_forbidden_directories_are_rejected_in_payload_and_volumes(tmp_path, monkeypatch, forbidden_dir):
    """R3 MINOR 12：载荷与分卷共享运行态禁用目录集合，哪怕分卷内多一个空禁用目录也必须在出包端被拒绝。"""
    tools = _prepare_delivery_tools_and_packaging(tmp_path, monkeypatch)
    clean_payload = fixture_payload(tmp_path / "clean")
    dirty_stage = tmp_path / "dirty"
    dirty_payload = fixture_payload(dirty_stage)
    (dirty_payload / forbidden_dir).mkdir(parents=True, exist_ok=True)

    # 1) 出包载荷准入直接拒绝空禁用目录（含 sample-context 与 chrome profile 目录本身）。
    with pytest.raises(ValueError, match="runtime/user data"):
        portable_release.admit_portable_payload(dirty_payload)

    # 2) 文件字节与洁净载荷 100% 一致，但 7z 分卷多出一个空禁用目录 -> 分卷校验同样拒绝且零残留。
    dirty_volumes = tmp_path / "dirty_volumes"
    _build_real_volumes(dirty_payload, dirty_volumes)
    output = tmp_path / "release_dirty_dir"
    with pytest.raises(ValueError, match="portable volumes do not match admitted payload"):
        invoke_delivery(monkeypatch, clean_payload, dirty_volumes, tools, output)
    assert not output.exists()
    assert list(tmp_path.glob("aps_portable_delivery_*")) == []


def test_failed_delivery_leaves_no_output_dir_and_allows_retry_on_same_path(tmp_path, monkeypatch):
    payload = fixture_payload(tmp_path)
    tools = _prepare_delivery_tools_and_packaging(tmp_path, monkeypatch)
    volumes = tmp_path / "volumes"
    volumes.mkdir()
    output = tmp_path / "release"

    # Precheck failure: missing contiguous volumes leaves no output directory.
    with pytest.raises(ValueError, match="Missing or non-contiguous"):
        invoke_delivery(monkeypatch, payload, volumes, tools, output)
    assert not output.exists()
    assert list(tmp_path.glob("aps_portable_delivery_*")) == []

    (volumes / "APS_Portable.7z.001").write_bytes(b"first payload part")

    # Precheck failure: directory or empty volume is rejected before staging.
    (volumes / "APS_Portable.7z.002").mkdir()
    with pytest.raises(ValueError, match="Missing or non-contiguous"):
        invoke_delivery(monkeypatch, payload, volumes, tools, output)
    assert not output.exists()
    assert list(tmp_path.glob("aps_portable_delivery_*")) == []
    (volumes / "APS_Portable.7z.002").rmdir()

    (volumes / "APS_Portable.7z.002").write_bytes(b"")
    with pytest.raises(ValueError, match="Missing or non-contiguous"):
        invoke_delivery(monkeypatch, payload, volumes, tools, output)
    assert not output.exists()
    assert list(tmp_path.glob("aps_portable_delivery_*")) == []
    (volumes / "APS_Portable.7z.002").unlink()

    # Precheck failure: misnamed second volume with matching .002 suffix is rejected before staging.
    (volumes / "APS_Portable.7z.copy.002").write_bytes(b"misnamed second part")
    with pytest.raises(ValueError, match="Missing or non-contiguous"):
        invoke_delivery(monkeypatch, payload, volumes, tools, output)
    assert not output.exists()
    assert list(tmp_path.glob("aps_portable_delivery_*")) == []
    (volumes / "APS_Portable.7z.copy.002").unlink()

    (volumes / "APS_Portable.7z.001").unlink()
    real_volumes = _build_real_volumes(payload, volumes)

    # Precheck failure: empty 7-Zip support binary is rejected before staging.
    saved_7za = (tools / "x64/7za.exe").read_bytes()
    (tools / "x64/7za.exe").write_bytes(b"")
    with pytest.raises(ValueError, match="Empty 7-Zip support file"):
        invoke_delivery(monkeypatch, payload, volumes, tools, output)
    assert not output.exists()
    assert list(tmp_path.glob("aps_portable_delivery_*")) == []
    (tools / "x64/7za.exe").write_bytes(saved_7za)

    # Precheck failure: output inside payload (or equal to payload) or already existing is rejected before payload tree scan.
    payload_snapshot = sorted(payload.rglob("*"))
    nested_output = payload / "nested_delivery"
    bad_outputs = [payload, nested_output]
    swapped_payload = payload.with_name(payload.name.swapcase())
    if swapped_payload.exists() and os.path.samefile(str(payload), str(swapped_payload)):
        bad_outputs.extend((swapped_payload, swapped_payload / "nested_delivery"))
    with monkeypatch.context() as precheck_patch:
        precheck_patch.setattr(portable_delivery, "admit_portable_payload_tree",
                               lambda *_args, **_kwargs: pytest.fail("admit_portable_payload_tree ran before output path precheck"))
        precheck_patch.setattr(portable_release, "admit_portable_payload",
                               lambda *_args, **_kwargs: pytest.fail("admit_portable_payload ran before output path precheck"))
        for bad_output in bad_outputs:
            with pytest.raises(ValueError, match="Delivery output must be outside the portable payload directory"):
                invoke_delivery(monkeypatch, payload, volumes, tools, bad_output)
            with pytest.raises(ValueError, match="Delivery output must be outside the portable payload directory"):
                portable_release.write_portable_archive(payload, bad_output / "archive.zip")
        existing_out = tmp_path / "already_exists"
        existing_out.mkdir()
        with pytest.raises(FileExistsError):
            invoke_delivery(monkeypatch, payload, volumes, tools, existing_out)
        with pytest.raises(ValueError, match="not a replaceable file"):
            portable_release.write_portable_archive(payload, existing_out)
        blocker_file = tmp_path / "blocker_file"
        blocker_file.write_bytes(b"not-a-dir")
        for non_replaceable_raw in (
            blocker_file / "nested" / "archive.zip",
            str(tmp_path / "delivery.zip") + "/.",
            str(tmp_path / "delivery.zip") + "/",
            "",
        ):
            with pytest.raises(ValueError, match="not a replaceable file"):
                portable_release.write_portable_archive(payload, non_replaceable_raw)
        for cli_raw in (
            str(tmp_path / "delivery.zip") + "/.",
            str(tmp_path / "delivery.zip") + "/",
        ):
            precheck_patch.setattr(sys, "argv", ["portable_release", "archive", str(payload), cli_raw])
            with pytest.raises(ValueError, match="not a replaceable file"):
                portable_release.main()
        assert not (tmp_path / "delivery.zip").exists()
        assert not (tmp_path / "new-dir").exists()
        blocker_file.unlink()
        existing_out.rmdir()
    assert not nested_output.exists()
    assert sorted(payload.rglob("*")) == payload_snapshot
    assert list(tmp_path.glob("aps_portable_delivery_*")) == []

    # Precheck failure: out-of-range byte limit or a delivery name Win32 cannot create is rejected before staging.
    for extra_args, pattern in (
        (["--maximum-bytes", "0"], "positive"),
        (["--maximum-bytes", "90000000"], "80,000,000"),
        (["--name", "../escape"], "single ASCII Win32 filename prefix"),
        (["--name", "nested/escape"], "single ASCII Win32 filename prefix"),
        (["--name", "CON.v1"], "single ASCII Win32 filename prefix"),
    ):
        monkeypatch.setattr(
            sys,
            "argv",
            ["portable_delivery", str(payload), str(volumes), str(tools), str(output), *extra_args],
        )
        with pytest.raises(ValueError, match=pattern):
            portable_delivery.main()
        assert not output.exists()
        assert list(tmp_path.glob("aps_portable_delivery_*")) == []
        assert list(tmp_path.glob("escape*.zip")) == []

    # The delivery name is a plain argument: it is refused before the 7-Zip support files are looked for.
    monkeypatch.setattr(
        sys,
        "argv",
        ["portable_delivery", str(payload), str(volumes), str(tmp_path / "no-tools"), str(output), "--name", "CON.v1"],
    )
    with pytest.raises(ValueError, match="single ASCII Win32 filename prefix"):
        portable_delivery.main()
    assert not output.exists()

    # Byte-limit failure during ZIP creation cleans temporary staging and leaves no output directory.
    monkeypatch.setattr(
        sys,
        "argv",
        ["portable_delivery", str(payload), str(volumes), str(tools), str(output), "--maximum-bytes", "10"],
    )
    with pytest.raises(ValueError, match="reaches or exceeds"):
        portable_delivery.main()
    assert not output.exists()
    assert list(tmp_path.glob("aps_portable_delivery_*")) == []

    # Retrying with valid limit on the exact same output path succeeds atomically.
    invoke_delivery(monkeypatch, payload, volumes, tools, output)
    for index in range(1, len(real_volumes) + 1):
        assert (output / f"APS_Win7_x64_{index:02d}.zip").is_file()
    assert (output / "README.txt").is_file()
    assert (output / "delivery.json").is_file()
    with pytest.raises(FileExistsError):
        invoke_delivery(monkeypatch, payload, volumes, tools, output)

    # write_portable_archive atomically replaces an existing ordinary .zip file and allows lexical folding over non-existent segments.
    portable_release.prepare_portable_directory(payload)
    archive_out = tmp_path / "APS_Portable_Win7_x64.zip"
    archive_out.write_bytes(b"stale-zip-placeholder")
    portable_release.write_portable_archive(payload, archive_out)
    with zipfile.ZipFile(str(archive_out)) as verified_zip:
        assert verified_zip.testzip() is None
        assert "APS_Portable/aps-portable.txt" in verified_zip.namelist()
    folded_ok = tmp_path / "new-dir" / ".." / "folded_ok.zip"
    portable_release.write_portable_archive(payload, folded_ok)
    assert (tmp_path / "folded_ok.zip").is_file()
    assert not (tmp_path / "new-dir").exists()

    # CRLF schema.sql in payload matches LF repo schema.sql, while drifted CRLF schema.sql is rejected.
    repo_schema_lf = (ROOT / "schema.sql").read_bytes().replace(b"\r\n", b"\n")
    (payload / "schema.sql").write_bytes(repo_schema_lf.replace(b"\n", b"\r\n"))
    portable_release.require_payload_files(payload, ("schema.sql",))
    if sys.platform == "darwin" and Path("/tmp").is_symlink():
        tmp_archive = Path("/tmp") / f"aps_portable_tmp_check_{os.getpid()}.zip"
        try:
            portable_release.write_portable_archive(payload, tmp_archive)
            assert tmp_archive.is_file()
        finally:
            tmp_archive.unlink(missing_ok=True)
    (payload / "schema.sql").write_bytes(repo_schema_lf.replace(b"\n", b"\r\n") + b"-- drift\r\n")
    with pytest.raises(ValueError, match="schema\\.sql does not match"):
        portable_release.require_payload_files(payload, ("schema.sql",))


def test_windows_delivery_verifies_volumes_with_isolated_staged_7za_only(tmp_path, monkeypatch):
    payload = fixture_payload(tmp_path)
    tools = _prepare_delivery_tools_and_packaging(tmp_path, monkeypatch)
    # 即使源 tools/x64 下混放了包外 7z.dll，隔离的 bootstrap/tools 里也绝不带入该 DLL。
    (tools / "x64/7z.dll").write_bytes(b"MZcompanion-dll-must-not-stage")
    volumes = tmp_path / "volumes"
    _build_real_volumes(payload, volumes)
    output = tmp_path / "release-isolated-7za"
    observed = {}
    real_resolve = portable_delivery._resolve_sevenzip_extractor

    def capture_resolve(staged_tools):
        observed["staged_tools"] = staged_tools
        observed["staged_names"] = sorted(p.name for p in staged_tools.iterdir())
        with monkeypatch.context() as win:
            win.setattr(portable_delivery.os, "name", "nt")
            observed["windows_extractor"] = real_resolve(staged_tools)
        return real_resolve(staged_tools)

    def capture_verify(
        extractor, volume_paths, expected_volume_bytes, payload_dir, admitted_files, admitted_dirs, temporary
    ):
        observed["under_temp"] = temporary in observed["staged_tools"].parents
        observed["volume_count"] = len(volume_paths)
        observed["expected_volume_bytes"] = expected_volume_bytes

    monkeypatch.setattr(portable_delivery, "_resolve_sevenzip_extractor", capture_resolve)
    monkeypatch.setattr(portable_delivery, "_verify_volumes_match_payload", capture_verify)
    invoke_delivery(monkeypatch, payload, volumes, tools, output)
    assert observed["under_temp"] is True
    assert observed["volume_count"] >= 2
    assert observed["windows_extractor"] == str(observed["staged_tools"] / "7za.exe")
    assert observed["staged_names"] == ["7za.exe", "License.txt", "readme.txt"]


def test_trailing_stale_volume_and_tail_bytes_are_rejected_by_real_sevenzip(tmp_path, monkeypatch):
    """R5-MIN19：复用分卷目录残留多余尾卷（如 .003）或尾卷多余字节时，7za l -slt / x 告警必须拦截且零残留。"""
    payload = fixture_payload(tmp_path)
    tools = _prepare_delivery_tools_and_packaging(tmp_path, monkeypatch)

    # 1) 两卷归档混入残留第三卷 .003 -> 真实 7za/7zz 报尾随数据告警，必须拒绝且零残留。
    multi_volumes = tmp_path / "multi_volumes"
    built_multi = _build_real_volumes(payload, multi_volumes, split_bytes=40960, min_volumes=2)
    assert len(built_multi) >= 2
    stale_next_name = f"APS_Portable.7z.{len(built_multi) + 1:03d}"
    (multi_volumes / stale_next_name).write_bytes(b"stale trailing volume from older build" * 32)
    out_multi = tmp_path / "release_stale_tail_vol"
    with pytest.raises(ValueError, match="archive warnings|does not match 7z archive header"):
        invoke_delivery(monkeypatch, payload, multi_volumes, tools, out_multi)
    assert not out_multi.exists()
    assert list(tmp_path.glob("aps_portable_delivery_*")) == []

    # 2) 单卷归档 .001 正常放行；混入残留 .002 或末尾追加多余字节均拒绝且零残留。
    single_volumes = tmp_path / "single_volumes"
    built_single = _build_real_volumes(payload, single_volumes, split_bytes=10_000_000, min_volumes=1)
    assert [p.name for p in built_single] == ["APS_Portable.7z.001"]
    out_single_ok = tmp_path / "release_single_ok"
    invoke_delivery(monkeypatch, payload, single_volumes, tools, out_single_ok)
    assert (out_single_ok / "APS_Win7_x64_01.zip").is_file()

    (single_volumes / "APS_Portable.7z.002").write_bytes(b"stale second volume" * 32)
    out_single_extra = tmp_path / "release_single_extra"
    with pytest.raises(ValueError, match="archive warnings|does not match 7z archive header"):
        invoke_delivery(monkeypatch, payload, single_volumes, tools, out_single_extra)
    assert not out_single_extra.exists()
    assert list(tmp_path.glob("aps_portable_delivery_*")) == []
    (single_volumes / "APS_Portable.7z.002").unlink()

    vol1 = single_volumes / "APS_Portable.7z.001"
    vol1.write_bytes(vol1.read_bytes() + b"trailing-garbage-after-eof")
    out_single_tail = tmp_path / "release_single_tail_bytes"
    with pytest.raises(ValueError, match="archive warnings|does not match 7z archive header"):
        invoke_delivery(monkeypatch, payload, single_volumes, tools, out_single_tail)
    assert not out_single_tail.exists()
    assert list(tmp_path.glob("aps_portable_delivery_*")) == []


def test_payload_filename_containing_tail_size_marker_passes_real_sevenzip_verification(tmp_path, monkeypatch):
    """R6-MIN10：归档告警仅查 7za l -slt 归档头与命令汇总行，不误伤成员文件名含 'tail size =' 的合法载荷。"""
    payload = fixture_payload(tmp_path)
    (payload / "tail size = 0.txt").write_bytes(b"legitimate payload file")
    tools = _prepare_delivery_tools_and_packaging(tmp_path, monkeypatch)
    volumes = tmp_path / "volumes"
    built = _build_real_volumes(payload, volumes, split_bytes=16384, min_volumes=2)
    output = tmp_path / "release_tail_filename"
    invoke_delivery(monkeypatch, payload, volumes, tools, output)
    assert len(list(output.glob("APS_Win7_x64_*.zip"))) == len(built)
    assert (output / "delivery.json").is_file()


@pytest.mark.skipif(os.name != "nt" or not POWERSHELL.exists(),
                    reason="Actual Windows PowerShell is required")
def test_windows_installer_deploys_intact_parts_and_refuses_corruption(tmp_path, monkeypatch):
    for name in ("Start.cmd", "Start.ps1", "SampleOn.cmd", "SampleOff.cmd"):
        assert (ROOT / "packaging/win7" / name).is_file(), name
    tools_dir = _stage_windows_sevenzip_tools(tmp_path / "tools")
    payload = fixture_payload(tmp_path)
    (payload / "data.bin").write_bytes(os.urandom(9000))
    volumes = tmp_path / "volumes"
    volumes.mkdir()
    subprocess.run([str(tools_dir / "x64/7za.exe"), "a", "-t7z", "-mx=0", "-v4096b",
                    str(volumes / "APS_Portable.7z"), payload.name], cwd=str(payload.parent),
                   stdout=subprocess.PIPE, stderr=subprocess.STDOUT, check=True)
    release = tmp_path / "release"
    invoke_delivery(monkeypatch, payload, volumes, tools_dir, release)
    archives = sorted(release.glob("*.zip"))
    assert len(archives) > 1

    def run_install_case(name, fault, *extra_args):
        case = tmp_path / name
        case.mkdir()
        for archive in archives:
            shutil.copyfile(str(archive), str(case / archive.name))
        bootstrap = case / "extract"
        with zipfile.ZipFile(str(archives[0])) as archive:
            archive.extractall(str(bootstrap))
        fault(case, bootstrap)
        result = subprocess.run([str(POWERSHELL), "-NoProfile", "-ExecutionPolicy", "Bypass", "-File",
                                 str(bootstrap / "Install.ps1"), *extra_args], stdout=subprocess.PIPE,
                                stderr=subprocess.STDOUT, timeout=60)
        return result, bootstrap / "Application"

    # Native -VerifyOnly positive check: verifies parts + 7z listing against files.csv without creating Application.
    verify_ok, verify_app = run_install_case("verify-only-ok", lambda *_: None, "-VerifyOnly")
    assert verify_ok.returncode == 0, verify_ok.stdout.decode(errors="replace")
    assert "PASS:" in verify_ok.stdout.decode(errors="replace")
    assert not verify_app.exists()

    result, application = run_install_case("用户 部署 !", lambda *_: None, "-NoOpen")
    assert result.returncode == 0, result.stdout.decode(errors="replace")
    for original in portable_release.admit_portable_payload(payload):
        assert (application / "APS_Portable" / original.relative_to(payload)).read_bytes() == original.read_bytes()
    for name in ("Start.cmd", "Start.ps1", "SampleOn.cmd", "SampleOff.cmd", "files.csv"):
        assert (application / name).is_file()
    assert not (application / "APS_Portable/user-data").exists()
    assert not (application / "sample-context").exists()

    def damage_zip(case, bootstrap):
        path = case / archives[1].name
        data = bytearray(path.read_bytes())
        with zipfile.ZipFile(str(path)) as archive:
            item = archive.infolist()[0]
            offset = item.header_offset + 30 + len(item.filename.encode("ascii")) + len(item.extra)
        data[offset] ^= 1
        path.write_bytes(data)

    result, application = run_install_case("damaged-same-size-zip", damage_zip, "-NoOpen")
    assert result.returncode == 1
    assert not application.exists()

    def existing_destination(case, bootstrap):
        (bootstrap / "Application").mkdir()
        (bootstrap / "Application/user-data.txt").write_bytes(b"keep original business data")

    result, application = run_install_case("existing-destination", existing_destination, "-NoOpen")
    assert result.returncode == 1
    assert (application / "user-data.txt").read_bytes() == b"keep original business data"
    assert list(application.iterdir()) == [application / "user-data.txt"]
