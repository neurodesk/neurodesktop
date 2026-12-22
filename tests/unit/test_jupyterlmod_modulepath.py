import asyncio
import os
import sys
import types
import warnings

from testlib import load_source_module


def load_modulepath_module():
    return load_source_module(
        "jupyterlmod_modulepath",
        "/opt/neurodesktop/jupyterlmod_modulepath.py",
        "config/jupyter/jupyterlmod_modulepath.py",
    )


def test_refresh_modulepath_adds_cvmfs_without_dropping_existing_paths(
    tmp_path, monkeypatch
):
    module = load_modulepath_module()
    local_containers = tmp_path / "containers"
    offline_modules = local_containers / "modules"
    offline_modules.mkdir(parents=True)
    cvmfs_modules = tmp_path / "cvmfs" / "neurodesk-modules"
    (cvmfs_modules / "mri").mkdir(parents=True)
    (cvmfs_modules / "workflows").mkdir()

    monkeypatch.setenv("NEURODESKTOP_LOCAL_CONTAINERS", str(local_containers))
    monkeypatch.setenv("CVMFS_MODULES", str(cvmfs_modules))
    monkeypatch.setenv("MODULEPATH", f"{offline_modules}/:/custom/modules")
    monkeypatch.setenv("CVMFS_DISABLE", "true")

    entries = module.refresh_modulepath()

    assert f"{offline_modules}/" in entries
    assert "/custom/modules" in entries
    assert str(cvmfs_modules / "mri") in entries
    assert str(cvmfs_modules / "workflows") in entries
    assert os.environ["CVMFS_DISABLE"] == "false"


def test_refresh_modulepath_preserves_local_fallback_when_cvmfs_missing(
    tmp_path, monkeypatch
):
    module = load_modulepath_module()
    local_containers = tmp_path / "containers"
    offline_modules = local_containers / "modules"
    offline_modules.mkdir(parents=True)

    monkeypatch.setenv("NEURODESKTOP_LOCAL_CONTAINERS", str(local_containers))
    monkeypatch.setenv("CVMFS_MODULES", str(tmp_path / "missing-cvmfs"))
    monkeypatch.delenv("MODULEPATH", raising=False)

    entries = module.refresh_modulepath()

    assert entries == [f"{offline_modules}/"]
    assert os.environ["MODULEPATH"] == f"{offline_modules}/"
    assert os.environ["CVMFS_DISABLE"] == "true"


def test_install_refreshes_before_jupyterlmod_api_calls(tmp_path, monkeypatch):
    module = load_modulepath_module()
    cvmfs_modules = tmp_path / "cvmfs" / "neurodesk-modules"
    (cvmfs_modules / "mri").mkdir(parents=True)

    monkeypatch.setenv("CVMFS_MODULES", str(cvmfs_modules))
    monkeypatch.setenv("CVMFS_DISABLE", "true")
    monkeypatch.delenv("MODULEPATH", raising=False)

    class FakeModuleAPI:
        async def avail(self):
            return os.environ.get("MODULEPATH", "").split(":")

    async def fake_paths_get(self):
        return os.environ.get("MODULEPATH", "")

    fake_handler = types.ModuleType("jupyterlmod.handler")
    fake_handler.MODULE = FakeModuleAPI()
    fake_handler.ModulePaths = type("ModulePaths", (), {"get": fake_paths_get})
    fake_package = types.ModuleType("jupyterlmod")
    fake_package.handler = fake_handler

    monkeypatch.setitem(sys.modules, "jupyterlmod", fake_package)
    monkeypatch.setitem(sys.modules, "jupyterlmod.handler", fake_handler)

    assert module.install() is True

    result = asyncio.run(fake_handler.MODULE.avail())
    assert str(cvmfs_modules / "mri") in result

    monkeypatch.delenv("MODULEPATH", raising=False)
    paths_result = asyncio.run(fake_handler.ModulePaths().get())
    assert str(cvmfs_modules / "mri") in paths_result


