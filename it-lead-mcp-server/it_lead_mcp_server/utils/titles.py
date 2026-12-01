"""Human-readable task titles.

The list view used to show "Task: task-1796057992000" for every row, which made
a busy board unreadable: you could not tell the live task from the one that was
cancelled a week ago without opening each one. The first line of the description
is what the requestor actually wrote, so use it.
"""
import re

_MAX = 90


def human_title(task_id, description, fallback=None):
    """One-line title from the requestor's text; never the bare id if we can help."""
    for line in (description or "").splitlines():
        line = re.sub(r"\s+", " ", line).strip()
        if not line:
            continue
        # strip markdown noise the requestor pastes in
        line = re.sub(r"^[-*#>\s]+", "", line)
        line = re.sub(r"^(задача\s*№?\s*\d+\s*[:.)-]\s*)", "", line, flags=re.I)
        if len(line) > _MAX:
            cut = line[:_MAX]
            line = cut[:cut.rfind(" ")] + "…" if " " in cut else cut + "…"
        return line or (fallback or f"Task: {task_id}")
    return fallback or f"Task: {task_id}"
