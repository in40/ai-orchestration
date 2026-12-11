"""Host feasibility: impossible requirements must go needs_revision, honestly."""

import json

import pytest

from build_environment import constants
from build_environment.exceptions import NeedsRevisionError
from build_environment.host import (
    can_write_toolchain_dir,
    check_host_requirements,
    free_space_mb,
    has_kvm,
)
from build_environment.recipe import load_recipe


@pytest.fixture
def recipe(recipe_path):
    """Parsed recipe from the shared conftest file fixture."""
    return load_recipe(recipe_path)


def _recipe_from_dict(data, tmp_path):
    p = tmp_path / "recipe-under-test.json"
    p.write_text(json.dumps(data), encoding="utf-8")
    return load_recipe(p)


def test_ok_recipe_passes(recipe, monkeypatch):
    # Hermetic: this test asserts the *recipe* is feasible on a compliant host,
    # not the free space of whatever filesystem the runner happens to use. The
    # real check reads shutil.disk_usage(tmp_path); on a runner whose /tmp is a
    # small tmpfs (observed: 979 MB free < constants.MIN_FREE_MB = 1024) the
    # honest production code raised NeedsRevisionError and the test failed for
    # an environmental reason. Same env-dependence class as the :5005 port probe
    # and the /tmp/oc-builds workspace root - stubbed test-side, production code
    # untouched. The low-space branch itself is covered by
    # test_no_free_space_is_needs_revision.
    from build_environment import host

    monkeypatch.setattr(
        host, "free_space_mb", lambda path: constants.MIN_FREE_MB + 4096
    )
    check_host_requirements(recipe)  # must not raise


def test_emulator_requirement_is_needs_revision(recipe_path, tmp_path):
    data = json.loads(recipe_path.read_text(encoding="utf-8"))
    data["emulator_enabled"] = True
    recipe = _recipe_from_dict(data, tmp_path)
    assert constants.EMULATOR_ENABLED is False
    with pytest.raises(NeedsRevisionError) as excinfo:
        check_host_requirements(recipe)
    assert str(excinfo.value) == constants.EMULATOR_DISABLED_REASON
    assert "emulator" in excinfo.value.reason.lower()


def test_unknown_component_is_needs_revision(recipe_path, tmp_path):
    data = json.loads(recipe_path.read_text(encoding="utf-8"))
    data["components"] = {"android-sdk": {"version": "34"},
                          "gradle": {"version": "8.7",
                                     "sha256": "0" * 64},
                          "xcode-15": {"version": "15"}}
    recipe = _recipe_from_dict(data, tmp_path)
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
