"""Tests for build_environment.artifact — APK validation on fixtures."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from build_environment import artifact
from build_environment.artifact import ApkValidationError, find_build_tool, validate_apk

BADGING_OK = (
    "package: name='com.example.hello' versionCode='1' versionName='1.0' "
    "platformBuildVersionName='14'\n"
    "application-label:'Hello'\n"
    "launchable-activity: name='com.example.hello.MainActivity'\n"
)


class FakeSubprocess:
    """Stands in for the subprocess module inside artifact/android_project."""

    CompletedProcess = subprocess.CompletedProcess
    SubprocessError = subprocess.SubprocessError
    PIPE = subprocess.PIPE

    def __init__(self, stdout_text: str, returncode: int = 0):
        self.stdout_text = stdout_text
        self.returncode = returncode
        self.calls: list[list[str]] = []

    def run(self, cmd, **kwargs):
        self.calls.append(list(cmd))
        out = kwargs.get("stdout")
        if out is not None and hasattr(out, "write"):
            out.write(self.stdout_text.encode("utf-8"))
        return subprocess.CompletedProcess(
            cmd, self.returncode, stdout=self.stdout_text, stderr=""
        )


def _stub_tools(monkeypatch, tmp_path, tool: Path | None = None):
    monkeypatch.setenv("ANDROID_HOME", str(tmp_path / "sdk"))
    found = tool or (tmp_path / "sdk" / "build-tools" / "34.0.0" / "aapt2")
    monkeypatch.setattr(artifact, "find_build_tool", lambda sdk, name: found)
    fake = FakeSubprocess(BADGING_OK)
    monkeypatch.setattr(artifact, "subprocess", fake)
    return fake


def test_find_build_tool(tmp_path):
    sdk = tmp_path / "sdk"
    assert find_build_tool(sdk, "aapt2") is None
    for version in ("33.0.0", "34.0.0"):
        tool = sdk / "build-tools" / version / "aapt2"
        tool.parent.mkdir(parents=True, exist_ok=True)
        tool.write_text("#!/bin/sh\n")
        tool.chmod(0o755)
    assert find_build_tool(sdk, "aapt2") == sdk / "build-tools" / "34.0.0" / "aapt2"


def test_validate_apk_accepts_valid_zip(valid_apk, monkeypatch, tmp_path):
    fake = _stub_tools(monkeypatch, tmp_path)
    result = validate_apk(valid_apk)
    assert result["apk"] == str(valid_apk)
    assert result["package"] == "com.example.hello"
    assert result["badging"] == "ok"
    assert result["signature"] in ("verified", "skipped (apksigner not found)")
    assert any("badging" in " ".join(call) for call in fake.calls)


def test_validate_apk_rejects_broken_zip(broken_apk, monkeypatch, tmp_path):
    _stub_tools(monkeypatch, tmp_path)
    with pytest.raises(ApkValidationError, match="not a valid zip"):
        validate_apk(broken_apk)


def test_validate_apk_fails_without_aapt2(valid_apk, monkeypatch, tmp_path):
    monkeypatch.setenv("ANDROID_HOME", str(tmp_path / "sdk"))
    monkeypatch.setattr(artifact, "find_build_tool", lambda sdk, name: None)
    with pytest.raises(ApkValidationError, match="aapt2 not found"):
        validate_apk(valid_apk)


def test_validate_apk_fails_on_unreadable_badging(valid_apk, monkeypatch, tmp_path):
    monkeypatch.setenv("ANDROID_HOME", str(tmp_path / "sdk"))
    found = tmp_path / "sdk" / "build-tools" / "34.0.0" / "aapt2"
    monkeypatch.setattr(artifact, "find_build_tool", lambda sdk, name: found)
    monkeypatch.setattr(artifact, "subprocess", FakeSubprocess("ERROR: could not read manifest"))
    with pytest.raises(ApkValidationError, match="unreadable"):
        validate_apk(valid_apk)


def test_validate_apk_missing_file(tmp_path, monkeypatch):
    monkeypatch.setenv("ANDROID_HOME", str(tmp_path / "sdk"))
    with pytest.raises(ApkValidationError, match="not found"):
        validate_apk(tmp_path / "nope.apk")
