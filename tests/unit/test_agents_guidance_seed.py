"""Workspace AGENTS.md seeds follow image upgrades unless a project edited them."""

import hashlib
import os
import shutil
import subprocess
from types import SimpleNamespace

import pytest

from testlib import REPO_ROOT, load_source_module, repo_path

HELPER = "/opt/neurodesktop/seed_agents_guidance.sh"
PREVIOUS = "/opt/neurodesktop/agents_previous_seeds.sha256"
OLD_SEED = "Environment guidance revision: old\n"
CURRENT = "Environment guidance revision: current\n"


def digest(text):
    return hashlib.sha256(text.encode()).hexdigest()


@pytest.fixture
def image(tmp_path):
    """Image paths rewritten into *tmp_path*, with one earlier revision listed."""
    root = tmp_path / "image"
    root.mkdir()
    paths = {
        "/opt/AGENTS.md": root / "AGENTS.md",
        PREVIOUS: root / "previous.sha256",
        HELPER: root / "seed_agents_guidance.sh",
    }
    paths["/opt/AGENTS.md"].write_text(CURRENT)
    paths[PREVIOUS].write_text(f"# earlier revisions\n{digest(OLD_SEED)}\n")

    def install(source, target):
        text = repo_path(source).read_text()
        for original, replacement in paths.items():
            text = text.replace(original, str(replacement))
        target.write_text(text)
        target.chmod(0o755)
        return target

    install("config/agents/seed_agents_guidance.sh", paths[HELPER])
    return paths, install


def seed(paths, workspace, name="AGENTS.md", env=None):
    return subprocess.run(
        [str(paths[HELPER]), f"./{name}"], cwd=workspace, env=env,
        capture_output=True, text=True, timeout=10,
    )


def racing_env(tmp_path, tool, nth, when, target, action=":"):
    """Environment whose *tool* runs *action* around its *nth* call, like a racing user.

    *when* is "before" or "after" the real command, or "fail" to make that call
    fail without running it. Calls are counted in a file, and the stub records
    that the interference happened so a test can prove the window was reached.
    """
    stubs = tmp_path / "stubs"
    stubs.mkdir(exist_ok=True)
    real = shutil.which(tool)
    run_real = f'"{real}" "$@"\nstatus=$?\n'
    script = {
        "before": f"{action}\n{run_real}",
        "after": f"{run_real}{action}\n",
        "fail": "status=1\n",
    }[when]
    (stubs / tool).write_text(
        '#!/bin/sh\n'
        'calls=$(($(cat "$COUNT" 2>/dev/null || echo 0) + 1))\n'
        'echo "$calls" > "$COUNT"\n'
        f'if [ "$calls" -ne {nth} ]; then exec "{real}" "$@"; fi\n'
        ': > "$MARK"\n'
        f'{script}exit $status\n'
    )
    (stubs / tool).chmod(0o755)
    return {**os.environ, "PATH": f"{stubs}:{os.environ['PATH']}", "TARGET": str(target),
            "MARK": str(tmp_path / "interfered"), "COUNT": str(tmp_path / f"{tool}.calls")}


def entries(directory):
    return sorted(p.name for p in directory.iterdir())


# ln calls: 1 probes hard-link support, 2 publishes, 3 restores the old seed.
# sha256sum calls: 1 checks the destination, 2 the moved file, 3 it again
# after publication.
@pytest.mark.parametrize("tool,nth,when,initial,action,expected", [
    # Saved between the first check and the rename: restored as edited.
    ("sha256sum", 1, "after", OLD_SEED, 'echo mine >> "$TARGET"', OLD_SEED + "mine\n"),
    # Created after the destination was found absent: theirs is kept.
    ("ln", 2, "before", None, 'echo user > "$TARGET"', "user\n"),
    # Recreated after a verified seed was moved aside: theirs is kept.
    ("ln", 2, "before", OLD_SEED, '[ ! -e "$TARGET" ] && echo new > "$TARGET"', "new\n"),
    # Publication failed with nothing in place: the old seed is restored.
    ("ln", 2, "fail", OLD_SEED, ":", OLD_SEED),
])
def test_helper_never_overwrites_a_concurrent_change(image, tmp_path, tool, nth, when, initial, action, expected):
    paths, _ = image
    workspace = tmp_path / "project"
    workspace.mkdir()
    target = workspace / "AGENTS.md"
    if initial is not None:
        target.write_text(initial)

    result = seed(paths, workspace, env=racing_env(tmp_path, tool, nth, when, target, action))

    assert (result.returncode, result.stderr) == (0, "")
    assert (tmp_path / "interfered").exists()
    assert target.read_text() == expected
    assert entries(workspace) == ["AGENTS.md"]


