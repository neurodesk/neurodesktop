#!/usr/bin/python3 -I
"""Remove files inside the notebook home or storage without following symlinks."""

from dataclasses import dataclass
import errno
import os
import pwd
import stat
import sys


STORAGE_LINK = "/neurodesktop-storage"
TRUSTED_LINK_UIDS = frozenset({0})
DIR_OPEN_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0)


@dataclass(frozen=True)
class Options:
    force: bool
    recursive: bool
    remove_empty_dirs: bool
    verbose: bool
    paths: tuple[str, ...]


@dataclass(frozen=True)
class AllowedRoot:
    prefix: str
    open_path: str


@dataclass
class _TreeFrame:
    parent_fd: int
    name: str
    display_path: str
    fd: int
    dev: int
    entries: object


def parse_arguments(arguments: list[str]) -> Options:
    force = False
    recursive = False
    remove_empty_dirs = False
    verbose = False
    paths: list[str] = []
    parsing_options = True

    for argument in arguments:
        if parsing_options and argument == "--":
            parsing_options = False
            continue
        if parsing_options and argument.startswith("--"):
            if argument == "--force":
                force = True
            elif argument == "--recursive":
                recursive = True
            elif argument == "--dir":
                remove_empty_dirs = True
            elif argument == "--verbose":
                verbose = True
            elif argument in ("--one-file-system", "--preserve-root", "--preserve-root=all"):
                continue
            else:
                raise ValueError(f"Unsupported rm option: {argument}")
        elif parsing_options and argument.startswith("-") and argument != "-":
            for flag in argument[1:]:
                if flag == "f":
                    force = True
                elif flag in ("r", "R"):
                    recursive = True
                elif flag == "d":
                    remove_empty_dirs = True
                elif flag == "v":
                    verbose = True
                else:
                    raise ValueError(f"Unsupported rm option: -{flag}")
        else:
            paths.append(argument)

    if not paths and not force:
        raise ValueError("missing operand")

    return Options(
        force=force,
        recursive=recursive,
        remove_empty_dirs=remove_empty_dirs,
        verbose=verbose,
        paths=tuple(paths),
    )


def resolve_invoking_account(environ: dict[str, str]) -> pwd.struct_passwd:
    raw_uid = environ.get("SUDO_UID", "")
    if not raw_uid.isascii() or not raw_uid.isdecimal():
        raise PermissionError("This helper requires a non-root invoking user via sudo")
    sudo_uid = int(raw_uid)
    if sudo_uid <= 0:
        raise PermissionError(
            "Refusing to run with root SUDO_UID; use /usr/bin/rm directly as root"
        )
    try:
        account = pwd.getpwuid(sudo_uid)
    except KeyError as error:
        raise PermissionError(f"Unknown SUDO_UID: {sudo_uid}") from error
    sudo_user = environ.get("SUDO_USER")
    if sudo_user:
        try:
            named = pwd.getpwnam(sudo_user)
        except KeyError as error:
            raise PermissionError(f"Unknown SUDO_USER: {sudo_user}") from error
        if named.pw_uid != sudo_uid:
            raise PermissionError("SUDO_USER does not match SUDO_UID")
    return account


def _open_trusted_dir(path: str, *, _depth: int = 0) -> tuple[int, str]:
    """Open an absolute directory path, following symlinks only when owned by a trusted UID."""
    if _depth > 8:
        raise PermissionError(f"Too many symlinks while opening '{path}'")
    if not os.path.isabs(path):
        raise PermissionError(f"Allowed root must be an absolute path: '{path}'")
    parts = [part for part in path.split("/") if part and part != "."]
    if ".." in parts:
        raise PermissionError(f"Allowed root must not contain '..': '{path}'")

    fd = os.open("/", DIR_OPEN_FLAGS)
    try:
        for index, part in enumerate(parts):
            try:
                next_fd = os.open(part, DIR_OPEN_FLAGS, dir_fd=fd)
            except OSError as error:
                if error.errno not in (errno.ELOOP, errno.ENOTDIR):
                    raise
                link_stat = os.lstat(part, dir_fd=fd)
                if not stat.S_ISLNK(link_stat.st_mode):
                    raise
                if link_stat.st_uid not in TRUSTED_LINK_UIDS:
                    raise PermissionError(
                        f"Refusing to traverse untrusted symlink '{part}' in '{path}'"
                    ) from error
                target = os.readlink(part, dir_fd=fd)
                if not os.path.isabs(target):
                    prefix = "/" + "/".join(parts[:index])
                    target = os.path.normpath(os.path.join(prefix, target))
                remaining = parts[index + 1 :]
                resolved = (
                    os.path.normpath(os.path.join(target, *remaining)) if remaining else target
                )
                os.close(fd)
                fd = -1
                return _open_trusted_dir(resolved, _depth=_depth + 1)
            os.close(fd)
            fd = next_fd
        canonical = "/" + "/".join(parts)
        return fd, canonical
    except BaseException:
        if fd >= 0:
            os.close(fd)
        raise


