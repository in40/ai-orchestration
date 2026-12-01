"""End-to-end and negative-case tests for run_build_task."""

import json
from pathlib import Path

import pytest

from build_environment import EMULATOR_DISABLED_REASON
from build_environment.artifact import sha256_file, validate_binary_artifact
from build_environment.recipe import BuildEnvironmentRecipe, load_recipe
from build_environment.task_runner import ActivityLog, TaskResult, run_build_task


def test_end_to_end_build_produces_signed_apk(recipe, hello_project, output_dir, mock_subprocess):
    result = run_build_task(recipe=recipe, project_dir=hello_project, output_dir=output_dir)
    assert result.status == "success"
    assert result.artifact_url.startswith("file://")
    apk_path = Path(result.artifact_url.removeprefix("file://"))
    assert apk_path.is_file()
    # sha256 in the result matches the digest computed on the server side.
    assert result.sha256 == sha256_file(apk_path)
    validation = validate_binary_artifact(apk_path, expected_sha256=result.sha256)
    assert validation.passed is True
    # Activity shows the full chain and no web deployment.
    assert "install_build_environment" in result.activity
    assert "build_apk" in result.activity
    assert "validate_binary_artifact" in result.activity
    assert "deploy_web_application" not in result.activity


def test_end_to_end_repo_recipe(tmp_path, toolchain_dir, mock_subprocess):
    recipe = load_recipe()  # the committed build-environment.json
    result = run_build_task(recipe=recipe, output_dir=tmp_path / "artifacts")
    assert result.status == "success"
    assert result.sha256 and validate_binary_artifact(
        Path(result.artifact_url.removeprefix("file://")), expected_sha256=result.sha256
    ).passed


def test_negative_case_missing_toolchain_goes_needs_revision(recipe_path, toolchain_dir, mock_subprocess):
    data = json.loads(recipe_path.read_text(encoding="utf-8"))
    data["components"] = ["android-sdk", "flutter-sdk"]
    bad_recipe = BuildEnvironmentRecipe(**data)
    result = run_build_task(recipe=bad_recipe, output_dir=toolchain_dir / "out")
    assert result.status == "needs_revision"
    assert "flutter-sdk" in result.reason
    assert result.artifact_url == ""
    assert mock_subprocess == []  # nothing was installed


def test_negative_case_emulator_requirement_goes_needs_revision(recipe_path, toolchain_dir):
    data = json.loads(recipe_path.read_text(encoding="utf-8"))
    data["emulator_enabled"] = True
    bad_recipe = BuildEnvironmentRecipe(**data)
    result = run_build_task(recipe=bad_recipe)
    assert result.status == "needs_revision"
    assert result.reason == EMULATOR_DISABLED_REASON


def test_activity_log_forbids_deploy_web_application():
    log = ActivityLog()
    with pytest.raises(ValueError):
        log.record("deploy_web_application")
    assert "deploy_web_application" not in log


def test_task_result_defaults():
    result = TaskResult(status="success", task="x")
    assert result.artifact_url == ""
    assert result.activity == []