def test_helper_keeps_a_late_write_to_the_old_file_recoverable(image, tmp_path):
    """An editor's open descriptor may write after the last check; keep that copy."""
    paths, _ = image
    workspace = tmp_path / "project"
    workspace.mkdir()
    target = workspace / "AGENTS.md"
    target.write_text(OLD_SEED)
    action = 'for f in "$TARGET".previous.*; do echo late >> "$f"; done'

    result = seed(paths, workspace, env=racing_env(tmp_path, "ln", 2, "after", target, action))

    assert result.returncode == 0
    assert target.read_text() == CURRENT
    recovery = [p for p in workspace.iterdir() if p.name.startswith("AGENTS.md.previous.")]
    assert [p.read_text() for p in recovery] == [OLD_SEED + "late\n"]
    assert len(entries(workspace)) == 2


def test_helper_never_publishes_into_a_directory_that_appears(image, tmp_path):
    paths, _ = image
    workspace = tmp_path / "project"
    workspace.mkdir()
    target = workspace / "AGENTS.md"
    target.write_text(OLD_SEED)

    result = seed(paths, workspace, env=racing_env(tmp_path, "ln", 2, "before", target, 'mkdir "$TARGET"'))

    assert result.returncode == 0
    assert target.is_dir() and list(target.iterdir()) == []
    assert entries(workspace) == ["AGENTS.md"]


@pytest.mark.parametrize("initial", [None, OLD_SEED])
def test_helper_does_nothing_without_hard_links(image, tmp_path, initial):
    """Without an exclusive publish, no seed or refresh is safe."""
    paths, _ = image
    workspace = tmp_path / "project"
    workspace.mkdir()
    target = workspace / "AGENTS.md"
    if initial is not None:
        target.write_text(initial)

    result = seed(paths, workspace, env=racing_env(tmp_path, "ln", 1, "fail", target))

    assert (result.returncode, result.stderr) == (0, "")
    assert entries(workspace) == ([] if initial is None else ["AGENTS.md"])
    if initial is not None:
        assert target.read_text() == OLD_SEED


def test_helper_restores_a_symlink_swapped_in_after_the_check(image, tmp_path):
    paths, _ = image
    workspace = tmp_path / "project"
    workspace.mkdir()
    target = workspace / "AGENTS.md"
    target.write_text(OLD_SEED)
    shared = tmp_path / "shared.md"
    shared.write_text(OLD_SEED)
    action = f'rm "$TARGET" && ln -s "{shared}" "$TARGET"'

    result = seed(paths, workspace, env=racing_env(tmp_path, "sha256sum", 1, "after", target, action))

    assert result.returncode == 0
    assert target.is_symlink() and os.readlink(target) == str(shared)
    assert shared.read_text() == OLD_SEED
    assert entries(workspace) == ["AGENTS.md"]


@pytest.mark.parametrize("existing,expected", [
    (None, CURRENT),
    (OLD_SEED, CURRENT),
    ("Project-specific guidance\n", "Project-specific guidance\n"),
    (OLD_SEED + "My extra rule.\n", OLD_SEED + "My extra rule.\n"),
])
def test_helper_seeds_and_refreshes_only_unedited_earlier_revisions(image, tmp_path, existing, expected):
    paths, _ = image
    workspace = tmp_path / "project"
    workspace.mkdir()
    if existing is not None:
        (workspace / "AGENTS.md").write_text(existing)

    result = seed(paths, workspace)

    assert (result.returncode, result.stdout, result.stderr) == (0, "", "")
    assert (workspace / "AGENTS.md").read_text() == expected
    assert sorted(p.name for p in workspace.iterdir()) == ["AGENTS.md"]