def _inspect_trusted_root(path: str) -> tuple[str, tuple[int, int]] | None:
    try:
        fd, canonical = _open_trusted_dir(path)
    except (FileNotFoundError, NotADirectoryError, PermissionError):
        return None
    try:
        metadata = os.fstat(fd)
    finally:
        os.close(fd)
    slash_stat = os.stat("/")
    if canonical == "/" or (metadata.st_dev, metadata.st_ino) == (
        slash_stat.st_dev,
        slash_stat.st_ino,
    ):
        return None
    return canonical, (metadata.st_dev, metadata.st_ino)


def build_allowed_roots(
    account: pwd.struct_passwd,
) -> tuple[list[AllowedRoot], set[tuple[int, int]]]:
    raw_home = account.pw_dir
    if not raw_home or not os.path.isabs(raw_home):
        raise PermissionError("Notebook account has an invalid home directory")
    inspected_home = _inspect_trusted_root(raw_home)
    if inspected_home is None:
        raise PermissionError("Notebook home directory does not exist or is unsafe")
    home_canonical, home_inode = inspected_home

    roots: list[AllowedRoot] = []
    seen_prefixes: set[str] = set()
    protected_inodes: set[tuple[int, int]] = {home_inode}

    def register(prefix: str, open_path: str) -> None:
        normalized = os.path.normpath(prefix)
        if normalized == "/" or normalized in seen_prefixes:
            return
        seen_prefixes.add(normalized)
        roots.append(AllowedRoot(prefix=normalized, open_path=open_path))

    register(raw_home, home_canonical)
    register(home_canonical, home_canonical)

    inspected_storage = _inspect_trusted_root(STORAGE_LINK)
    if inspected_storage is not None:
        storage_canonical, storage_inode = inspected_storage
        protected_inodes.add(storage_inode)
        register(STORAGE_LINK, storage_canonical)
        inside_home = storage_canonical == home_canonical or storage_canonical.startswith(
            home_canonical + "/"
        )
        if not inside_home:
            register(storage_canonical, storage_canonical)

    roots.sort(key=lambda item: len(item.prefix), reverse=True)
    return roots, protected_inodes


def _match_root(path: str, roots: list[AllowedRoot]) -> tuple[AllowedRoot, list[str]] | None:
    for root in roots:
        if path == root.prefix:
            return root, []
        if path.startswith(root.prefix + "/"):
            remainder = path[len(root.prefix) + 1 :]
            parts = [part for part in remainder.split("/") if part and part != "."]
            return root, parts
    return None


def plan_target(
    raw_path: str,
    roots: list[AllowedRoot],
    cwd: str | None = None,
) -> tuple[AllowedRoot, list[str], list[str], bool]:
    """Validate that raw_path stays strictly inside an allowed root.

    Returns (root, base_parts, rel_parts, has_trailing_slash) where base_parts
    are physical cwd components inside root and rel_parts are caller-supplied
    path components whose depth never escapes root.
    """
    if not raw_path or "\x00" in raw_path:
        raise ValueError(f"Invalid path: {raw_path!r}")

    has_trailing_slash = raw_path.endswith("/")
    stripped = raw_path.rstrip("/")
    if not stripped:
        raise PermissionError(f"Refusing to remove '{raw_path}': outside allowed directories")

    final_raw = stripped.rsplit("/", 1)[-1]
    if final_raw in (".", ".."):
        raise PermissionError(f"Refusing to remove '.' or '..' directory: '{raw_path}'")

    if os.path.isabs(stripped):
        matched = _match_root(stripped, roots)
        if matched is None:
            raise PermissionError(
                f"Refusing to remove '{raw_path}': only paths inside the user home "
                f"or {STORAGE_LINK} are permitted"
            )
        root, rel_parts = matched
        base_parts: list[str] = []
    else:
        working_dir = cwd if cwd is not None else os.getcwd()
        matched = _match_root(working_dir, roots)
        if matched is None:
            raise PermissionError(
                f"Refusing to remove '{raw_path}': working directory is outside the user home "
                f"and {STORAGE_LINK}"
            )
        root, base_parts = matched
        rel_parts = [part for part in stripped.split("/") if part and part != "."]

    depth = len(base_parts)
    for part in rel_parts:
        if part == "..":
            depth -= 1
            if depth < 0:
                raise PermissionError(
                    f"Refusing to remove '{raw_path}': path escapes allowed directory"
                )
        else:
            depth += 1

    if depth <= 0 or not rel_parts:
        raise PermissionError(
            f"Refusing to remove '{raw_path}': cannot remove an allowed root directory itself"
        )

    return root, base_parts, rel_parts, has_trailing_slash


