"""Workspace AGENTS.md seeds follow image upgrades unless a project edited them."""

import hashlib
import os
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


def seed(paths, workspace, name="AGENTS.md"):
    return subprocess.run(
        [str(paths[HELPER]), f"./{name}"], cwd=workspace,
        capture_output=True, text=True, timeout=10,
    )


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


def test_t3_codex_probe_refreshes_an_outdated_seed(image, tmp_path):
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
    (home / "AGENTS.md").write_text(OLD_SEED)

    result = subprocess.run(
        [str(launcher), "app-server"], cwd=home, env={**os.environ, "HOME": str(home)},
        capture_output=True, text=True, timeout=10,
    )

    assert (result.returncode, result.stderr) == (0, "")
    assert (home / "AGENTS.md").read_text() == CURRENT


@pytest.mark.parametrize("wrapper,destination", [
    ("config/agents/codex", "./AGENTS.md"),
    ("config/agents/opencode", "./AGENTS.md"),
    ("config/agents/claude", "./CLAUDE.md"),
    ("config/agents/t3-provider-bin/codex", "./AGENTS.md"),
])
def test_every_seeding_wrapper_uses_the_refreshing_helper(wrapper, destination):
    text = repo_path(wrapper).read_text()
    assert f"{HELPER} {destination}" in text
    assert "cp /opt/AGENTS.md" not in text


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