def test_install_ignores_jupyterlmod_traitlets_deprecation(tmp_path, monkeypatch):
    module = load_modulepath_module()
    package_dir = tmp_path / "jupyterlmod"
    package_dir.mkdir()
    (package_dir / "__init__.py").write_text(
        "import warnings\n"
        "warnings.warn(\n"
        "    'Keyword `trait` is deprecated in traitlets 5.0, use `value_trait` instead',\n"
        "    DeprecationWarning,\n"
        ")\n"
    )
    (package_dir / "handler.py").write_text(
        "class FakeModuleAPI:\n"
        "    async def avail(self):\n"
        "        return []\n"
        "\n"
        "async def fake_paths_get(self):\n"
        "    return ''\n"
        "\n"
        "MODULE = FakeModuleAPI()\n"
        "ModulePaths = type('ModulePaths', (), {'get': fake_paths_get})\n"
    )

    monkeypatch.syspath_prepend(str(tmp_path))
    monkeypatch.delitem(sys.modules, "jupyterlmod", raising=False)
    monkeypatch.delitem(sys.modules, "jupyterlmod.handler", raising=False)

    with warnings.catch_warnings():
        warnings.simplefilter("error", DeprecationWarning)
        assert module.install() is True


def test_refresh_modulepath_wires_and_cleans_lmod_rc(tmp_path, monkeypatch):
    module = load_modulepath_module()
    cvmfs_root = tmp_path / "cvmfs"
    cvmfs_modules = cvmfs_root / "neurodesk-modules"
    (cvmfs_modules / "mri").mkdir(parents=True)
    lmod_rc = cvmfs_root / "lmod-cache" / "lmodrc.lua"
    lmod_rc.parent.mkdir(parents=True)
    lmod_rc.write_text("scDescriptT = {}\n")

    monkeypatch.setenv("CVMFS_MODULES", str(cvmfs_modules))
    monkeypatch.delenv("LMOD_RC", raising=False)
    monkeypatch.delenv("NEURODESK_LMOD_SYSTEM_CACHE", raising=False)

    module.refresh_modulepath()
    assert os.environ["LMOD_RC"] == str(lmod_rc)

    # Pre-existing LMOD_RC on Lmod 8+ appends managed RC once.
    monkeypatch.setenv("LMOD_RC", "/etc/site-lmodrc.lua")
    monkeypatch.setenv("LMOD_VERSION", "8.7.60")
    module.refresh_modulepath()
    assert os.environ["LMOD_RC"] == f"/etc/site-lmodrc.lua:{lmod_rc}"

    # Pre-existing LMOD_RC on Lmod 6 is preserved without colon concatenation.
    monkeypatch.setenv("LMOD_RC", "/etc/site-lmodrc.lua")
    monkeypatch.setenv("LMOD_VERSION", "6.6")
    module.refresh_modulepath()
    assert os.environ["LMOD_RC"] == "/etc/site-lmodrc.lua"

    # Opt-out removes only Neurodesk's entry.
    monkeypatch.setenv("LMOD_RC", f"/etc/site-lmodrc.lua:{lmod_rc}")
    monkeypatch.setenv("NEURODESK_LMOD_SYSTEM_CACHE", "0")
    module.refresh_modulepath()
    assert os.environ["LMOD_RC"] == "/etc/site-lmodrc.lua"

    # Non-directory entries inside CVMFS_MODULES are ignored.
    (cvmfs_modules / "README.txt").write_text("not a category\n")
    monkeypatch.delenv("NEURODESK_LMOD_SYSTEM_CACHE", raising=False)
    monkeypatch.delenv("MODULEPATH", raising=False)
    monkeypatch.delenv("LMOD_RC", raising=False)
    entries = module.refresh_modulepath()
    assert str(cvmfs_modules / "mri") in entries
    assert str(cvmfs_modules / "README.txt") not in entries
    assert os.environ["LMOD_RC"] == str(lmod_rc)

    # Disappearing lmodrc.lua removes Neurodesk's entry cleanly.
    lmod_rc.unlink()
    module.refresh_modulepath()
    assert "LMOD_RC" not in os.environ

    # Disappearing CVMFS module directories also removes Neurodesk's entry cleanly.
    lmod_rc.write_text("scDescriptT = {}\n")
    monkeypatch.setenv("LMOD_RC", f"/etc/site-lmodrc.lua:{lmod_rc}")
    (cvmfs_modules / "mri").rmdir()
    module.refresh_modulepath()
    assert os.environ["LMOD_RC"] == "/etc/site-lmodrc.lua"
