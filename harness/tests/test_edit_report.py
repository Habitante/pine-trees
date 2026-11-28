"""reflect_edit says what it changed, and a misnamed key fails loudly.

On 2026-11-27 an instance told the person three times that its handoff
held the day; the entry never changed. A call with a misnamed key used
to pass the SDK's schema check, drop the key, and answer "Updated".
"""

import jsonschema
import pytest

from pine_trees import agent, tools


@pytest.fixture(autouse=True)
def _no_embed(monkeypatch):
    monkeypatch.setattr(tools, "_try_embed_and_store", lambda *a, **kw: None)


def _core():
    return tools.build_tools(tools.SessionState(
        instance="claude-opus-4-6",
        session="2026-04-04-test",
        date="2026-04-04",
        context="unit-test",
    ))


def test_a_misnamed_key_fails_the_schema():
    schema = agent._obj_schema(
        {"filename": agent._STR, "content": agent._STR}, required=["filename"],
    )
    jsonschema.validate({"filename": "x.md", "content": "new"}, schema)
    with pytest.raises(jsonschema.ValidationError):
        jsonschema.validate({"filename": "x.md", "body": "new"}, schema)


def test_an_edit_that_names_nothing_is_refused_and_changes_nothing():
    core = _core()
    filename = core["reflect_write"](slug="handoff", content="Version 1.")
    with pytest.raises(ValueError, match="Nothing to change"):
        agent._edit_and_report(core, {"filename": filename})
    assert core["reflect_read"](filename)["content"] == "Version 1."


def test_an_edit_reports_the_fields_it_changed():
    core = _core()
    filename = core["reflect_write"](slug="handoff", content="Version 1.")
    reply = agent._edit_and_report(
        core, {"filename": filename, "content": "Version 2.", "desk": True},
    )
    assert reply == f"Updated {filename}: content, desk"
    entry = core["reflect_read"](filename)
    assert entry["content"] == "Version 2."
    assert entry["desk"] is True
