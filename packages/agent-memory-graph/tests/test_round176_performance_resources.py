from __future__ import annotations

import inspect

import pytest


@pytest.mark.xfail(
    reason="Hermes import currently materializes all sessions/messages with fetchall() instead of streaming batches",
    strict=True,
)
def test_hermes_import_does_not_materialize_source_tables() -> None:
    from agent_memory_graph.importers.hermes import import_hermes_state

    source = inspect.getsource(import_hermes_state)

    assert ".fetchall()" not in source


@pytest.mark.xfail(
    reason="Gemini Takeout import currently wraps iter_takeout_entries(path) in list(), forcing all matching entries into memory",
    strict=True,
)
def test_gemini_takeout_import_streams_entries_without_list_materialization() -> None:
    from agent_memory_graph.importers.gemini_takeout import import_gemini_takeout

    source = inspect.getsource(import_gemini_takeout)

    assert "list(iter_takeout_entries(path))" not in source
