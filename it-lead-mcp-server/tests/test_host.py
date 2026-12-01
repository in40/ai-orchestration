"""Host feasibility: impossible requirements must go needs_revision, honestly."""

import pytest

from build_environment import constants
from build_environment.exceptions import NeedsRevisionError
from build_environment.host import (
    can_write_toolchain_dir,
    check_host_requirements,
    free_space_mb,
    has_kvm,
)
from build_environment.recipe import recipe_from_dict


def test_ok_recipe_passes(recipe):
    check_host_requirements(recipe)  # must not raise


def test_emulator_requirement_is_needs_revision(recipe_path, monkeypatch):
    import json

    data = json.loads(recipe_path.read_text(encoding="utf-8"))
    data["emulator_enabled"] = True
    recipe = recipe_from_dict(data)
    assert constants.EMULATOR_ENABLED is False
    with pytest.raises(NeedsRevisionError) as excinfo:
        check_host_requirements(recipe)
    assert str(excinfo.value) == constants.EMULATOR_DISABLED_REASON
    assert "emulator" in excinfo.value.reason.lower()


def test_unknown_component_is_needs_revision(recipe_path):
    import json

    data = json.loads(recipe_path.read_text(encoding="utf-8"))
    data["components"] = ["android-sdk", "xcode-15"]
    recipe = recipe_from_dict(data)
    with pytest.raises(NeedsRevisionError) as excinfo:
        check_host_requirements(recipe)
    assert "xcode-15" in excinfo.value.reason


def test_no_free_space_is_needs_revision(recipe, monkeypatch):
    from build_environment import host

    monkeypatch.setattr(host, "free_space_mb", lambda path: 1.0)
    with pytest.raises(NeedsRevisionError) as excinfo:
        check_host_requirements(recipe)
    assert "free" in excinfo.value.reason.lower()


def test_no_write_access_is_needs_revision(recipe, monkeypatch):
    from build_environment import host

    monkeypatch.setattr(host, "can_write_toolchain_dir", lambda path: False)
    with pytest.raises(NeedsRevisionError) as excinfo:
        check_host_requirements(recipe)
    assert "write" in excinfo.value.reason.lower()


def test_free_space_mb_positive_on_tmp(toolchain_dir):
    assert free_space_mb(toolchain_dir / "not" / "created" / "yet") > 0


def test_can_write_toolchain_dir_true(tmp_path):
    assert can_write_toolchain_dir(tmp_path / "new-root") is True


def test_can_write_toolchain_dir_false_on_file(tmp_path):
    blocker = tmp_path / "blocker"
    blocker.write_text("x", encoding="utf-8")
    assert can_write_toolchain_dir(blocker / "sub") is False


def test_has_kvm_returns_bool():
    assert isinstance(has_kvm(), bool)