def test_helper_leaves_a_symlinked_seed_alone(image, tmp_path):
    paths, _ = image
    workspace = tmp_path / "project"
    workspace.mkdir()
    shared = tmp_path / "shared.md"
    shared.write_text(OLD_SEED)
    (workspace / "AGENTS.md").symlink_to(shared)

    assert seed(paths, workspace).returncode == 0
    assert (workspace / "AGENTS.md").is_symlink()
    assert shared.read_text() == OLD_SEED


def test_helper_never_fails_its_caller(image, tmp_path):
    paths, _ = image
    read_only = tmp_path / "read-only"
    read_only.mkdir()
    (read_only / "AGENTS.md").write_text(OLD_SEED)
    read_only.chmod(0o555)
    if os.access(read_only, os.W_OK):
        read_only.chmod(0o755)
        pytest.skip("directory permissions are not enforced for this user")
    try:
        result = seed(paths, read_only)
    finally:
        read_only.chmod(0o755)
    assert (result.returncode, result.stderr) == (0, "")
    assert (read_only / "AGENTS.md").read_text() == OLD_SEED

    paths["/opt/AGENTS.md"].unlink()
    empty = tmp_path / "empty"
    empty.mkdir()
    assert seed(paths, empty).returncode == 0
    assert not (empty / "AGENTS.md").exists()


@pytest.mark.parametrize("initial,expected", [(OLD_SEED, CURRENT), ("Project notes", "Project notes")])
def test_t3_codex_probe_refreshes_only_unedited_seeds(image, tmp_path, initial, expected):
    """T3's provider probe left today's stale ~/AGENTS.md; it must now heal it."""
    paths, install = image
    quiet = tmp_path / "quiet-codex"
    quiet.write_text("#!/bin/sh\nexit 0\n")
    quiet.chmod(0o755)
    paths.update({
        "/opt/neurodesktop/agent_shell_setup.sh": tmp_path / "absent.sh",
        "/opt/neurodesktop/t3-agent-exec": install("config/agents/t3-agent-exec", tmp_path / "selector"),
        "/usr/bin/codex": quiet,
    })
    launcher = install("config/agents/t3-provider-bin/codex", tmp_path / "codex")
    home = tmp_path / "home"
    home.mkdir()
    (home / "AGENTS.md").write_text(initial)

    result = subprocess.run(
        [str(launcher), "app-server"], cwd=home, env={**os.environ, "HOME": str(home)},
        capture_output=True, text=True, timeout=10,
    )

    assert (result.returncode, result.stderr) == (0, "")
    assert (home / "AGENTS.md").read_text() == expected


@pytest.mark.parametrize("wrapper,selector,destination", [
    ("config/agents/codex", "/opt/neurodesktop/codex-exec", "AGENTS.md"),
    ("config/agents/claude", "/opt/neurodesktop/claude-exec", "CLAUDE.md"),
])
@pytest.mark.parametrize("initial,expected", [(OLD_SEED, CURRENT), ("Project notes", "Project notes")])
def test_interactive_wrappers_refresh_only_unedited_seeds(
    image, tmp_path, wrapper, selector, destination, initial, expected,
):
    """The OpenCode wrapper's run is covered in test_coding_agents.py."""
    paths, install = image
    agent = tmp_path / "agent"
    agent.write_text("#!/bin/sh\nexit 0\n")
    agent.chmod(0o755)
    paths[selector] = agent
    launcher = install(wrapper, tmp_path / "wrapper")
    home, workspace = tmp_path / "home", tmp_path / "project"
    home.mkdir()
    workspace.mkdir()
    (workspace / destination).write_text(initial)
    env = {**os.environ, "HOME": str(home)}
    for name in ("BR_MCP_TOKEN", "CODEX_HOME"):
        env.pop(name, None)

    result = subprocess.run(
        [str(launcher), "--version"], cwd=workspace, env=env,
        capture_output=True, text=True, timeout=30,
    )

    assert result.returncode == 0, result.stdout + result.stderr
    assert (workspace / destination).read_text() == expected


def test_helper_and_digests_ship_in_image():
    dockerfile = repo_path("Dockerfile").read_text()
    for name, target in {
        "seed_agents_guidance.sh": HELPER,
        "agents_previous_seeds.sha256": PREVIOUS,
    }.items():
        assert f"source=config/agents/{name}," in dockerfile
        assert f"/tmp/agents/{name} {target}" in dockerfile


