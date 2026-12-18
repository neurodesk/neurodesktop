import json
from pathlib import Path
import sys
from types import SimpleNamespace

import pytest

from testlib import repo_path


sys.path.insert(0, str(repo_path("extensions/t3-code-server")))


@pytest.fixture
def prepare():
    from neurodesk_t3_code import provider_settings

    return provider_settings.prepare_startup_settings


@pytest.fixture
def profile(tmp_path):
    policy = SimpleNamespace(base_dir=tmp_path / ".t3", provider_bin=tmp_path / "providers")
    return policy, policy.base_dir / "userdata/settings.json"


def test_fresh_preparation_seeds_providers_and_stays_private(prepare, profile):
    policy, path = profile
    prepare(policy)

    assert json.loads(path.read_text()) == {
        "defaultRuntimeMode": "auto-accept-edits",
        "providerInstances": {
            "codex": {"driver": "codex", "config": {
                "binaryPath": str(policy.provider_bin / "codex"), "setupMode": "existing",
            }},
            "antigravity": {"driver": "antigravity", "enabled": True, "config": {}},
            "claudeAgent": {"driver": "claudeAgent",
                            "config": {"binaryPath": str(policy.provider_bin / "claude")}},
            "opencode": {"driver": "opencode", "enabled": True,
                         "config": {"binaryPath": str(policy.provider_bin / "opencode")}},
        },
    }
    assert path.stat().st_mode & 0o777 == 0o600
    assert path.parent.stat().st_mode & 0o777 == 0o700
    assert list(path.parent.iterdir()) == [path]


@pytest.mark.parametrize("envelope", [{}, {"enabled": True}])
def test_migrates_bundled_codex_instance_in_place(prepare, profile, envelope):
    policy, path = profile
    path.parent.mkdir(parents=True)
    old_config = {"binaryPath": str(policy.provider_bin / "codex")}
    original = {"driver": "codex", "config": old_config, **envelope}
    second = {"driver": "codex", "config": {"binaryPath": "/custom/codex"}}
    path.write_text(json.dumps({"providerInstances": {"codex": original, "work": second}}))

    prepare(policy)

    instances = json.loads(path.read_text())["providerInstances"]
    assert instances["codex"] == {
        **original, "config": {**old_config, "setupMode": "existing"},
    }
    assert instances["work"] == second


@pytest.mark.parametrize("mode", [None, "full-access", "approval-required", "auto"])
def test_seeds_compatible_permissions_once_for_an_existing_bundled_profile(prepare, profile, mode):
    policy, path = profile
    path.parent.mkdir(parents=True)
    original = {"providerInstances": {"codex": {"driver": "codex", "enabled": True, "config": {
        "binaryPath": str(policy.provider_bin / "codex"), "setupMode": "existing",
    }}}}
    if mode:
        original["defaultRuntimeMode"] = mode
    path.write_text(json.dumps(original))
    prepare(policy)
    saved = json.loads(path.read_text())
    assert saved.pop("defaultRuntimeMode") == (mode or "auto-accept-edits")
    # Resetting to T3's own default drops this key on disk.
    path.write_text(json.dumps(saved))
    prepare(policy)
    assert json.loads(path.read_text()) == saved


@pytest.mark.parametrize("instance_id, envelope, extra_config", [
    ("codex", {}, {"setupMode": "managed"}),
    ("codex", {}, {"homePath": "/custom/home"}),
    ("codex", {}, {"binaryPath": "/custom/codex"}),
    ("codex", {"enabled": False}, {}),
    ("work", {}, {}),
])
def test_keeps_configured_codex_instances(prepare, profile, instance_id, envelope, extra_config):
    policy, path = profile
    path.parent.mkdir(parents=True)
    original = {"driver": "codex", "config": {
        "binaryPath": str(policy.provider_bin / "codex"), **extra_config,
    }, **envelope}
    path.write_text(json.dumps({"providerInstances": {instance_id: original}}))

    prepare(policy)

    instances = json.loads(path.read_text())["providerInstances"]
    assert {key: value for key, value in instances.items() if value["driver"] == "codex"} == {
        instance_id: original,
    }
    assert "defaultRuntimeMode" not in json.loads(path.read_text())


