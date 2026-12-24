"""check_changed.py picks checks from the changed files, in real temporary git repositories."""

import subprocess
import sys
import tomllib
from pathlib import Path

import check_changed as cc
import pytest

SCRIPT = Path(cc.__file__)
CONFIG = """
base = "main"
test_roots = ["tests"]
source_roots = ["src"]
docs = ["README.md", "docs/**/*.md"]
docs_tests = ["tests/test_docs.py"]
not_doc_readers = ["tests/test_rates.py"]
pytest_args = ["-p", "no:cacheprovider"]
[[steps]]
name = "always"
run = ["{python}", "-c", "print('ran always')"]
[[steps]]
name = "code step"
run = ["{python}", "-c", "import sys; open('step.log', 'w').write(' '.join(sys.argv[1:]))"]
code_only = true
changed = "**/*.py"
[[areas]]
paths = ["web/**"]
tests = ["tests/test_w*.py"]
run = [["{python}", "-c", "open('area.log', 'w').write('x')"]]
"""
FILES = {
    "README.md": "a\n",
    "notes.md": "a\n",
    ".gitignore": "*.log\n__pycache__/\n",
    "src/app/__init__.py": "",
    "src/app/core.py": "A = 1\n",
    "src/app/unused.py": "A = 1\n",
    "src/app/deep.py": "A = 1\n",
    "src/app/middle.py": "# See docs/why.md\nfrom app.deep import A\nPAGE = 'page.html'\n",
    "src/app/page.html": "a\n",
    "src/app/rates.csv": "1\n",
    "src/app/big_rates.csv": "1\n",
    "web/page.js": "a\n",
    "tests/__init__.py": "",
    "tests/helper.py": "H = 1\n",
    "tests/test_core.py": "def test_a() -> None:\n    from app.core import A\n    assert A\n",
    "tests/test_package.py": "from app import core\n",
    "tests/test_plain.py": "import app.core\n",
    "tests/test_helper.py": "from .helper import H\n",
    "tests/test_rates.py": "NAME = 'rates.csv'\nMADE_UP = 'README.md, pyproject.toml'\n",
    "tests/test_guide.py": "NAME = 'docs/guide.md'\n",
    "tests/test_docs.py": "",
    "tests/test_web.py": "",
    "tests/test_other.py": "",
    "tests/test_middle.py": "import app.middle\n",
}
CORE_TESTS = {"tests/test_core.py", "tests/test_package.py", "tests/test_plain.py"}


class Repo:
    def __init__(self, root: Path) -> None:
        self.root = root
        self.git("init", "-q", "-b", "main")
        self.write({**FILES, cc.MAP: CONFIG})
        self.commit()
        self.git("checkout", "-q", "-b", "work")

    def git(self, *args: str) -> None:
        user = ["-c", "user.name=t", "-c", "user.email=t@example.com"]
        subprocess.run(["git", *user, *args], cwd=self.root, check=True, capture_output=True)

    def write(self, files: dict[str, str]) -> None:
        for name, text in files.items():
            path = self.root / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text)

    def commit(self) -> None:
        self.git("add", "-A")
        self.git("commit", "-q", "-m", "change")

    def head(self) -> str:
        command = ["git", "rev-parse", "HEAD"]
        done = subprocess.run(command, cwd=self.root, capture_output=True, text=True, check=True)
        return done.stdout.strip()

    def plan(self, config: str = CONFIG, since: str = "") -> cc.Plan:
        loaded = {"python_dir": ".", "code": True, **tomllib.loads(config)}
        return cc.make_plan(self.root, loaded, since)

    def run(self, *args: str) -> subprocess.CompletedProcess[str]:
        command = [sys.executable, str(SCRIPT), *args]
        return subprocess.run(command, cwd=self.root, capture_output=True, text=True)


@pytest.fixture
def repo(tmp_path: Path) -> Repo:
    return Repo(tmp_path)


def test_a_listed_doc_runs_the_docs_tests_only(repo: Repo) -> None:
    repo.write({"README.md": "b\n", "docs/deep/er/x.md": "b\n"})
    repo.commit()
    plan = repo.plan()
    assert (plan.full, plan.docs_only, plan.tests) == (None, True, {"tests/test_docs.py"})


def test_a_doc_adds_only_the_tests_that_read_it_by_name(repo: Repo) -> None:
    repo.write({"docs/guide.md": "b\n", "docs/why.md": "b\n", "README.md": "b\n"})
    repo.commit()
    assert repo.plan().tests == {"tests/test_docs.py", "tests/test_guide.py"}


@pytest.mark.parametrize(
    ("path", "tests"),
    [
        ("src/app/core.py", CORE_TESTS),
        ("src/app/rates.csv", {"tests/test_rates.py"}),
        ("tests/helper.py", {"tests/test_helper.py"}),
        ("src/app/deep.py", {"tests/test_middle.py"}),
        ("src/app/page.html", {"tests/test_middle.py"}),
        ("tests/test_other.py", {"tests/test_other.py"}),
        ("tests/test_new.py", {"tests/test_new.py"}),
        ("web/page.js", {"tests/test_web.py"}),
    ],
)
def test_a_change_picks_the_tests_that_use_it(repo: Repo, path: str, tests: set[str]) -> None:
    repo.write({path: "B = 2\n"})
    repo.commit()
    plan = repo.plan()
    assert (plan.full, plan.docs_only, plan.tests) == (None, False, tests)


@pytest.mark.parametrize(
    "path",
    [
        "notes.md",
        "src/app/unused.py",
        "src/app/big_rates.csv",
        "data.bin",
        "tests/conftest.py",
        "backend/Makefile",
        "uv.lock",
        "pyproject.toml",
        "web/package.json",
        "web/package-lock.json",
        "scripts/check_changed.py",
        "scripts/check_map.toml",
        ".githooks/pre-commit",
        ".github/workflows/ci.yml",
    ],
)
def test_an_unknown_or_risky_file_runs_the_full_check(repo: Repo, path: str) -> None:
    repo.write({path: "x\n", "src/app/core.py": "A = 2\n"})
    repo.commit()
    assert path in (repo.plan().full or "")


def test_a_map_that_names_no_real_test_runs_the_full_check(repo: Repo) -> None:
    repo.git("rm", "-q", "tests/test_web.py")
    repo.git("commit", "-q", "-m", "gone")
    repo.write({"web/page.js": "b\n"})
    assert "tests/test_w*.py, which matches no test" in (repo.plan().full or "")


def test_code_false_sends_code_to_the_full_check_but_not_docs(repo: Repo) -> None:
    config = "code = false\n" + CONFIG
    repo.write({"README.md": "b\n"})
    assert repo.plan(config).full is None
    repo.write({"src/app/core.py": "A = 2\n"})
    assert "src/app/core.py" in (repo.plan(config).full or "")


def test_deleted_and_moved_files(repo: Repo) -> None:
    repo.git("rm", "-q", "tests/test_other.py")
    plan = repo.plan()
    assert (plan.full, plan.tests) == (None, set())
    (repo.root / "docs").mkdir()
    repo.git("mv", "src/app/unused.py", "docs/unused.md")
    assert "src/app/unused.py" in (repo.plan().full or "")


def test_an_edit_undone_in_the_work_tree_still_counts(repo: Repo) -> None:
    repo.write({"src/app/unused.py": "A = 2\n"})
    repo.commit()
    repo.write({"src/app/unused.py": "A = 1\n"})
    assert "src/app/unused.py" in (repo.plan().full or "")


def test_a_test_that_cannot_be_parsed_runs_the_full_check(repo: Repo) -> None:
    repo.write({"tests/test_other.py": "def (\n", "src/app/core.py": "A = 2\n"})
    assert "cannot be parsed" in (repo.plan().full or "")


def test_a_ticket_is_judged_since_the_commit_that_passed(repo: Repo) -> None:
    repo.write({"src/app/unused.py": "A = 2\n"})
    repo.commit()
    passed = repo.head()
    repo.write({"tests/test_other.py": "A = 2\n"})
    repo.commit()
    assert repo.plan().full is not None
    assert repo.plan(since=passed).tests == {"tests/test_other.py"}


def test_the_checks_do_not_inherit_the_commit(repo: Repo, monkeypatch: pytest.MonkeyPatch) -> None:
    check = f"import os\n\n\ndef test_a() -> None:\n    assert {cc.SINCE!r} not in os.environ\n"
    monkeypatch.setenv(cc.SINCE, repo.head())
    repo.write({"tests/test_other.py": check})
    repo.commit()
    done = repo.run()
    assert done.returncode == 0, done.stdout


def test_a_pass_from_before_the_fork_point_is_not_used(repo: Repo) -> None:
    first = repo.head()
    repo.git("checkout", "-q", "main")
    repo.write({"src/app/unused.py": "A = 2\n"})
    repo.commit()
    repo.git("checkout", "-q", "-B", "work")
    repo.write({"README.md": "b\n"})
    repo.commit()
    assert repo.plan(since=first).docs_only


def test_after_merging_the_base_branch_its_undone_changes_count(repo: Repo) -> None:
    repo.write({"README.md": "b\n"})
    repo.commit()
    passed = repo.head()
    repo.git("checkout", "-q", "main")
    repo.write({"src/app/core.py": "A = 2\n"})
    repo.commit()
    repo.git("checkout", "-q", "work")
    repo.git("merge", "-q", "--no-commit", "main")
    repo.git("checkout", passed, "--", "src/app/core.py")
    repo.commit()
    assert repo.plan(since=passed).tests >= CORE_TESTS


def test_a_commit_outside_the_branch_is_refused(repo: Repo) -> None:
    repo.write({"README.md": "b\n"})
    repo.commit()
    elsewhere = repo.head()
    repo.git("checkout", "-q", "main")
    for since in (elsewhere, "main"):
        with pytest.raises(cc.BadMap):
            repo.plan(since=since)


def test_no_change_and_no_base_run_the_full_check(repo: Repo) -> None:
    assert "no file differs" in (repo.plan().full or "")
    repo.git("branch", "-q", "-D", "main")
    assert "to compare with" in (repo.plan().full or "")


def test_a_stale_base_copy_does_not_hide_a_revert(repo: Repo) -> None:
    repo.write({"src/app/unused.py": "A = 2\n"})
    repo.commit()
    repo.git("update-ref", "refs/remotes/origin/main", "HEAD")
    repo.write({"src/app/unused.py": "A = 1\n"})
    repo.commit()
    assert "src/app/unused.py" in (repo.plan().full or "")


def test_the_command_runs_steps_areas_and_tests(repo: Repo) -> None:
    core = "def test_a() -> None:\n    assert True\n"
    repo.write({"web/page.js": "b\n", "tests/test_other.py": core, "tests/test_web.py": core})
    repo.commit()
    done = repo.run()
    assert done.returncode == 0, done.stdout + done.stderr
    assert "passed at level code" in done.stdout
    assert (repo.root / "area.log").exists()
    assert "tests/test_other.py" in (repo.root / "step.log").read_text()


def test_a_failing_test_fails_the_command(repo: Repo) -> None:
    repo.write({"tests/test_other.py": "def test_a() -> None:\n    assert False\n"})
    repo.commit()
    done = repo.run()
    assert done.returncode == 1
    assert "FAILED at picked tests" in done.stdout


def test_a_failing_or_missing_step_stops_the_run(tmp_path: Path) -> None:
    for command, text in ((["false"], "exit 1"), (["no-such-program"], "cannot start")):
        steps = [("first", command, tmp_path), ("second", ["touch", "second"], tmp_path)]
        done = cc.run(steps)
        assert done == 1, text
        assert not (tmp_path / "second").exists()


def test_the_full_check_is_make_check(repo: Repo) -> None:
    repo.write({"Makefile": "check:\n\t@echo full ran; exit 7\n"})
    done = repo.run()
    assert "level full, because of: Makefile" in done.stdout
    assert "full ran" in done.stdout
    assert done.returncode != 0


def test_explain_runs_nothing(repo: Repo) -> None:
    repo.write({"src/app/core.py": "A = 2\n"})
    done = repo.run("--explain")
    assert done.returncode == 0
    assert set(done.stdout.splitlines()[1:]) == {f"test: {name}" for name in CORE_TESTS}
    assert not (repo.root / "step.log").exists()


def test_untracked_files_and_unknown_options_are_refused(repo: Repo) -> None:
    repo.write({"tests/test_new.py": "\n"})
    done = repo.run()
    assert (done.returncode, "tests/test_new.py" in done.stdout) == (2, True)
    assert repo.run("--level=docs").returncode == 2


@pytest.mark.parametrize(
    "line", ["extra = 1\n", 'docs = "README.md"\n', "docs = [1]\n", "code = 1\n", "base ="]
)
def test_a_bad_map_is_refused(repo: Repo, line: str) -> None:
    config = line if line.startswith("base") else line + 'base = "main"\n[[steps]]\nname = "a"\n'
    repo.write({cc.MAP: config})
    done = repo.run()
    assert done.returncode == 2
    assert "check-changed: refused:" in done.stdout


def test_an_area_without_checks_is_refused(repo: Repo) -> None:
    repo.write({cc.MAP: CONFIG + '[[areas]]\npaths = ["other/**"]\n'})
    done = repo.run()
    assert (done.returncode, "needs tests or run" in done.stdout) == (2, True)


def test_this_repos_own_map_is_valid() -> None:
    assert cc.load_map(SCRIPT.parent.parent)["base"]


@pytest.mark.parametrize(
    ("path", "pattern", "expected"),
    [
        ("a.py", "*.py", True),
        ("a/b.py", "*.py", False),
        ("a.py", "**/*.py", True),
        ("a/b/c.py", "a/**/*.py", True),
        ("a/b/c.py", "a/**", True),
        ("ab/c.py", "a/**", False),
        ("axpy", "a.py", False),
    ],
)
def test_glob_rules(path: str, pattern: str, expected: bool) -> None:
    assert cc.matches(path, [pattern]) is expected