def listed_digests():
    return {
        line.strip()
        for line in repo_path("config/agents/agents_previous_seeds.sha256").read_text().splitlines()
        if line.strip() and not line.startswith("#")
    }


def test_current_guidance_is_never_listed_as_an_earlier_revision():
    current = hashlib.sha256(repo_path("config/agents/AGENTS.md").read_bytes()).hexdigest()
    assert current not in listed_digests()


def test_every_earlier_guidance_revision_is_listed():
    """Editing AGENTS.md must record the outgoing revision's digest."""
    def git(*args):
        return subprocess.run(
            ["git", "-C", str(REPO_ROOT), *args], capture_output=True, timeout=60,
        )

    shallow = git("rev-parse", "--is-shallow-repository")
    if shallow.returncode != 0 or shallow.stdout.strip() != b"false":
        if os.environ.get("GITHUB_ACTIONS"):
            pytest.fail("CI must check out full history (fetch-depth: 0) for this guard")
        pytest.skip("requires a complete git history")
    log = git("log", "--follow", "--name-only", "--format=%H", "--", "config/agents/AGENTS.md")
    assert log.returncode == 0, log.stderr
    lines = [line for line in log.stdout.decode().splitlines() if line]
    revisions = set()
    for commit, path in zip(lines[::2], lines[1::2], strict=True):
        blob = git("show", f"{commit}:{path}")
        if blob.returncode == 0 and blob.stdout:
            revisions.add(hashlib.sha256(blob.stdout).hexdigest())
    current = hashlib.sha256(repo_path("config/agents/AGENTS.md").read_bytes()).hexdigest()
    assert revisions - {current} <= listed_digests()


def test_jupyter_ai_chat_refreshes_only_an_unedited_earlier_seed(tmp_path, monkeypatch):
    # The checkout, not an older copy installed on the machine running the tests.
    source_file = repo_path("config/jupyter/jupyter_ai_workspace.py")
    workspace = load_source_module("jupyter_ai_workspace", source_file, source_file)
    source = tmp_path / "AGENTS-source.md"
    source.write_text(CURRENT)
    previous = tmp_path / "previous.sha256"
    previous.write_text(f"# earlier revisions\n{digest(OLD_SEED)}\n")
    monkeypatch.setattr(workspace, "AGENTS_SOURCE", source)
    monkeypatch.setattr(workspace, "PREVIOUS_SEEDS", previous)
    warnings = []
    context = SimpleNamespace(log=SimpleNamespace(warning=lambda *a, **k: warnings.append(a)))

    stale, edited = tmp_path / "stale", tmp_path / "edited"
    for directory, text in [(stale, OLD_SEED), (edited, OLD_SEED + "Mine.\n")]:
        directory.mkdir()
        (directory / "AGENTS.md").write_text(text)
        workspace.seed_agents_on_chat_save(
            os_path=str(directory / "new.chat"),
            model={"type": "file", "path": "new.chat"},
            contents_manager=context,
        )

    assert (stale / "AGENTS.md").read_text() == CURRENT
    assert (edited / "AGENTS.md").read_text() == OLD_SEED + "Mine.\n"
    assert sorted(p.name for p in stale.iterdir()) == ["AGENTS.md"]
    assert warnings == []


def _workspace_module(monkeypatch, tmp_path):
    source_file = repo_path("config/jupyter/jupyter_ai_workspace.py")
    workspace = load_source_module("jupyter_ai_workspace", source_file, source_file)
    source = tmp_path / "AGENTS-source.md"
    source.write_text(CURRENT)
    previous = tmp_path / "previous.sha256"
    previous.write_text(f"{digest(OLD_SEED)}\n")
    monkeypatch.setattr(workspace, "AGENTS_SOURCE", source)
    monkeypatch.setattr(workspace, "PREVIOUS_SEEDS", previous)
    return workspace


def _save_chat(workspace, directory):
    warnings = []
    workspace.seed_agents_on_chat_save(
        os_path=str(directory / "new.chat"),
        model={"type": "file", "path": "new.chat"},
        contents_manager=SimpleNamespace(
            log=SimpleNamespace(warning=lambda *a, **k: warnings.append(a))
        ),
    )
    return warnings


