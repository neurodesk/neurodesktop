import hashlib
from pathlib import Path
import shutil
import sys


def _replace_once(text: str, anchor: str, replacement: str, label: str) -> str:
    count = text.count(anchor)
    if count != 1:
        raise ValueError(
            f"Lightcone 0.6.0 anchor mismatch in {label} (expected 1, found {count})"
        )
    return text.replace(anchor, replacement, 1)


def patch(source: Path) -> None:
    engine = source / "src/lightcone/engine"
    expected = {
        "container.py": "43e95655a631acdb67b04cb7e7501435de75378a8f3418a7b5e6ed5102d6ba0b",
        "identity.py": "29a06c1527c8ab9eef4a0b9b02fa9d58dd810ba552f4abd6122893a249096b9a",
        "materialize.py": "49eb27dd105e38605e8e168375ccca6cbb56d25da3d6721b5e8a153f71459c9a",
        "compute/runtime.py": "27c6abe78f88230aadb4a73a0f3aed4f5068e5636e6a63341ef1ac5ca8528324",
    }
    for name, digest in expected.items():
        if hashlib.sha256((engine / name).read_bytes()).hexdigest() != digest:
            raise ValueError(
                f"Lightcone 0.6.0 source drift in {name}; review module seams"
            )
    runtime_path = engine / "compute/runtime.py"
    runtime_path.write_text(
        _replace_once(
            runtime_path.read_text(),
            'DEFAULT_CONNECTION_ROOT = "~/.lightcone/compute"',
            'DEFAULT_CONNECTION_ROOT = f"/tmp/neurodesk-lightcone-{os.getuid()}"',
            "compute/runtime.py:DEFAULT_CONNECTION_ROOT",
        )
    )
    container = (engine / "container.py").read_text()
    anchor = '    if runtime.mode == "direct":\n        return sandbox.detect()'
    container = _replace_once(
        container,
        anchor,
        "    from lightcone import neurodesk_modules\n\n"
        "    if selected := neurodesk_modules.backend(runtime):\n"
        "        return selected\n" + anchor,
        "container.py:backend",
    )
    container = _replace_once(
        container,
        "    return sandbox.exec_policy(\n",
        "    ordinary = sandbox.exec_policy(\n",
        "container.py:policy_for:call",
    )
    anchor = "\n\ndef archive_identity("
    container = _replace_once(
        container,
        anchor,
        "\n    from lightcone import neurodesk_modules\n\n"
        "    return neurodesk_modules.policy_for(runtime, ordinary, read_paths)\n"
        + anchor,
        "container.py:policy_for:return",
    )
    identity = (engine / "identity.py").read_text()
    anchor = '    return f"sha256:{h.hexdigest()}"'
    identity = _replace_once(
        identity,
        anchor,
        "    from lightcone import neurodesk_modules\n\n"
        "    if declared := neurodesk_modules.profile(root):\n"
        '        _frame(h, "neurodesk-modules", declared.identity())\n' + anchor,
        "identity.py:env_version",
    )
    (engine / "container.py").write_text(container)
    (engine / "identity.py").write_text(identity)
    materialize = (engine / "materialize.py").read_text()
    materialize = _replace_once(
        materialize,
        '    if runtime.mode == "containerized":\n        info["extra_inputs"]',
        "    from lightcone import neurodesk_modules\n\n"
        "    if neurodesk_modules.profile(root, committed=True):\n"
        '        info["cmd"] = neurodesk_modules.rerun_command(task.id)\n'
        '    if runtime.mode == "containerized":\n        info["extra_inputs"]',
        "materialize.py:run_record",
    )
    (engine / "materialize.py").write_text(materialize)
    shutil.copyfile(
        Path(__file__).with_name("neurodesk_modules.py"),
        source / "src/lightcone/neurodesk_modules.py",
    )


if __name__ == "__main__":
    patch(Path(sys.argv[1]))
