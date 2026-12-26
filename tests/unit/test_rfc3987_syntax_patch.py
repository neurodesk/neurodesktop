"""Build-time workaround contract for lazy Lark parser compilation in rfc3987-syntax."""

from concurrent.futures import ThreadPoolExecutor

import pytest

from testlib import load_source_module, repo_path


SYNTAX_HELPERS_SOURCE = '''RFC3987_SYNTAX_PARSER_TYPE: str = "earley"
grammar: str = "start: /[a-z]+/"

syntax_parser = Lark(grammar, start=["iri", "iri_reference", "absolute_iri"], parser=RFC3987_SYNTAX_PARSER_TYPE)


def make_syntax_validator(rule_name):
    parser = Lark(grammar, start=rule_name, parser=RFC3987_SYNTAX_PARSER_TYPE)

    def syntax_validator(text):
        try:
            parser.parse(text)
            return True
        except exceptions.LarkError:
            return False

    return syntax_validator


is_valid_syntax_iri = make_syntax_validator("iri")
is_valid_syntax_port = make_syntax_validator("port")
'''


def load_patcher_module():
    return load_source_module(
        "rfc3987_syntax_patch",
        "/opt/neurodesktop/patch_rfc3987_syntax.py",
        "config/jupyter/patch_rfc3987_syntax.py",
    )


def test_patch_makes_validators_lazy_thread_safe_and_idempotent(tmp_path):
    patcher = load_patcher_module()
    helpers_path = tmp_path / "syntax_helpers.py"
    helpers_path.write_text(SYNTAX_HELPERS_SOURCE, encoding="utf-8")

    assert patcher.patch_package(tmp_path)
    patched = helpers_path.read_text(encoding="utf-8")
    assert patcher.MARKER in patched
    compile(patched, "syntax_helpers.py", "exec")

    # Idempotent on second run.
    assert not patcher.patch_package(tmp_path)

    # Execute the patched source with a fake Lark implementation to verify that
    # import creates only the shared syntax_parser, and per-rule validators
    # compile once lazily even under concurrent first calls.
    created_starts = []

    class FakeLarkError(Exception):
        pass

    class FakeExceptions:
        LarkError = FakeLarkError

    class FakeLark:
        def __init__(self, grammar, *, start, parser):
            created_starts.append((start, parser))
            self.start = start

        def parse(self, text):
            if text.startswith("bad"):
                raise FakeLarkError(text)
            return f"ok:{self.start}:{text}"

    namespace = {"Lark": FakeLark, "exceptions": FakeExceptions}
    exec(patched, namespace)

    # Only the shared syntax_parser ran at module load; neither validator compiled.
    assert created_starts == [(["iri", "iri_reference", "absolute_iri"], "earley")]

    validate_iri = namespace["is_valid_syntax_iri"]
    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(validate_iri, ["https://example.org"] * 16))
    assert results == [True] * 16
    assert validate_iri("bad-iri") is False
    # Exactly one lazy compilation for "iri", and zero for untouched "port".
    assert created_starts == [
        (["iri", "iri_reference", "absolute_iri"], "earley"),
        ("iri", "earley"),
    ]


def test_patch_refuses_anchor_drift(tmp_path):
    patcher = load_patcher_module()
    (tmp_path / "syntax_helpers.py").write_text("upstream changed\n", encoding="utf-8")

    with pytest.raises(ValueError, match="make_syntax_validator anchor"):
        patcher.patch_package(tmp_path)


def test_dockerfile_installs_and_runs_rfc3987_patch():
    dockerfile = repo_path("Dockerfile").read_text(encoding="utf-8")
    install_pos = dockerfile.index("/opt/neurodesktop/patch_rfc3987_syntax.py")
    run_pos = dockerfile.index(
        "/opt/conda/bin/python /opt/neurodesktop/patch_rfc3987_syntax.py"
    )
    assert install_pos < run_pos
