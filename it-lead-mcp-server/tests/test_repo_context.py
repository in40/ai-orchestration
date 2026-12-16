"""planner-repo-context acceptance tests (design v4, branch 7(а)).

Run: it-lead-mcp-server/venv/bin/python -m pytest it-lead-mcp-server/tests/test_repo_context.py -q

Numbering follows the design's acceptance list: 1, 2, 3, 4, 4-бис, 5, 5-бис,
5-тер, 6, 6-бис, 7 (+reader freshness), 8, 9 (+9-бис), 10.
"""
import os
import re
import subprocess
import time

import pytest

from it_lead_mcp_server.utils import repo_context as rc
from it_lead_mcp_server.utils.task_assignment import TaskAssignmentManager as T
from it_lead_mcp_server.handlers.human_interface_handlers import apply_human_answers


# --- fixtures ----------------------------------------------------------------

@pytest.fixture
def repo(tmp_path):
    """A product mirror fixture: deep module tree + manifests + entry files."""
    d = tmp_path / "mirror"
    deep = d / "app" / "src" / "main" / "java" / "com" / "x" / "app" / "data"
    deep.mkdir(parents=True)
    (deep / "DeepRepository.kt").write_text("class DeepRepository")
    (d / "app" / "src" / "main" / "java" / "com" / "x" / "app").mkdir(parents=True, exist_ok=True)
    (d / "app" / "src" / "main" / "java" / "com" / "x" / "app" / "MainActivity.kt").write_text("class MainActivity")
    (d / "app" / "build.gradle").write_text("implementation 'io.coil-kt:coil-compose:2.6'\n")
    (d / "gradle").mkdir()
    (d / "gradle" / "libs.versions.toml").write_text("[versions]\ncoil = \"2.6\"\n")
    return str(d)


class Stub(T):
    """In-memory manager: no DB, no LLM; events collected, state in a dict."""

    def __init__(self, mirror=None, product=True):
        self.md = {"product_id": 7 if product else None}
        self._mirror = mirror
        self.events = []
        self.state = {}

    def _task_status(self, tid):
        return "awaiting_input"

    def _is_terminal(self, tid):
        return False

    def _md_of(self, tid):
        return (None, self.md)

    def _merge_metadata(self, tid, patch):
        self.md.update(patch)

    def _pid_from(self, md):
        return (md or {}).get("product_id")

    def _attachment_names(self, tid):
        return []

    def _product_mirror(self, md):
        return self._mirror

    def _log_activity(self, tid, ev, agent=None, detail=""):
        self.events.append((ev, str(detail)))

    def _repo_state(self):
        return ((lambda k: self.state.get(k)),
                (lambda k, v: self.state.__setitem__(k, v)))

    # legacy chain fully disabled: anything answered here is answered by the
    # repo boundary or by nobody — tests see the boundary's decision purely.
    def _autoanswer(self, field):
        return None

    def _prior_answer(self, t, f):
        return None

    def _mirror_autoanswer(self, *a):
        return None

    def _llm_autoanswer(self, *a, **k):
        return None

    def ev(self, name):
        return [d for e, d in self.events if e == name]

    def cl(self):
        return self.md.get("clarifications") or []


@pytest.fixture
def wired(monkeypatch, repo):
    """Stub with the reader pointed at the fixture mirror, freshness ok."""
    s = Stub(mirror="git@example.invalid:x/app.git")
    monkeypatch.setattr(rc, "mirror_dir", lambda base, pid: repo)
    monkeypatch.setattr(rc, "ensure_mirror", lambda url, d: (True, False))
    return s


# --- 1: auto-answer from the FULL mirror, summary knowingly incomplete -------

def test_1_autoanswer_reads_mirror_not_summary(wired, repo):
    summary, _ = rc._assemble([rc._section_manifests(repo),
                               rc._section_tree(repo)], 150)   # summary ⊂ mirror
    assert "app/src/main/java" not in summary                  # knowingly cut
    added = wired._create_clarifications(
        "t1", [{"field": "EXISTING_PROJECT_STRUCTURE",
                "question": "какая структура пакетов и модулей проекта?"}], "planner")
    assert added == []                                          # no pause
    entry = wired.cl()[0]
    assert entry["status"] == "answered"
    assert entry["answer_source"] == "repo-context"
    assert "app/src/main/java" in entry["answer"]              # fact absent from summary
    assert wired.ev("clarification_autoanswered")
    assert "source=repo-context" in wired.ev("clarification_autoanswered")[0]