def _racing_links(monkeypatch, workspace, nth, when, action=lambda: None):
    """Patch os.link so its *nth* call runs *action* before/after, or fails.

    os.link calls: 1 probes hard-link support, 2 publishes, 3 restores.
    """
    real, calls = os.link, []

    def link(source, destination, *args, **kwargs):
        calls.append(destination)
        if len(calls) != nth:
            return real(source, destination, *args, **kwargs)
        if when == "fail":
            raise PermissionError("injected link failure")
        if when == "before":
            action()
        real(source, destination, *args, **kwargs)
        if when == "after":
            action()

    monkeypatch.setattr(workspace.os, "link", link)
    return calls


def test_jupyter_ai_refresh_restores_an_edit_made_before_the_move(tmp_path, monkeypatch):
    workspace = _workspace_module(monkeypatch, tmp_path)
    project = tmp_path / "project"
    project.mkdir()
    target = project / "AGENTS.md"
    target.write_text(OLD_SEED)
    real, calls = workspace._is_previous_seed, []

    def racing(path):
        result = real(path)
        calls.append(path)
        if len(calls) == 1:
            target.write_text(OLD_SEED + "mine\n")
        return result

    monkeypatch.setattr(workspace, "_is_previous_seed", racing)

    assert _save_chat(workspace, project) == []
    assert len(calls) == 2
    assert target.read_text() == OLD_SEED + "mine\n"
    assert entries(project) == ["AGENTS.md"]


@pytest.mark.parametrize("when,expected", [
    # Recreated after a verified seed was moved aside: theirs is kept.
    ("before", "new\n"),
    # Publication failed with nothing in place: the old seed is restored.
    ("fail", OLD_SEED),
])
def test_jupyter_ai_refresh_never_overwrites_or_drops_at_publication(tmp_path, monkeypatch, when, expected):
    workspace = _workspace_module(monkeypatch, tmp_path)
    project = tmp_path / "project"
    project.mkdir()
    target = project / "AGENTS.md"
    target.write_text(OLD_SEED)

    def recreate():
        assert not os.path.lexists(target)
        target.write_text("new\n")

    calls = _racing_links(monkeypatch, workspace, 2, when, recreate)

    assert _save_chat(workspace, project) == []
    assert len(calls) >= 2
    assert target.read_text() == expected
    assert entries(project) == ["AGENTS.md"]


def test_jupyter_ai_refresh_keeps_a_late_write_recoverable(tmp_path, monkeypatch):
    workspace = _workspace_module(monkeypatch, tmp_path)
    project = tmp_path / "project"
    project.mkdir()
    target = project / "AGENTS.md"
    target.write_text(OLD_SEED)

    def late_write():
        for aside in project.glob("AGENTS.md.previous.*"):
            with aside.open("a") as handle:
                handle.write("late\n")

    _racing_links(monkeypatch, workspace, 2, "after", late_write)

    assert _save_chat(workspace, project) == []
    assert target.read_text() == CURRENT
    recovery = list(project.glob("AGENTS.md.previous.*"))
    assert [p.read_text() for p in recovery] == [OLD_SEED + "late\n"]
    assert len(entries(project)) == 2


def test_jupyter_ai_refresh_does_nothing_without_hard_links(tmp_path, monkeypatch):
    workspace = _workspace_module(monkeypatch, tmp_path)
    project = tmp_path / "project"
    project.mkdir()
    (project / "AGENTS.md").write_text(OLD_SEED)
    _racing_links(monkeypatch, workspace, 1, "fail")

    assert _save_chat(workspace, project) == []
    assert (project / "AGENTS.md").read_text() == OLD_SEED
    assert entries(project) == ["AGENTS.md"]


def test_helper_leaves_a_foreign_probe_path_alone(image, tmp_path):
    """A failed link probe must not delete a file it did not create."""
    paths, _ = image
    workspace = tmp_path / "project"
    workspace.mkdir()
    target = workspace / "AGENTS.md"
    target.write_text(OLD_SEED)
    action = 'for f in "$TARGET".*; do echo foreign > "$f.link"; done'

    result = seed(paths, workspace, env=racing_env(tmp_path, "ln", 1, "before", target, action))

    assert result.returncode == 0
    foreign = [p for p in workspace.iterdir() if p.name.endswith(".link")]
    assert [p.read_text() for p in foreign] == ["foreign\n"]
    assert target.read_text() == OLD_SEED