@pytest.mark.parametrize("provider_fields", [
    {"providers": []},
    {"providers": None},
    {"providerInstances": []},
    {"providerInstances": {"broken": None}},
])
def test_unreadable_provider_fields_leave_the_profile_untouched(prepare, profile, provider_fields):
    policy, path = profile
    path.parent.mkdir(parents=True)
    original = {**provider_fields, "theme": "user", "enableProviderUpdateChecks": True}
    path.write_text(json.dumps(original))
    prepare(policy)

    assert json.loads(path.read_text()) == original
    assert list(path.parent.iterdir()) == [path]


@pytest.mark.parametrize("driver", ["antigravity", "claudeAgent"])
@pytest.mark.parametrize("config", [{"enabled": False}, {"binaryPath": "/custom"}, {}])
def test_preserves_legacy_user_provider(prepare, profile, driver, config):
    policy, path = profile
    path.parent.mkdir(parents=True)
    original = {driver: config}
    path.write_text(json.dumps({"providers": original}))

    prepare(policy)

    actual = json.loads(path.read_text())
    assert actual["providers"] == original
    assert driver not in actual["providerInstances"]


@pytest.mark.parametrize("content", [b"{invalid", b"\xff", b"[]", b"null", b"true", b'"user"'])
def test_unreadable_documents_keep_their_bytes_and_inode(prepare, profile, content):
    policy, path = profile
    path.parent.mkdir(parents=True)
    path.write_bytes(content)
    inode = path.stat().st_ino
    prepare(policy)

    assert path.read_bytes() == content
    assert path.stat().st_ino == inode
    assert list(path.parent.iterdir()) == [path]


@pytest.mark.parametrize("existing", [
    {"providerInstances": {
        "work": {"driver": "codex", "config": {"binaryPath": "/custom/codex"}},
        "other": {"driver": "opencode", "enabled": False},
        "google": {"driver": "antigravity", "enabled": False},
        "claude": {"driver": "claudeAgent", "enabled": False},
    }},
    {"providerInstances": {"broken": None}},
])
def test_prepared_document_keeps_user_formatting_and_inode(prepare, profile, existing):
    policy, path = profile
    path.parent.mkdir(parents=True)
    original = json.dumps({**existing, "enableProviderUpdateChecks": False}, separators=(",", ":"))
    path.write_text(original)
    inode = path.stat().st_ino
    prepare(policy)

    assert path.read_text() == original
    assert path.stat().st_ino == inode


def test_repeat_preparation_neither_rewrites_nor_leaves_temporary_files(prepare, profile):
    policy, path = profile
    prepare(policy)
    before = path.read_bytes()
    inode = path.stat().st_ino
    prepare(policy)

    assert path.read_bytes() == before
    assert path.stat().st_ino == inode
    assert list(path.parent.iterdir()) == [path]


@pytest.mark.parametrize("initial", [None, {"theme": "user"}, {"providerInstances": [], "enableProviderUpdateChecks": False}])
def test_preparation_reads_once_and_commits_only_when_needed(prepare, profile, monkeypatch, initial):
    from neurodesk_t3_code import provider_settings

    policy, path = profile
    if initial is not None:
        path.parent.mkdir(parents=True)
        path.write_text(json.dumps(initial))
    reads = []
    replacements = []
    read_text = Path.read_text
    replace = provider_settings.os.replace

    def observe_read(target, *args, **kwargs):
        if target == path:
            reads.append(target)
        return read_text(target, *args, **kwargs)

    def observe_replace(source, target):
        replacements.append(Path(target))
        return replace(source, target)

    with monkeypatch.context() as observation:
        observation.setattr(Path, "read_text", observe_read)
        observation.setattr(provider_settings.os, "replace", observe_replace)
        prepare(policy)

    assert reads == [path]
    assert replacements == ([] if initial and "providerInstances" in initial else [path])
    assert list(path.parent.iterdir()) == [path]


@pytest.mark.parametrize("existing", [False, True])
def test_failed_commit_preserves_the_original_and_removes_temporary_files(prepare, profile, monkeypatch, existing):
    from neurodesk_t3_code import provider_settings

    policy, path = profile
    original = b'{"theme":"user"}'
    if existing:
        path.parent.mkdir(parents=True)
        path.write_bytes(original)
        inode = path.stat().st_ino

    def fail_replace(source, target):
        raise PermissionError("replacement denied")

    monkeypatch.setattr(provider_settings.os, "replace", fail_replace)
    with pytest.raises(PermissionError, match="replacement denied"):
        prepare(policy)

    if existing:
        assert path.read_bytes() == original
        assert path.stat().st_ino == inode
        assert list(path.parent.iterdir()) == [path]
    else:
        assert not path.exists()
        assert not list(path.parent.iterdir())