# --- 2/3: sensitive categories always reach the human -------------------------

def test_2_key_outside_repo_goes_to_human(wired):
    added = wired._create_clarifications(
        "t2", [{"field": "API_KEY", "question": "какой ключ использовать?"}], "planner")
    assert len(added) == 1 and added[0]["status"] == "pending"


def test_3_sensitive_category_in_repo_still_human(wired):
    # endpoint present in application.yml — category outranks presence: the
    # field is not in the allowlist, the repo branch never fires for it.
    assert rc.classify("EXTERNAL_ENDPOINT", "какой эндпоинт указан в application.yml?") == "offlist"
    added = wired._create_clarifications(
        "t3", [{"field": "EXTERNAL_ENDPOINT",
                "question": "какой эндпоинт указан в application.yml?"}], "planner")
    assert added[0]["status"] == "pending"


# --- 4 / 4-бис: completeness of the reader ------------------------------------

def test_4_answer_in_mirror_cut_from_summary(repo):
    small, trunc = rc._assemble([rc._section_manifests(repo),
                                 rc._section_tree(repo)], 150)
    assert trunc and "app/src/main/java" not in small
    text, t2 = rc.read_field(repo, "EXISTING_PROJECT_STRUCTURE")
    assert not t2 and "app/src/main/java" in text   # reader reads the mirror


def test_4bis_over_limit_marks_truncated(repo):
    text, truncated = rc.read_field(repo, "EXISTING_PROJECT_STRUCTURE", limit=200)
    assert truncated is True
    assert "[truncated]" in text
    # cut priority: manifests first — the dependency section survives the cut
    assert "coil" in text


# --- 5 / 5-бис / 5-тер: the boundary in both directions -----------------------

def test_5_structural_sounding_business_field_offlist(wired):
    added = wired._create_clarifications(
        "t5", [{"field": "BUSINESS_RULES",
                "question": "какая структура бизнес-правил вёрстки?"}], "planner")
    assert added[0]["status"] == "pending"
    assert wired.ev("clarification_offlist_structural")


def test_5bis_business_text_in_allowlist_field_template_miss(wired, monkeypatch):
    # even if a legacy host COULD answer, the boundary's template_miss wins:
    # the boundary says human, legacy hosts must not paper over it
    monkeypatch.setattr(wired, "_autoanswer", lambda f: ("не должно быть использовано", False))
    added = wired._create_clarifications(
        "t5b", [{"field": "ENTRY_POINTS",
                 "question": "что считать дубликатом записи?"}], "planner")
    assert added[0]["status"] == "pending"
    assert wired.ev("clarification_template_miss")


def test_5ter_mixed_question_stoplist(wired):
    added = wired._create_clarifications(
        "t5t", [{"field": "EXISTING_PROJECT_STRUCTURE",
                 "question": "какая структура пакетов и где API-ключ?"}], "planner")
    assert added[0]["status"] == "pending"
    assert wired.ev("clarification_stoplist")


# --- 6 / 6-бис: every failure mode ends at the human, named --------------------

def test_6_no_mirror_and_pull_failed(monkeypatch, repo):
    s = Stub(mirror=None)
    monkeypatch.setattr(rc, "mirror_dir", lambda b, p: repo)
    s._create_clarifications("t6", [{"field": "DEPENDENCIES",
                                     "question": "какие зависимости проекта?"}], "planner")
    assert s.cl()[0]["status"] == "pending"
    assert "no_mirror" in s.ev("repo_context_unavailable")[0]

    s2 = Stub(mirror="git@example.invalid:x/app.git")
    monkeypatch.setattr(rc, "mirror_dir", lambda b, p: repo)
    monkeypatch.setattr(rc, "ensure_mirror", lambda u, d: (False, False))
    s2._create_clarifications("t6b", [{"field": "DEPENDENCIES",
                                       "question": "какие зависимости?"}], "planner")
    assert s2.cl()[0]["status"] == "pending"
    assert "pull_failed" in s2.ev("repo_context_unavailable")[0]


def test_6bis_reader_empty_and_failed(wired, tmp_path, monkeypatch):
    empty = tmp_path / "empty"
    empty.mkdir()
    monkeypatch.setattr(rc, "mirror_dir", lambda b, p: str(empty))
    wired._create_clarifications("t6c", [{"field": "DEPENDENCIES",
                                          "question": "какие зависимости?"}], "planner")
    assert wired.cl()[-1]["status"] == "pending"
    assert wired.ev("repo_reader_empty")

    def boom(*a, **k):
        raise rc.ReaderFailed("disk gone")
    s2 = Stub(mirror="git@example.invalid:x/app.git")
    monkeypatch.setattr(rc, "mirror_dir", lambda b, p: str(empty))
    monkeypatch.setattr(rc, "read_field", boom)
    s2._create_clarifications("t6d", [{"field": "DEPENDENCIES",
                                       "question": "какие зависимости?"}], "planner")
    assert s2.ev("repo_reader_failed")
    assert s2.cl()[-1]["status"] == "pending"


# --- 7: cache axes (sha key, TTL freshness) + reader freshness ----------------

def test_7_cache_positive_and_ttl_negative(wired, monkeypatch):
    calls = {"pull": 0, "build": 0}
    monkeypatch.setattr(rc, "ensure_mirror",
                        lambda u, d: (calls.__setitem__("pull", calls["pull"] + 1) or (True, False)))
    monkeypatch.setattr(rc, "_head_sha", lambda d: "SHA-A")
    monkeypatch.setattr(rc, "build_summary",
                        lambda d: (calls.__setitem__("build", calls["build"] + 1) or "TREE-DATA"))
    block = wired._product_tree_block("t7", {"product_id": 7})
    assert "PRODUCT TREE" in block and "TREE-DATA" in block
    assert calls == {"pull": 1, "build": 1}
    # positive: same sha, TTL alive → no re-pull, no rebuild
    block = wired._product_tree_block("t7", {"product_id": 7})
    assert "TREE-DATA" in block
    assert calls == {"pull": 1, "build": 1}
    # negative (achievable form): TTL expired → re-pull is CALLED before return
    wired.state["repo_tree:7"]["pulled_at"] = time.time() - rc.TREE_TTL_SEC - 1
    wired._product_tree_block("t7", {"product_id": 7})
    assert calls["pull"] == 2
    # pull without sha change → summary reused (build not called again)
    assert calls["build"] == 1


def test_7bis_reader_freshness_real_git(tmp_path):
    src = tmp_path / "src"
    src.mkdir()
    def git(cwd, *a):
        subprocess.run(["git"] + list(a), cwd=cwd, check=True,
                       capture_output=True, env={**os.environ,
                       "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t",
                       "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t"})
    git(src, "init", "-q", "-b", "main")
    (src / "a.txt").write_text("one")
    git(src, "add", "-A")
    git(src, "commit", "-q", "-m", "one")
    d = str(tmp_path / "clone")
    ok, stale = rc.ensure_mirror(str(src), d)
    assert (ok, stale) == (True, False)
    # remote moved → pull before read, fresh again
    (src / "b.txt").write_text("two")
    git(src, "add", "-A")
    git(src, "commit", "-q", "-m", "two")
    ok, stale = rc.ensure_mirror(str(src), d)
    assert (ok, stale) == (True, False)
    assert os.path.exists(os.path.join(d, "b.txt"))
    # remote unreachable → degraded local read with the stale flag, not a failure
    ok, stale = rc.ensure_mirror(str(tmp_path / "gone"), d)
    assert (ok, stale) == (True, True)


def test_stale_source_travels_with_the_answer(wired, monkeypatch):
    monkeypatch.setattr(rc, "ensure_mirror", lambda u, d: (True, True))
    wired._create_clarifications("t7c", [{"field": "DEPENDENCIES",
                                          "question": "какие зависимости?"}], "planner")
    entry = wired.cl()[0]
    assert entry["status"] == "answered"
    assert "stale_source" in entry["answer"]
    assert "stale_source" in entry.get("flags", [])


