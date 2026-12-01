"""Exceptions for the build_environment package."""


class RecipeError(Exception):
    """The build-environment recipe is missing, malformed or invalid."""


class NeedsRevisionError(Exception):
    """The requirement is impossible on this host.

    Carries an honest, human-readable reason so the task can go to
    needs_revision instead of silently degrading.
    """

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason
