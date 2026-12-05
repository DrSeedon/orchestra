import subprocess
import sys
import time
from types import SimpleNamespace

import pytest

from app import mcp_skills as skills


DIRECTIVE = '!`git branch --show-current`'
TEXT = '---\nname: demo\ndescription: Demo skill\n---\n' + DIRECTIVE + '\n'
COMMAND = ("git", "branch", "--show-current")


@pytest.fixture
def trusted(tmp_path, monkeypatch):
    root = tmp_path / "pipeline"
    root.mkdir()
    path = root / "demo.md"
    path.write_text(TEXT)
    monkeypatch.setattr(skills, "_PIPELINE_SKILLS", root)
    monkeypatch.setattr(skills.Path, "home", lambda: tmp_path / "home")
    return root, path


def render(trusted, text, **kwargs):
    root, path = trusted
    return skills.render_trusted_skill_preloads(
        text, skill_path=path, trusted_roots=(root,), **kwargs)


def mock_run(monkeypatch):
    calls = []

    def run(*args, **kwargs):
        calls.append((args, kwargs))
        return "fresh"

    monkeypatch.setattr(skills, "_run_preload", run)
    return calls


def test_catalog_and_default_get_passive(trusted, monkeypatch, tmp_path):
    calls = mock_run(monkeypatch)
    assert skills.search(str(tmp_path)) == [
        {"name": "demo", "description": "Demo skill", "source": "pipeline"}
    ]
    assert skills.get(str(tmp_path), "demo").text == TEXT
    assert not calls
    assert skills.get(str(tmp_path), "demo", execute_preload=True).text == TEXT.replace(DIRECTIVE, "fresh")
    assert len(calls) == 1
    assert calls[0][1]["cwd"] == str(tmp_path)


@pytest.mark.parametrize("relative", [".claude/skills", ".agents/skills"])
@pytest.mark.parametrize("alias", [False, True])
def test_project_override_passive(trusted, monkeypatch, tmp_path, relative, alias):
    calls = mock_run(monkeypatch)
    project = tmp_path / "repo"
    path = project / relative / "demo" / "SKILL.md"
    path.parent.mkdir(parents=True)
    if alias:
        path.symlink_to(trusted[1])
    else:
        path.write_text(TEXT)
    assert skills.get(str(project), "demo", execute_preload=True).text == TEXT
    assert not calls


def test_symlink_escape_and_prefix_sibling(trusted, monkeypatch, tmp_path):
    calls = mock_run(monkeypatch)
    root, _ = trusted
    sibling = tmp_path / "pipeline-other"
    sibling.mkdir()
    other = sibling / "demo.md"
    other.write_text(TEXT)
    link = root / "escape.md"
    link.symlink_to(other)
    folder = root / "folder"
    folder.symlink_to(sibling, target_is_directory=True)
    for path in (other, link, folder / "demo.md", root):
        assert skills.render_trusted_skill_preloads(
            TEXT, skill_path=path, trusted_roots=(root,)) == TEXT
    assert not calls


def test_pipeline_alias_to_home_passive(trusted, monkeypatch, tmp_path):
    calls = mock_run(monkeypatch)
    root, path = trusted
    path.unlink()
    home = tmp_path / "home/.claude/skills/demo/SKILL.md"
    home.parent.mkdir(parents=True)
    home.write_text(TEXT)
    path.symlink_to(home)
    assert skills.get("", "demo", execute_preload=True).text == TEXT
    assert not calls


@pytest.mark.parametrize("body", [
    "```sh\n{d}\n```\n",
    "````md\n```sh\n{d}\n```\n{d}\n````\n",
    "~~~shell\n{d}\n~~~\n",
    "```\n{d}\n",
    "    ```\n{d}\n    ```\n",
    "> ```\n{d}\n> ```\n",
    "- ```\n{d}\n  ```\n",
    "```\n    ```\n{d}\n```\n",
    "prefix {d}\n",
    "``{d}``\n",
    "inline ``\n{d}\nend``\n",
    "inline ``\n~~~\n{d}\n~~~\n{d}\nend``\n",
    "unmatched `\n```\ninside `\n{d}\n```\n",
    "   ```\n      ```\n{d}\n```\n",
    "    {d}\n",
    "\t{d}\n",
    "---\n{d}\n---\n",
])
def test_inert_markdown(trusted, monkeypatch, body):
    calls = mock_run(monkeypatch)
    text = body.format(d=DIRECTIVE)
    assert render(trusted, text) == text
    assert not calls


def test_directives_after_balanced_fences(trusted, monkeypatch):
    calls = mock_run(monkeypatch)
    passive = "````md\n```\n" + DIRECTIVE + "\n```\n````\n~~~\n" + DIRECTIVE + "\n~~~\n"
    assert render(trusted, passive + DIRECTIVE + "\r\n") == passive + "fresh\r\n"
    assert len(calls) == 1