# --- 8: isolation — planner prompt carries it, coder never sees it ------------

def test_8_product_tree_only_in_planner_prompt():
    from it_lead_mcp_server.utils.llm_task_planner import LLMTaskPlanner
    captured = {}

    class FakeLLM:
        def generate(self, prompt, **kw):
            captured["p"] = prompt
            return "не json"

    p = LLMTaskPlanner(FakeLLM())
    p.plan_task_assignment("сделай фичу", {"llm_reason": "X"},
                           extra_context="## PRODUCT TREE\n- marker")
    assert "PRODUCT TREE" in captured["p"] and "marker" in captured["p"]
    # the coder service builds its own prompt; the section must not exist there
    coder_root = os.path.join(os.path.dirname(__file__), "..", "..", "mcp-std-coder")
    hits = []
    for root, dirs, files in os.walk(coder_root):
        dirs[:] = [x for x in dirs if x not in (".git", "__pycache__", "venv")]
        for fn in files:
            if fn.endswith(".py"):
                body = open(os.path.join(root, fn), encoding="utf-8",
                            errors="replace").read()
                if "PRODUCT TREE" in body or "product_tree" in body:
                    hits.append(fn)
    assert hits == []


# --- 9 / 9-бис: race arbitration ----------------------------------------------

def test_9_human_overrides_autoanswer_in_window():
    cl = [{"field": "F", "status": "answered", "answered_by": "repo-context",
           "answer": "авто", "answer_source": "repo-context"}]
    updated, overridden = apply_human_answers(cl, {"F": "человек"}, set(), set(),
                                              "human_operator")
    assert (updated, overridden) == (1, ["F"])
    assert cl[0]["answer"] == "человек"
    assert "answer_source" not in cl[0]


def test_9bis_human_first_host_silent():
    s = Stub(mirror="git@example.invalid:x/app.git")
    s.md["clarifications"] = [{"field": "DEPENDENCIES", "status": "answered",
                               "answer": "человек ответил первым",
                               "answered_by": "human_operator"}]
    added = s._create_clarifications(
        "t9", [{"field": "DEPENDENCIES", "question": "какие зависимости?"}], "planner")
    assert added == []                       # host did not touch the field
    assert s.cl()[0]["answer"] == "человек ответил первым"
    assert not s.ev("clarification_autoanswered")


def test_9ter_human_reanswer_of_human_answer_is_untouched():
    cl = [{"field": "F", "status": "answered", "answered_by": "human_operator",
           "answer": "первый человек"}]
    updated, overridden = apply_human_answers(cl, {"F": "второе"}, set(), set(),
                                              "human_operator")
    assert (updated, overridden) == (0, [])


# --- 10: replenishment process -------------------------------------------------

def _state_fns(store):
    return (lambda k: store.get(k)), (lambda k, v: store.__setitem__(k, v))


def test_10_candidate_after_second_repeat():
    store = {}
    get, setst = _state_fns(store)
    assert rc.note_candidate(get, setst, "SCREEN_LIST", "какие экраны есть?") is None
    assert rc.note_candidate(get, setst, "SCREEN_LIST", "какие экраны есть?") == "allowlist_candidate"


def test_10_sensitive_repeat_is_rejected_not_counted():
    store = {}
    get, setst = _state_fns(store)
    assert rc.note_candidate(get, setst, "API_URL", "какой endpoint?") is None
    assert rc.note_candidate(get, setst, "API_URL", "какой endpoint?") == "allowlist_rejection"


def test_10_allowlist_config_has_no_dead_fields():
    # a field without a template cannot exist: replenishment = field+regex+test
    assert set(rc.ALLOWLIST) == {"EXISTING_PROJECT_STRUCTURE", "DEPENDENCIES",
                                 "ENTRY_POINTS"}
    for field, pattern in rc.ALLOWLIST.items():
        assert isinstance(pattern, str) and pattern
        re.compile(pattern)
        assert rc.classify(field, pattern.split("|")[0]) in ("repo", "template_miss")