def _open_parent_no_follow(
    root: AllowedRoot,
    base_parts: list[str],
    rel_parts: list[str],
) -> tuple[int, str]:
    """Traverse from root without following symlinks and return (parent_fd, leaf_name)."""
    stack: list[int] = []
    try:
        root_fd, _ = _open_trusted_dir(root.open_path)
        stack.append(root_fd)

        for part in base_parts:
            try:
                next_fd = os.open(part, DIR_OPEN_FLAGS, dir_fd=stack[-1])
            except OSError as error:
                if error.errno in (errno.ELOOP, errno.ENOTDIR):
                    if stat.S_ISLNK(os.lstat(part, dir_fd=stack[-1]).st_mode):
                        raise PermissionError("symlink traversal is not permitted") from error
                raise
            stack.append(next_fd)

        # Resolve intermediate components with an explicit fd stack so '..'
        # can never cross a symlink or climb above root_fd.
        for part in rel_parts[:-1]:
            if part == "..":
                if len(stack) <= 1:
                    raise PermissionError("Path escapes allowed directory")
                os.close(stack.pop())
                continue
            try:
                next_fd = os.open(part, DIR_OPEN_FLAGS, dir_fd=stack[-1])
            except OSError as error:
                if error.errno in (errno.ELOOP, errno.ENOTDIR):
                    if stat.S_ISLNK(os.lstat(part, dir_fd=stack[-1]).st_mode):
                        raise PermissionError("symlink traversal is not permitted") from error
                raise
            stack.append(next_fd)

        leaf = rel_parts[-1]
        if leaf in ("", ".", ".."):
            raise PermissionError("Refusing to remove '.' or '..'")

        parent_fd = stack.pop()
        return parent_fd, leaf
    finally:
        for fd in stack:
            os.close(fd)


def _remove_tree_at(
    parent_fd: int,
    name: str,
    display_path: str,
    parent_dev: int,
    protected_inodes: set[tuple[int, int]],
    *,
    force: bool,
    verbose: bool,
) -> None:
    target_fd = os.open(name, DIR_OPEN_FLAGS, dir_fd=parent_fd)
    stack: list[_TreeFrame] = []
    try:
        target_stat = os.fstat(target_fd)
        if (target_stat.st_dev, target_stat.st_ino) in protected_inodes:
            os.close(target_fd)
            raise PermissionError(f"Refusing to remove protected directory '{display_path}'")
        if target_stat.st_dev != parent_dev:
            os.close(target_fd)
            raise PermissionError(f"Refusing to remove mount point '{display_path}'")

        stack.append(
            _TreeFrame(
                parent_fd=parent_fd,
                name=name,
                display_path=display_path,
                fd=target_fd,
                dev=target_stat.st_dev,
                entries=iter(os.listdir(target_fd)),
            )
        )

        while stack:
            frame = stack[-1]
            try:
                child = next(frame.entries)
            except StopIteration:
                os.close(frame.fd)
                stack.pop()
                os.rmdir(frame.name, dir_fd=frame.parent_fd)
                if verbose:
                    print(f"removed directory '{frame.display_path}'")
                continue

            child_display = f"{frame.display_path.rstrip('/')}/{child}"
            try:
                child_stat = os.lstat(child, dir_fd=frame.fd)
            except FileNotFoundError:
                if force:
                    continue
                raise

            if (child_stat.st_dev, child_stat.st_ino) in protected_inodes:
                raise PermissionError(f"Refusing to remove protected directory '{child_display}'")
            if child_stat.st_dev != frame.dev:
                raise PermissionError(f"Refusing to cross mount point '{child_display}'")

            if stat.S_ISDIR(child_stat.st_mode):
                child_fd = os.open(child, DIR_OPEN_FLAGS, dir_fd=frame.fd)
                try:
                    opened_stat = os.fstat(child_fd)
                    if (opened_stat.st_dev, opened_stat.st_ino) in protected_inodes:
                        raise PermissionError(
                            f"Refusing to remove protected directory '{child_display}'"
                        )
                    if opened_stat.st_dev != frame.dev:
                        raise PermissionError(f"Refusing to cross mount point '{child_display}'")
                    child_entries = iter(os.listdir(child_fd))
                except BaseException:
                    os.close(child_fd)
                    raise
                stack.append(
                    _TreeFrame(
                        parent_fd=frame.fd,
                        name=child,
                        display_path=child_display,
                        fd=child_fd,
                        dev=frame.dev,
                        entries=child_entries,
                    )
                )
            else:
                os.unlink(child, dir_fd=frame.fd)
                if verbose:
                    print(f"removed '{child_display}'")
    finally:
        for frame in stack:
            os.close(frame.fd)


