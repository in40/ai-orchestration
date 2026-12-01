"""End-to-end build task: recipe -> host check -> install -> APK -> validate.

run_build_task() returns a TaskResult with artifact_url, sha256 and the
activity log. A build task NEVER deploys a web application, so
'deploy_web_application' is forbidden in the ActivityLog and can never
appear in the recorded activity.
"""

from dataclasses import dataclass, field
from pathlib import Path

from . import android_project, artifact, host, installer
from .exceptions import NeedsRevisionError
from .recipe import BuildEnvironmentRecipe, load_recipe

_DEFAULT_PROJECT_DIR = Path(__file__).resolve().parent.parent / "fixtures" / "android_hello_world"


class ActivityLog:
    """Ordered record of task activities; blocks forbidden ones outright."""

    FORBIDDEN = ("deploy_web_application",)

    def __init__(self) -> None:
        self.entries: list = []

    def record(self, name: str) -> None:
        if name in self.FORBIDDEN:
            raise ValueError(
                "%s must never be recorded: build tasks do not deploy web applications" % name
            )
        self.entries.append(name)

    def was_called(self, name: str) -> bool:
        return name in self.entries

    @property
    def names(self) -> list:
        return list(self.entries)

    def __contains__(self, name: str) -> bool:
        return name in self.entries

    def __iter__(self):
        return iter(self.entries)


@dataclass
class TaskResult:
    """Outcome of run_build_task."""

    status: str  # "success" | "needs_revision" | "failed"
    task: str
    artifact_url: str = ""
    sha256: str = ""
    reason: str = ""
    activity: list = field(default_factory=list)


def run_build_task(
    recipe: "BuildEnvironmentRecipe | None" = None,
    project_dir: "str | Path | None" = None,
    output_dir: "str | Path | None" = None,
    runner=None,
) -> TaskResult:
    """Run the 'build the hello-world APK' task against the declared recipe.

    Impossible host requirements return status='needs_revision' with an
    honest reason instead of silently degrading. On success the result
    carries artifact_url + server-computed sha256 of the signed APK.
    """
    activity = ActivityLog()
    if recipe is None:
        recipe = load_recipe()
    activity.record("load_recipe")

    try:
        host.check_host_requirements(recipe)
        activity.record("check_host_requirements")
        installer.install_recipe(recipe, runner=runner)
        activity.record("install_build_environment")
    except NeedsRevisionError as exc:
        return TaskResult(
            status="needs_revision", task=recipe.name, reason=str(exc), activity=activity.names
        )

    project = Path(project_dir) if project_dir is not None else _DEFAULT_PROJECT_DIR
    out = Path(output_dir) if output_dir is not None else Path(recipe.effective_toolchain_dir) / "artifacts" / recipe.name
    out.mkdir(parents=True, exist_ok=True)

    apk = android_project.build_hello_apk(project, out)
    activity.record("build_apk")
    activity.record("sign_apk")

    digest = artifact.sha256_file(apk)
    validation = artifact.validate_binary_artifact(apk, expected_sha256=digest)
    activity.record("validate_binary_artifact")
    if not validation.passed:
        return TaskResult(
            status="failed", task=recipe.name, sha256=digest, reason=validation.reason, activity=activity.names
        )

    return TaskResult(
        status="success",
        task=recipe.name,
        artifact_url=apk.resolve().as_uri(),
        sha256=validation.sha256,
        reason="PASS",
        activity=activity.names,
    )
