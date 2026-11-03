import asyncio
import os

import pytest

from ashen_review_bot import runtime
from ashen_review_bot.process import ProcessFailure, command


def executable(path):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("#!/bin/sh\nexit 0\n")
    path.chmod(0o755)
    return path


def test_custom_codex_installation_is_preserved(tmp_path, monkeypatch):
    custom = executable(tmp_path / "custom/codex")
    other = executable(tmp_path / "bin/codex")
    monkeypatch.setenv("PATH", str(other.parent))
    assert runtime.codex_binary(str(custom)) == str(custom)


@pytest.mark.parametrize("path_available", [True, False])
def test_broken_standard_symlink_falls_back_to_existing_cli(tmp_path, monkeypatch, path_available):
    old = tmp_path / "old/codex"
    old.parent.mkdir()
    old.symlink_to(tmp_path / "removed-app/codex")
    bundled = executable(tmp_path / "app/new/codex")
    on_path = executable(tmp_path / "bin/codex") if path_available else tmp_path / "absent/codex"
    monkeypatch.setenv("PATH", str(on_path.parent))
    monkeypatch.setattr(runtime, "CODEX_ENTRYPOINTS", (str(old), str(bundled)))
    selected = runtime.codex_binary(str(old))
    assert selected == str(on_path if path_available else bundled)
    assert asyncio.run(command([selected, "--version"])) == ""
    assert old.is_symlink() and not old.exists()  # Never repairs global installation files.


def test_cli_is_resolved_again_after_app_layout_changes(tmp_path, monkeypatch):
    old = executable(tmp_path / "old/codex")
    bundled = tmp_path / "app/new/codex"
    monkeypatch.setenv("PATH", str(tmp_path / "absent"))
    monkeypatch.setattr(runtime, "CODEX_ENTRYPOINTS", (str(old), str(bundled)))
    assert runtime.codex_binary("codex") == str(old)
    old.unlink()
    executable(bundled)
    assert runtime.codex_binary("codex") == str(bundled)


def test_missing_custom_cli_does_not_silently_switch_installations(tmp_path, monkeypatch):
    other = executable(tmp_path / "bin/codex")
    monkeypatch.setenv("PATH", str(other.parent))
    with pytest.raises(ProcessFailure, match="codex_bin"):
        runtime.codex_binary(str(tmp_path / "custom/codex"))


def test_missing_all_cli_candidates_has_actionable_error(tmp_path, monkeypatch):
    monkeypatch.setenv("PATH", str(tmp_path))
    monkeypatch.setattr(runtime, "CODEX_ENTRYPOINTS", (str(tmp_path / "absent"),))
    with pytest.raises(ProcessFailure, match="找不到可用的 Codex CLI"):
        runtime.codex_binary("codex")


def test_missing_process_never_echoes_command_arguments(tmp_path):
    with pytest.raises(ProcessFailure) as error:
        asyncio.run(command([tmp_path / "missing-cli", "--token", "never-print-this-secret"]))
    assert "missing-cli" in str(error.value) and "不存在" in str(error.value)
    assert "never-print-this-secret" not in str(error.value)


def test_missing_working_directory_is_distinguished(tmp_path):
    with pytest.raises(ProcessFailure, match="工作目录不存在"):
        asyncio.run(command(["/bin/echo", "ok"], cwd=tmp_path / "missing"))
