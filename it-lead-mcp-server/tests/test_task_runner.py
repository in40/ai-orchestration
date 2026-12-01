"""Tests for build_environment.task_runner — mocked gradle, no network."""

from __future__ import annotations

import subprocess
import zipfile
from pathlib import Path

import pytest

from build_environment import android_project, artifact
from build_environment.task_runner import TaskRunnerError, run_android_build_task

from .conftest import GRADLE_VERSION

BADGING_OK = "package: name='com.example.hello' versionCode='1' versionName='1.0'\n"


class FakeArtifactSubprocess:
    CompletedProcess = subprocess.CompletedProcess
    SubprocessError = subprocess.SubprocessError
    PIPE = subprocess.PIPE

    def __init__(self, stdout_text: str = BADGING_OK, returncode: int = 0):
        self.stdout_text = stdout_text
        self.returncode = returncode

    def run(self, cmd, **kwargs):
        out = kwargs.get("stdout")
        if out is not None and hasattr(out, "write"):
            out.write(self.stdout_text.encode("utf-8"))
        return subprocess.CompletedProcess(cmd, self.returncode, stdout=self.stdout_text, stderr="")


class FakeGradleSubprocess:
    """Mocked gradle: 'builds' a fake APK zip instead of running java."""

    CompletedProcess = subprocess.CompletedProcess
    SubprocessError = subprocess.SubprocessError

    def __init__(self, project_dir: Path, returncode: int = 0):
        self.project_dir = project_dir
        self.returncode = returncode
        self.calls: list[list[str]] = []
        self.envs: list[dict] = []

    def run(self, cmd, **kwargs):
        self.calls.append(list(cmd))
        self.envs.append(dict(kwargs.get("env") or {}))
        if self.returncode == 0:
            out = self.project_dir / "app" / "build" / "outputs" / "apk" / "debug"
            out.mkdir(parents=True, exist_ok=True)
            with zipfile.ZipFile(out / "app-debug.apk", "w", zipfile.ZIP_DEFLATED) as zf:
                zf.writestr("AndroidManifest.xml", "<manifest package='com.example.hello'/>")
                zf.writestr("classes.dex", "dex\n035\x00fake")
        return subprocess.CompletedProcess(cmd, self.returncode, stdout="", stderr="boom")


def _stub_validator(monkeypatch, tmp_path):
    monkeypatch.setenv("ANDROID_HOME", str(tmp_path / "sdk"))
    fake_aapt = tmp_path / "sdk" / "build-tools" / "34.0.0" / "aapt2"
    monkeypatch.setattr(artifact, "find_build_tool", lambda sdk, name: fake_aapt)
    monkeypatch.setattr(artifact, "subprocess", FakeArtifactSubprocess())


def test_run_android_build_task_fake(recipe_path, toolchain_dir, tmp_path, monkeypatch):
    _stub_validator(monkeypatch, tmp_path)
    project = tmp_path / "proj"
    result = run_android_build_task(project, fake=True, recipe_path=recipe_path)

    assert result["ok"] is True
    assert result["mode"] == "fake"
    apk = Path(result["apk"])
    assert apk.is_file()
    assert result["validation"]["package"] == "com.example.hello"


def test_run_android_build_task_real_with_mocked_gradle(recipe_path, toolchain_dir, tmp_path, monkeypatch):
    project = tmp_path / "proj"
    project.mkdir()

    # Pretend the installer already put gradle into the toolchain.
    gradle_bin = toolchain_dir / "gradle" / GRADLE_VERSION / "bin" / "gradle"
    gradle_bin.parent.mkdir(parents=True)
    gradle_bin.write_text("#!/bin/sh\n")
    gradle_bin.chmod(0o755)
    (tmp_path / "sdk").mkdir()

    fake_gradle = FakeGradleSubprocess(project)
    monkeypatch.setattr(android_project, "subprocess", fake_gradle)
    _stub_validator(monkeypatch, tmp_path)

    result = run_android_build_task(project, recipe_path=recipe_path)

    assert result["ok"] is True
    assert result["mode"] == "real"
    assert Path(result["apk"]).is_file()
    assert fake_gradle.calls[0][0] == str(gradle_bin)
    assert "assembleDebug" in fake_gradle.calls[0]
    env = fake_gradle.envs[0]
    assert env["ANDROID_HOME"] == str(tmp_path / "sdk")
    assert env["GRADLE_USER_HOME"] == str(toolchain_dir / "gradle-home")
    assert (toolchain_dir / "gradle-home").is_dir()


def test_run_android_build_task_reports_gradle_failure(recipe_path, toolchain_dir, tmp_path, monkeypatch):
    project = tmp_path / "proj"
    project.mkdir()
    gradle_bin = toolchain_dir / "gradle" / GRADLE_VERSION / "bin" / "gradle"
    gradle_bin.parent.mkdir(parents=True)
    gradle_bin.write_text("#!/bin/sh\n")
    (tmp_path / "sdk").mkdir()
    monkeypatch.setattr(android_project, "subprocess", FakeGradleSubprocess(project, returncode=1))
    _stub_validator(monkeypatch, tmp_path)

    with pytest.raises(TaskRunnerError, match="assembleDebug failed"):
        run_android_build_task(project, recipe_path=recipe_path)
