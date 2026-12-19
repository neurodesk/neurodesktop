from __future__ import annotations

import hashlib
import json
import os
import platform
import re
import shlex
import subprocess
import sys
import tomllib
from collections.abc import Sequence
from dataclasses import dataclass, replace
from pathlib import Path


@dataclass(frozen=True)
class ModuleProfile:
    modules: tuple[str, ...]

    def identity(self) -> bytes:
        return json.dumps(
            {
                "execution": "modules",
                "modules": self.modules,
                "engine": engine_identity(),
            },
            sort_keys=True,
            separators=(",", ":"),
        ).encode()


def engine_identity() -> str:
    """Bind module runs to the installed adapter and the engine it adapts."""
    package = Path(__file__).parent
    digest = hashlib.sha256(
        f"{platform.python_implementation()}:{platform.python_version()}".encode()
    )
    for path in sorted(package.rglob("*.py")):
        name = path.relative_to(package).as_posix().encode()
        content = path.read_bytes()
        for value in (name, content):
            digest.update(len(value).to_bytes(8, "big"))
            digest.update(value)
    return f"sha256:{digest.hexdigest()}"


def rerun_command(target: str) -> str:
    bootstrap = """import sys
try:
    from lightcone.neurodesk_modules import engine_identity
except ImportError:
    sys.exit("Required Neurodesk Lightcone adapter is absent; use the original Neurodesktop image")
if engine_identity() != sys.argv[1]:
    sys.exit("Neurodesk Lightcone engine identity mismatch; use the original Neurodesktop image")
from lightcone.engine.worker import main
sys.exit(main(sys.argv[2:]))
"""
    python = shlex.quote(sys.executable)
    command = shlex.join(
        [sys.executable, "-I", "-c", bootstrap, engine_identity(), target]
    )
    return (
        f"if ! test -x {python}; then echo 'Required Neurodesk Lightcone runtime is absent; "
        "use the original Neurodesktop image' >&2; exit 127; fi; " + command
    )


def profile(root: Path, *, committed: bool = False) -> ModuleProfile | None:
    path = root / "pyproject.toml"
    if not path.is_file():
        return None
    data = tomllib.loads(path.read_text())
    tool = data.get("tool", {})
    declaration = tool.get("neurodesk", {}).get("lightcone")
    if declaration is None:
        return None
    from lightcone.engine.project import ProjectError

    if (
        not isinstance(declaration, dict)
        or set(declaration) != {"execution", "modules"}
        or declaration["execution"] != "modules"
    ):
        raise ProjectError(
            "[tool.neurodesk.lightcone] requires execution='modules' and modules"
        )
    modules = declaration["modules"]
    if (
        not isinstance(modules, list)
        or not modules
        or any(
            not isinstance(item, str)
            or not re.fullmatch(
                r"[A-Za-z0-9][A-Za-z0-9_.+-]*/[0-9][A-Za-z0-9_.+-]*", item
            )
            for item in modules
        )
        or len(set(modules)) != len(modules)
    ):
        raise ProjectError(
            "modules must be unique exact tool/version pins, e.g. fsl/6.0.7.22"
        )
    if "image" in tool.get("lightcone", {}):
        raise ProjectError(
            "module execution cannot also declare [tool.lightcone.image]"
        )
    if committed:
        saved = subprocess.run(
            ["git", "show", "HEAD:./pyproject.toml"],
            cwd=root,
            capture_output=True,
            check=False,
        )
        if saved.returncode or saved.stdout != path.read_bytes():
            raise ProjectError(
                "commit pyproject.toml before executing a module profile"
            )
    return ModuleProfile(tuple(modules))