def remove_target(
    raw_path: str,
    root: AllowedRoot,
    base_parts: list[str],
    rel_parts: list[str],
    has_trailing_slash: bool,
    protected_inodes: set[tuple[int, int]],
    options: Options,
) -> None:
    try:
        parent_fd, leaf = _open_parent_no_follow(root, base_parts, rel_parts)
    except FileNotFoundError:
        if options.force:
            return
        raise
    except OSError as error:
        if error.errno == errno.ELOOP:
            raise PermissionError(
                f"Refusing to remove '{raw_path}': symlink traversal is not permitted"
            ) from error
        raise

    try:
        parent_dev = os.fstat(parent_fd).st_dev
        try:
            leaf_stat = os.lstat(leaf, dir_fd=parent_fd)
        except FileNotFoundError:
            if options.force:
                return
            raise

        if (leaf_stat.st_dev, leaf_stat.st_ino) in protected_inodes:
            raise PermissionError(f"Refusing to remove protected directory '{raw_path}'")
        if leaf_stat.st_dev != parent_dev:
            raise PermissionError(f"Refusing to remove mount point '{raw_path}'")

        if stat.S_ISDIR(leaf_stat.st_mode):
            if options.recursive:
                _remove_tree_at(
                    parent_fd,
                    leaf,
                    raw_path,
                    parent_dev,
                    protected_inodes,
                    force=options.force,
                    verbose=options.verbose,
                )
            elif options.remove_empty_dirs:
                os.rmdir(leaf, dir_fd=parent_fd)
                if options.verbose:
                    print(f"removed directory '{raw_path}'")
            else:
                raise IsADirectoryError(errno.EISDIR, os.strerror(errno.EISDIR), raw_path)
        else:
            if has_trailing_slash:
                if stat.S_ISLNK(leaf_stat.st_mode):
                    raise PermissionError(
                        f"Refusing to remove '{raw_path}': symlink traversal is not permitted"
                    )
                raise NotADirectoryError(errno.ENOTDIR, os.strerror(errno.ENOTDIR), raw_path)
            os.unlink(leaf, dir_fd=parent_fd)
            if options.verbose:
                print(f"removed '{raw_path}'")
    finally:
        os.close(parent_fd)


def run_rm(
    arguments: list[str],
    *,
    account: pwd.struct_passwd,
    cwd: str | None = None,
) -> int:
    try:
        options = parse_arguments(arguments)
    except ValueError as error:
        print(f"rm: {error}", file=sys.stderr)
        return 2

    if not options.paths:
        return 0

    try:
        roots, protected_inodes = build_allowed_roots(account)
        planned = [
            (raw_path, *plan_target(raw_path, roots, cwd=cwd)) for raw_path in options.paths
        ]
    except (PermissionError, ValueError, OSError) as error:
        print(f"rm: {error}", file=sys.stderr)
        return 1

    status = 0
    for raw_path, root, base_parts, rel_parts, has_trailing_slash in planned:
        try:
            remove_target(
                raw_path,
                root,
                base_parts,
                rel_parts,
                has_trailing_slash,
                protected_inodes,
                options,
            )
        except (PermissionError, OSError) as error:
            print(f"rm: cannot remove '{raw_path}': {error}", file=sys.stderr)
            status = 1
    return status


def main() -> int:
    if os.geteuid() != 0:
        print("rm: this helper must be run via sudo", file=sys.stderr)
        return 1
    try:
        account = resolve_invoking_account(dict(os.environ))
    except PermissionError as error:
        print(f"rm: {error}", file=sys.stderr)
        return 1
    return run_rm(sys.argv[1:], account=account)


if __name__ == "__main__":
    sys.exit(main())
