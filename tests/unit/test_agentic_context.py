"""Preserve as much task evidence as the serialized prompt budget permits."""

import json

import pytest

from testlib import load_source_module


@pytest.mark.parametrize("unit", ["A", "é", "😀", '"\\\n'])
@pytest.mark.parametrize("field", ["body", "tail"])
def test_context_keeps_the_most_evidence_that_fits_the_json_budget(unit, field):
    worker = load_source_module(
        "agentic_context_test", "/opt/agentic_worker.py", ".github/scripts/agentic_worker.py"
    )
    original = "BEGIN" + unit * 65000 + "END"
    context = worker.bounded_context({"issue": {"number": 42, "title": "Bug", field: original}})
    retained = context["issue"][field]
    # Independent boundary check: keeping even one more code point must
    # exceed the serialized budget, including escaping and the notice.
    if field == "tail":
        notice = "\n[Earlier evidence truncated]\n"
        assert retained.startswith(notice)
        suffix = retained[len(notice):]
        assert suffix and original.endswith(suffix)
        longer = notice + original[-len(suffix) - 1:]
    else:
        notice = "\n[Evidence truncated]"
        assert retained.endswith(notice)
        prefix = retained[:-len(notice)]
        assert prefix and original.startswith(prefix)
        longer = original[:len(prefix) + 1] + notice

    assert len(json.dumps(retained)) <= 20000 < len(json.dumps(longer))
    assert context["issue"]["number"] == 42
    assert f"issue.{field}" in context["truncation_notice"]