def module_environment(declared: ModuleProfile, root: Path) -> dict[str, str]:
    """Reconstruct modules on the worker, never trust the driver's loaded PATH."""
    from lightcone.engine.project import ProjectError

    env = {
        key: value
        for key, value in os.environ.items()
        if key not in {"BASH_ENV", "ENV", "NEURODESKTOP_PREVIOUS_BASH_ENV"}
        and not key.startswith("BASH_FUNC_")
    }
    shell = """set -e
if [ -r /opt/neurodesktop/agent_bash_env.sh ]; then
    source /opt/neurodesktop/agent_bash_env.sh >&2
else
    source /etc/profile.d/lmod.sh >&2
fi
module --force purge >&2
module load "$@" >&2
unset BASH_ENV ENV NEURODESKTOP_PREVIOUS_BASH_ENV
/usr/bin/env -0
"""
    result = subprocess.run(
        [
            "/bin/bash",
            "--noprofile",
            "--norc",
            "-c",
            shell,
            "neurodesk-lightcone",
            *declared.modules,
        ],
        cwd=root,
        env=env,
        capture_output=True,
        timeout=120,
        check=False,
    )
    if result.returncode:
        raise ProjectError(
            f"cannot load declared modules: {result.stderr.decode(errors='replace')}"
        )
    loaded = dict(
        item.decode().split("=", 1) for item in result.stdout.split(b"\0") if item
    )
    actual = set(loaded.get("LOADEDMODULES", "").split(":"))
    if not set(declared.modules) <= actual:
        raise ProjectError("worker did not load every declared module pin")
    return loaded


def backend(runtime):
    from lightcone.engine.sandbox.boundary import Unavailable
    from lightcone.engine.sandbox.model import Attestation, Capability

    declared = profile(runtime.root, committed=True)
    if declared is None:
        return None

    @dataclass(frozen=True)
    class ModuleAttestation(Attestation):
        modules: tuple[str, ...] = declared.modules

    @dataclass(frozen=True)
    class ModuleBackend(Unavailable):
        def attest(self, policy):
            return ModuleAttestation(mechanism="none", fs="open")

    return ModuleBackend(
        capability=Capability(
            kind="none",
            detail="Neurodesk external module profile: " + ", ".join(declared.modules),
        )
    )


def _bind_destination(spec: str) -> str:
    parts = spec.split(":", 2)
    target = parts[1] if len(parts) >= 2 and parts[1] else parts[0]
    return os.path.normpath(target)


def _valid_bind_token(path: Path) -> bool:
    text = str(path)
    return bool(text) and "," not in text and ":" not in text


def _annex_objects_root(path: Path) -> Path | None:
    parts = path.parts
    for index in range(1, len(parts) - 2):
        if parts[index] == "annex" and parts[index + 1] == "objects":
            candidate = Path(*parts[: index + 2])
            git_dir = candidate.parent.parent
            if (git_dir.name == ".git" or (git_dir / "HEAD").is_file()) and (
                candidate.is_dir()
            ):
                return candidate
    return None


def _apptainer_bindpath(
    loaded: dict[str, str],
    runtime,
    ordinary,
    read_paths: Sequence[Path],
) -> str:
    """Keep the staged checkout and declared input targets visible inside Apptainer.

    Lightcone 0.6 runs each task in a detached checkout (``.lightcone/runs/<uuid>``)
    whose annexed or external inputs are symlinks to targets outside that checkout,
    and redirects ``HOME`` and ``TMPDIR`` to a private per-task directory.
    Neurodesk's container wrappers bind ``$TMPDIR`` onto ``/tmp`` and keep
    ``APPTAINER_HOME`` at that private home, which masks host ``/tmp`` and hides
    ``.git/annex/objects`` for projects under ``$HOME`` or ``/tmp`` unless those
    paths are bound explicitly.
    """
    from lightcone.engine.project import ProjectError

    has_custom_tmp = any(
        ordinary.env.get(name) for name in ("TMP", "TMPDIR", "TEMP", "TEMPDIR")
    )
    entries: list[str] = []
    seen_destinations: set[str] = set()

    def add(spec: str) -> None:
        dest = _bind_destination(spec)
        if has_custom_tmp and dest == "/tmp":
            return
        if dest in seen_destinations:
            return
        seen_destinations.add(dest)
        entries.append(spec)

    # Follow Apptainer's own precedence: APPTAINER_BINDPATH wins when set;
    # fall back to SINGULARITY_BINDPATH only when APPTAINER_BINDPATH is absent.
    inherited = (
        loaded["APPTAINER_BINDPATH"]
        if "APPTAINER_BINDPATH" in loaded
        else loaded.get("SINGULARITY_BINDPATH", "")
    )
    for raw in inherited.split(","):
        spec = raw.strip()
        if spec:
            add(spec)

    root_resolved = Path(runtime.root).resolve()
    if not _valid_bind_token(root_resolved):
        raise ProjectError(
            f"staged project path cannot be bound into Apptainer: {root_resolved}"
        )
    add(str(root_resolved))

    tmp_home = Path(ordinary.tmp_home)
    if tmp_home.exists():
        tmp_home_resolved = tmp_home.resolve()
        if (
            not tmp_home_resolved.is_relative_to(Path("/tmp"))
            and _valid_bind_token(tmp_home_resolved)
        ):
            add(str(tmp_home_resolved))

    for raw_path in read_paths:
        path = Path(raw_path)
        try:
            target = path.resolve(strict=True)
        except OSError:
            continue
        # Collapse annexed targets to their shared <gitdir>/annex/objects root
        # so large tasks stay well below the Linux single-env-var 128 KiB limit.
        annex_root = _annex_objects_root(target)
        bind_source = annex_root if annex_root is not None else target
        destinations: list[Path] = []
        if path.is_symlink():
            try:
                link_raw = os.readlink(path)
            except OSError:
                link_raw = ""
            if link_raw:
                link_dest = (
                    Path(os.path.normpath(link_raw))
                    if os.path.isabs(link_raw)
                    else Path(os.path.normpath(str(path.parent.resolve() / link_raw)))
                )
                link_annex = (
                    _annex_objects_root(link_dest) if annex_root is not None else None
                )
                dest_candidate = link_annex if link_annex is not None else link_dest
                if not dest_candidate.is_relative_to(root_resolved):
                    destinations.append(dest_candidate)
        if not bind_source.is_relative_to(root_resolved) and (
            bind_source not in destinations
        ):
            destinations.append(bind_source)
        if not destinations:
            continue
        if not _valid_bind_token(bind_source):
            raise ProjectError(
                f"declared input path cannot be bound into Apptainer: {bind_source}"
            )
        for dest in destinations:
            if not _valid_bind_token(dest):
                raise ProjectError(
                    f"declared input path cannot be bound into Apptainer: {dest}"
                )
            add(f"{bind_source}:{dest}:ro")

    return ",".join(entries)


