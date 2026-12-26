"""Build-time workaround contract for lazy predefined validators in rfc3987-syntax."""

from concurrent.futures import ThreadPoolExecutor

import pytest

from testlib import load_source_module, repo_path


PREDEFINED_RULES = (
    "iri",
    "iri_reference",
    "absolute_iri",
    "irelative_ref",
    "irelative_part",
    "ihier_part",
    "iauthority",
    "iuserinfo",
    "ihost",
    "ireg_name",
    "ipath",
    "ipath_abempty",
    "ipath_absolute",
    "ipath_noscheme",
    "ipath_rootless",
    "ipath_empty",
    "isegment",
    "isegment_nz",
    "isegment_nz_nc",
    "ipchar",
    "iquery",
    "ifragment",
    "iunreserved",
    "ucschar",
    "iprivate",
    "sub_delims",
    "ip_literal",
    "ipvfuture",
    "ipv6address",
    "h16",
    "ls32",
    "ipv4address",
    "dec_octet",
    "unreserved",
    "alpha",
    "digit",
    "hexdig",
    "port",
)

SYNTAX_HELPERS_SOURCE = (
    'RFC3987_SYNTAX_PARSER_TYPE: str = "earley"\n'
    'grammar: str = "start: /[a-z]+/"\n\n'
    'syntax_parser = Lark(grammar, start=["iri", "iri_reference", "absolute_iri"], parser=RFC3987_SYNTAX_PARSER_TYPE)\n\n\n'
    "def make_syntax_validator(rule_name):\n"
    "    parser = Lark(grammar, start=rule_name, parser=RFC3987_SYNTAX_PARSER_TYPE)\n\n"
    "    def syntax_validator(text):\n"
    "        try:\n"
    "            parser.parse(text)\n"
    "            return True\n"
    "        except exceptions.LarkError:\n"
    "            return False\n\n"
    "    return syntax_validator\n\n\n"
    + "\n\n".join(
        f'is_valid_syntax_{rule} = make_syntax_validator("{rule}")'
        for rule in PREDEFINED_RULES
    )
    + "\n"
)


def load_patcher_module():
    return load_source_module(
        "rfc3987_syntax_patch",
        "/opt/neurodesktop/patch_rfc3987_syntax.py",
        "config/jupyter/patch_rfc3987_syntax.py",
    )


def test_patch_makes_predefined_validators_lazy_and_preserves_public_factory(tmp_path):
    patcher = load_patcher_module()
    helpers_path = tmp_path / "syntax_helpers.py"
    helpers_path.write_text(SYNTAX_HELPERS_SOURCE, encoding="utf-8")

    assert patcher.patch_package(tmp_path)
    patched = helpers_path.read_text(encoding="utf-8")
    assert patcher.MARKER in patched
    compile(patched, "syntax_helpers.py", "exec")

    # Idempotent on second run.
    assert not patcher.patch_package(tmp_path)

    # Execute the patched source with a fake Lark implementation to verify that:
    # 1. Import creates only the shared syntax_parser (zero predefined validators).
    # 2. Predefined validators compile lazily once under concurrent first calls.
    # 3. Public make_syntax_validator() still validates rule names immediately.
    created_starts = []

    class FakeLarkError(Exception):
        pass

    class FakeGrammarError(FakeLarkError):
        pass

    class FakeExceptions:
        LarkError = FakeLarkError

    class FakeLark:
        def __init__(self, grammar, *, start, parser):
            if start == "missing_rule":
                raise FakeGrammarError(f"unknown rule: {start}")
            created_starts.append((start, parser))
            self.start = start

        def parse(self, text):
            if text.startswith("bad"):
                raise FakeLarkError(text)
            return f"ok:{self.start}:{text}"

    namespace = {"Lark": FakeLark, "exceptions": FakeExceptions}
    exec(patched, namespace)

    # Only the shared syntax_parser ran at module load; no predefined validator compiled.
    assert created_starts == [(["iri", "iri_reference", "absolute_iri"], "earley")]

    validate_iri = namespace["is_valid_syntax_iri"]
    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(validate_iri, ["https://example.org"] * 16))
    assert results == [True] * 16
    assert validate_iri("bad-iri") is False
    # Exactly one lazy compilation for "iri", and zero for untouched rules.
    assert created_starts == [
        (["iri", "iri_reference", "absolute_iri"], "earley"),
        ("iri", "earley"),
    ]

    # Public factory keeps immediate exception semantics on invalid rules.
    with pytest.raises(FakeGrammarError, match="missing_rule"):
        namespace["make_syntax_validator"]("missing_rule")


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
