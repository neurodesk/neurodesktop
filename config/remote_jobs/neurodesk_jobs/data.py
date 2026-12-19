"""Desktop-side DataLad: execution snapshots, result datasets and archives."""

from pathlib import Path
import re
import shutil

from .core import JobError, atomic, checksum, git, inventory, relative, run, verify


def identity(path):
    return git(path, "config", "--file", ".datalad/config", "datalad.dataset.id")


def create(path):
    run(["datalad", "create", "-c", "text2git", path])
    git(path, "config", "user.name", "Neurodesk jobs")
    git(path, "config", "user.email", "neurodesk-jobs@localhost")
    # A personal global gitignore must not drop inputs or results.
    git(path, "config", "core.excludesFile", "/dev/null")
    git(path, "annex", "untrust", "here")


def save(path, message):
    run(["datalad", "save", "-d", path, "-m", message], timeout=3600)


def tracked_repositories(root):
    """Record every subdataset commit; require installed, clean source trees."""
    found = []

    def visit(path, prefix):
        if git(path, "status", "--porcelain", "--untracked-files=normal"):
            raise JobError(f"Save the input dataset before preparing a job: {path}")
        commit = git(path, "rev-parse", "HEAD")
        entry = {"path": prefix, "id": identity(path), "commit": commit}
        found.append(entry)
        tree = git(path, "ls-tree", "-rz", "HEAD", strip=False)
        for item in tree.split("\0"):
            if not item:
                continue
            meta, name = item.split("\t", 1)
            mode, _, sha = meta.split()
            if mode == "160000":
                child = path / name
                if not (child / ".git").exists() or git(child, "rev-parse", "HEAD") != sha:
                    raise JobError(f"Install the pinned subdataset: {child}")
                visit(child, f"{prefix}/{name}".removeprefix("./"))

    visit(Path(root), ".")
    return found


def capsule(source, image, spec, destination):
    """Flatten selected bytes, retaining exact source repositories as bundles.

    Nested datasets are execution inputs, never runtime clone instructions.
    Consequently a worker cannot follow an upstream subdataset URL.
    """
    source, image, destination = Path(source).resolve(), Path(image).resolve(), Path(destination)
    repositories = tracked_repositories(source)
    run(["datalad", "get", "-d", source, "--", *spec["inputs"]], cwd=source, timeout=86400)
    create(destination)
    (destination / "data").mkdir()
    (destination / "sources").mkdir()
    executables = []
    for name in spec["inputs"]:
        path = source / name
        owner = max((r for r in repositories
                     if r["path"] == "." or name.startswith(r["path"] + "/")),
                    key=lambda r: 0 if r["path"] == "." else len(r["path"]))
        repo = source / owner["path"]
        local = path.relative_to(repo).as_posix()
        mode = git(repo, "ls-tree", "HEAD", "--", local).split(" ", 1)[0]
        if mode not in {"100644", "100755", "120000"} or not path.is_file():
            raise JobError(f"Input must be a tracked regular or annexed file: {name}")
        if mode == "120000":
            key = git(repo, "annex", "lookupkey", "--", local)
            if not key or "/annex/objects/" not in str(path.resolve()):
                raise JobError(f"Ordinary symlinks are not execution inputs: {name}")
        target = destination / "data" / name
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(path, target)
        executable = bool(path.stat().st_mode & 0o111)
        target.chmod(0o700 if executable else 0o600)
        if executable:
            executables.append("data/" + name)
    for index, entry in enumerate(repositories):
        entry["bundle"] = f"sources/{index}.bundle"
        git(source / entry["path"], "bundle", "create", destination / entry["bundle"], "HEAD")
    shutil.copyfile(image, destination / "runtime.sif")
    if tracked_repositories(source) != [
            {k: v for k, v in entry.items() if k != "bundle"} for entry in repositories]:
        raise JobError("Input revisions changed while preparing the snapshot")
    manifest = {"schema": 1, "request": spec, "sources": repositories,
                "executables": sorted(executables),
                "image_sha256": checksum(destination / "runtime.sif"),
                "files": inventory(destination, [
                    "runtime.sif", *[f"data/{p}" for p in spec["inputs"]],
                    *[r["bundle"] for r in repositories]])}
    atomic(destination / "manifest.json", manifest)
    save(destination, "Freeze execution inputs, software and source revisions")
    uncommitted = {*manifest["files"], "manifest.json"} - set(payload_files(destination))
    if uncommitted:
        raise JobError("DataLad did not commit these snapshot files: "
                       + ", ".join(sorted(uncommitted)))
    return manifest


def payload_files(dataset):
    return [p for p in git(dataset, "ls-files", "-z", strip=False).split("\0")
            if p and not p.startswith(".datalad/") and p != ".gitattributes"]


def archive_payload(dataset, target):
    """Export one Git bundle plus plain bytes, without annex symlinks."""
    target.mkdir()
    git(dataset, "bundle", "create", target / "history.bundle", "--all", "HEAD")
    files = payload_files(dataset)
    for name in files:
        path = target / "files" / name
        path.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(Path(dataset) / name, path)
    return {"id": identity(dataset), "commit": git(dataset, "rev-parse", "HEAD"),
            "files": inventory(target / "files", files),
            "bundle_sha256": checksum(target / "history.bundle")}


def restore_payload(source, destination, record):
    if checksum(source / "history.bundle") != record["bundle_sha256"]:
        raise JobError("Archive Git bundle checksum mismatch")
    commit = record.get("commit", "")
    if not isinstance(commit, str) or not re.fullmatch(r"[0-9a-f]{40}(?:[0-9a-f]{24})?", commit):
        raise JobError("Archive commit must be a full Git object hash")
    verify(source / "files", record["files"])
    destination = Path(destination).expanduser().resolve()
    bundle = (Path(source) / "history.bundle").resolve()
    run([
        "git", "-c", "core.hooksPath=/dev/null", "-c", "core.fsmonitor=false",
        "clone", "--no-checkout", "--", str(bundle), str(destination),
    ])
    git(destination, "checkout", "--detach", commit, "--")
    git(destination, "annex", "init", "--no-autoenable")
    git(destination, "annex", "untrust", "here")
    if identity(destination) != record["id"]:
        raise JobError("Archive dataset identity mismatch")
    for name in record["files"]:
        rel = relative(name)
        target = destination / rel
        if target.is_symlink():
            # reinject verifies the annex key before consuming the exported file.
            git(destination, "annex", "reinject", "--", str((Path(source) / "files" / rel).resolve()), rel)
    verify(destination, record["files"])
    git(destination, "remote", "remove", "origin")
    return destination