def _apptainer_home(loaded: dict[str, str], tmp_home: Path) -> str:
    """Mount the per-task home at the user's real HOME path inside Apptainer.

    Tool containers built with a user home directory (for example
    ``/home/jovyan`` mode 0750 owned by UID 1000) block traversal when the host
    user runs with a different UID (such as ``NB_UID=1001`` or HPC UIDs) unless
    the container's home directory is replaced by a writable mount. Mapping
    ``tmp_home:real_home`` keeps the user's real dotfiles hidden while allowing
    bind mounts of staged checkouts and annex objects under ``real_home``.
    """
    src = str(tmp_home)
    raw_home = loaded.get("HOME", "").strip()
    if not raw_home or not os.path.isabs(raw_home):
        return src
    dest = os.path.normpath(raw_home)
    if (
        dest in {"/", "/tmp"}
        or dest.startswith("/tmp/")
        or dest == src
        or not _valid_bind_token(Path(src))
        or not _valid_bind_token(Path(dest))
    ):
        return src
    return f"{src}:{dest}"


def policy_for(runtime, ordinary, read_paths: Sequence[Path] = ()):
    try:
        declared = profile(runtime.root, committed=True)
        if declared is None:
            return ordinary
        loaded = module_environment(declared, runtime.root)
        bindpath = _apptainer_bindpath(loaded, runtime, ordinary, read_paths)
    except Exception:
        import shutil

        shutil.rmtree(ordinary.tmp_home, ignore_errors=True)
        raise
    apptainer_home = _apptainer_home(loaded, Path(ordinary.tmp_home))
    env = {
        **loaded,
        **ordinary.env,
        "PATH": os.pathsep.join([str(runtime.env_dir / "bin"), loaded["PATH"]]),
        "BASH_ENV": "",
        "ENV": "",
        "NEURODESKTOP_PREVIOUS_BASH_ENV": "",
        "APPTAINER_HOME": apptainer_home,
        "SINGULARITY_HOME": apptainer_home,
    }
    tmpdir = ordinary.env.get("TMPDIR")
    if tmpdir:
        for name in ("TMP", "TEMP", "TEMPDIR"):
            if name not in ordinary.env:
                env[name] = tmpdir
    if bindpath or "APPTAINER_BINDPATH" in env or "SINGULARITY_BINDPATH" in env:
        env["APPTAINER_BINDPATH"] = bindpath
        env["SINGULARITY_BINDPATH"] = bindpath
    return replace(ordinary, env=env)