@pytest.mark.parametrize("command", [
    "ls",
    "git branch --show-current; rm -rf /",
    "git branch --show-current | cat",
    "git branch --show-current && true",
    "git branch --show-current > file",
    "git branch --show-current $(id)",
    "git -C ../other branch --show-current",
    "python3 scripts/check_instruction_contract.py",
    "git status --short",
])
def test_allowlist_rejects_before_any_execution(trusted, monkeypatch, command):
    calls = mock_run(monkeypatch)
    with pytest.raises(skills.SkillPreloadError, match="not allowlisted"):
        render(trusted, DIRECTIVE + "\n!`" + command + "`\n")
    assert not calls


def use_script(monkeypatch, script):
    monkeypatch.setitem(skills._PRELOAD_COMMANDS, COMMAND, (sys.executable, "-c", script))


def test_exit_suppression(trusted, monkeypatch):
    use_script(monkeypatch, "print('partial'); raise SystemExit(7)")
    with pytest.raises(skills.SkillPreloadError, match="exit 7"):
        render(trusted, DIRECTIVE)
    assert render(trusted, DIRECTIVE + " || true") == "partial"
    assert render(trusted, "!`git branch --show-current || true`") == "partial"
    use_script(monkeypatch, "raise SystemExit(7)")
    assert render(trusted, DIRECTIVE + " || true") == ""


def test_timeout_not_suppressed(trusted, monkeypatch):
    use_script(monkeypatch, "import time; time.sleep(30)")
    started = time.monotonic()
    with pytest.raises(skills.SkillPreloadError, match="timed out"):
        render(trusted, DIRECTIVE + " || true", timeout=0.1)
    assert time.monotonic() - started < 3


def test_byte_cap_and_masking(trusted, monkeypatch):
    monkeypatch.setattr(skills, "import_module", lambda *a: SimpleNamespace(
        mask_secrets=lambda text: text.replace("secret", "MASK")))
    use_script(monkeypatch, "import sys; sys.stdout.buffer.write(('secreté\\n'*10000).encode())")
    result = render(trusted, DIRECTIVE, stdout_cap=20)
    prefix, marker = result.rsplit("\n", 1)
    assert prefix == "MASKé\nMASKé"
    assert len(prefix.encode()) <= 20
    assert marker == "[skill preload stdout truncated]"


def test_real_git_command_fresh_output(trusted, tmp_path, monkeypatch):
    repo = tmp_path / "repo"
    repo.mkdir()
    git = "/usr/bin/git"
    subprocess.run([git, "init", "-q", "-b", "first"], cwd=repo, check=True,
                   env=skills._PRELOAD_ENV)
    # Inherited Git environment must not redirect the probe out of the scope.
    monkeypatch.setenv("GIT_DIR", str(tmp_path / "missing"))
    assert render(trusted, DIRECTIVE, cwd=repo) == "first"
    subprocess.run([git, "symbolic-ref", "HEAD", "refs/heads/second"], cwd=repo,
                   check=True, env=skills._PRELOAD_ENV)
    assert render(trusted, DIRECTIVE, cwd=repo) == "second"

def test_truncation_drops_partial_line(trusted, monkeypatch):
    use_script(monkeypatch, "print('a' * 10000)")
    assert render(trusted, DIRECTIVE, stdout_cap=3) == "[skill preload stdout truncated]"

def test_list_fence_then_directive(trusted, monkeypatch):
    calls = mock_run(monkeypatch)
    passive = "- ```md\n  " + DIRECTIVE + "\n  ```\n"
    assert render(trusted, passive + DIRECTIVE) == passive + "fresh"
    assert len(calls) == 1


def test_timeout_after_stdout_closed(trusted, monkeypatch):
    use_script(monkeypatch, "import os,time; os.close(1); time.sleep(30)")
    with pytest.raises(skills.SkillPreloadError, match="timed out"):
        render(trusted, DIRECTIVE + " || true", timeout=0.1)


def test_no_recursive_output(trusted, monkeypatch):
    use_script(monkeypatch, f"print({DIRECTIVE!r})")
    assert render(trusted, DIRECTIVE) == DIRECTIVE


def test_real_rev_parse_fresh_head(trusted, tmp_path):
    repo = tmp_path / "head-repo"
    repo.mkdir()
    env = {**skills._PRELOAD_ENV, "GIT_AUTHOR_NAME": "Test", "GIT_AUTHOR_EMAIL": "test@example.invalid",
           "GIT_COMMITTER_NAME": "Test", "GIT_COMMITTER_EMAIL": "test@example.invalid"}

    def git(*args, input=None):
        return subprocess.run(("/usr/bin/git", *args), cwd=repo, env=env,
                              input=input, text=True, capture_output=True, check=True).stdout.strip()

    git("init", "-q", "-b", "first")
    tree = git("mktree", input="")
    directive = '!`git rev-parse --short HEAD`'
    # Construct commits only in the disposable test repository, never the
    # worker checkout. The plumbing command does not use commit hooks.
    first = git("commit-tree", tree, input="first\n")
    second = git("commit-tree", tree, "-p", first, input="second\n")
    git("update-ref", "HEAD", first)
    result = render(trusted, directive, cwd=repo)
    assert result and first.startswith(result)
    git("update-ref", "HEAD", second)
    updated = render(trusted, directive, cwd=repo)
    assert updated and second.startswith(updated) and updated != result
