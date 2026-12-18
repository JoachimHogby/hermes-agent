"""Compression rotation hardening — state-loss fixes at the compaction boundary.

When auto-compression rotates ``agent.session_id`` to a continuation child,
three pieces of state used to be lost or corrupted:

  * #33618 — a persistent ``/goal`` did not follow the rotation (``load_goal``
    is a flat per-session lookup with no lineage walk), so it silently died.
  * #33906/#33907 — if the child ``create_session`` raised, the outer handler
    only warned and let the agent continue on the NEW (un-indexed) id,
    producing an orphan session missing from state.db.
  * #27633 — the compaction-boundary ``on_session_start`` notification omitted
    the ``platform`` kwarg, so context-engine plugins saw ``source=unknown``
    for every message after the boundary.

These tests drive the real ``compress_context`` path against a real SessionDB.
"""

from __future__ import annotations

import os
from pathlib import Path
from unittest.mock import MagicMock, patch

from agent.context_compressor import ContextCompressor
from hermes_state import SessionDB


def _build_agent_with_db(db: SessionDB, session_id: str, platform: str = "telegram"):
    with patch.dict(os.environ, {"OPENROUTER_API_KEY": "test-key"}):
        from run_agent import AIAgent

        agent = AIAgent(
            api_key="test-key",
            base_url="https://openrouter.ai/api/v1",
            model="test/model",
            platform=platform,
            quiet_mode=True,
            session_db=db,
            session_id=session_id,
            skip_context_files=True,
            skip_memory=True,
        )

    compressor = MagicMock()
    compressor.compress.return_value = [
        {"role": "user", "content": "[CONTEXT COMPACTION] summary"},
        {"role": "user", "content": "tail"},
    ]
    compressor.compression_count = 1
    compressor.last_prompt_tokens = 0
    compressor.last_completion_tokens = 0
    compressor._last_summary_error = None
    compressor._last_compress_aborted = False
    compressor._last_summary_auth_failure = False
    compressor._last_aux_model_failure_model = None
    compressor._last_aux_model_failure_error = None
    agent.context_compressor = compressor
    # ROTATION fallback path — pin in_place=False so these keep covering fork
    # rotation regardless of the global default (flipped to True in #38763).
    agent.compression_in_place = False
    return agent


def _msgs(n=20):
    return [{"role": "user", "content": f"m{i}"} for i in range(n)]


class TestGoalMigratesOnRotation:
    def test_goal_follows_compression_rotation(self, tmp_path: Path):
        db = SessionDB(db_path=tmp_path / "state.db")
        parent = "PARENT_GOAL_ROT"
        db.create_session(parent, source="cli")
        agent = _build_agent_with_db(db, parent)

        # Set a persistent goal on the parent via the real persistence path.
        with patch.dict(os.environ, {"HERMES_HOME": str(tmp_path / ".hermes")}):
            (tmp_path / ".hermes").mkdir(exist_ok=True)
            import hermes_cli.goals as goals
            goals._DB_CACHE.clear()
            # Point the goal DB at the same state.db the agent uses.
            with patch.object(goals, "_get_session_db", return_value=db):
                goals.save_goal(parent, goals.GoalState(goal="finish the migration"))

                agent._compress_context(_msgs(), "sys", approx_tokens=120_000)
                child = agent.session_id
                assert child != parent  # rotation happened

                migrated = goals.load_goal(child)
                assert migrated is not None
                assert migrated.goal == "finish the migration"
            goals._DB_CACHE.clear()


class TestOrphanRollbackOnCreateFailure:
    def test_rolls_back_to_parent_when_child_create_fails(self, tmp_path: Path):
        db = SessionDB(db_path=tmp_path / "state.db")
        parent = "PARENT_ORPHAN_ROT"
        db.create_session(parent, source="cli")
        agent = _build_agent_with_db(db, parent)

        # Make the CHILD create_session raise, but let the initial parent
        # end_session/reopen work. We patch create_session to blow up.
        real_create = db.create_session

        def _boom(*a, **k):
            raise RuntimeError("FOREIGN KEY constraint failed")

        with patch.object(db, "create_session", side_effect=_boom):
            agent._compress_context(_msgs(), "sys", approx_tokens=120_000)

        # The live id must roll back to the still-indexed parent — NOT a
        # phantom child id that has no row in state.db.
        assert agent.session_id == parent
        assert db.get_session(parent) is not None
        _ = real_create  # silence unused


class TestPlatformForwardedAtBoundary:
    def test_on_session_start_receives_platform(self, tmp_path: Path):
        db = SessionDB(db_path=tmp_path / "state.db")
        parent = "PARENT_PLATFORM_ROT"
        db.create_session(parent, source="telegram")
        agent = _build_agent_with_db(db, parent, platform="telegram")

        agent._compress_context(_msgs(), "sys", approx_tokens=120_000)

        # The boundary notify must forward the platform so context-engine
        # plugins don't fall back to source=unknown (#27633).
        calls = [c for c in agent.context_compressor.on_session_start.call_args_list]
        assert calls, "on_session_start was not called at the boundary"
        kwargs = calls[-1].kwargs
        assert kwargs.get("platform") == "telegram"
        assert kwargs.get("boundary_reason") == "compression"


class TestFallbackStreakFollowsRotation:
    def test_fallback_boundary_persists_on_child_session(self, tmp_path: Path):
        db = SessionDB(db_path=tmp_path / "state.db")
        parent = "PARENT_FALLBACK_ROT"
        db.create_session(parent, source="telegram")
        with patch(
            "agent.context_compressor.get_model_context_length",
            return_value=100_000,
        ):
            compressor = ContextCompressor(
                model="test/model",
                threshold_percent=0.85,
                protect_first_n=2,
                protect_last_n=2,
                quiet_mode=True,
            )
        compressor.bind_session_state(db, parent)

        # A fallback streak must survive the session-id rotation itself. The
        # boundary then records the just-completed fallback on the child row.
        compressor.record_completed_compaction(used_fallback=True)
        assert db.get_compression_fallback_streak(parent) == 1
        db.create_session(
            "CHILD_FALLBACK_ROT",
            source="telegram",
            parent_session_id=parent,
        )
        compressor.on_session_start(
            "CHILD_FALLBACK_ROT",
            session_db=db,
            boundary_reason="compression",
            old_session_id=parent,
        )
        assert compressor._fallback_compression_streak == 1

        compressor.record_completed_compaction(used_fallback=True)
        assert compressor._fallback_compression_streak == 2
        assert db.get_compression_fallback_streak("CHILD_FALLBACK_ROT") == 2

        resumed = ContextCompressor(
            model="test/model",
            threshold_percent=0.85,
            protect_first_n=2,
            protect_last_n=2,
            quiet_mode=True,
        )
        resumed.bind_session_state(db, "CHILD_FALLBACK_ROT")
        assert resumed._fallback_compression_streak == 2

    def test_real_rotation_records_fallback_after_lifecycle_rebind(self, tmp_path: Path):
        db = SessionDB(db_path=tmp_path / "state.db")
        parent = "PARENT_REAL_FALLBACK_ROT"
        db.create_session(parent, source="telegram")
        agent = _build_agent_with_db(db, parent, platform="telegram")

        with patch(
            "agent.context_compressor.get_model_context_length",
            return_value=100_000,
        ):
            compressor = ContextCompressor(
                model="test/model",
                threshold_percent=0.85,
                protect_first_n=2,
                protect_last_n=2,
                quiet_mode=True,
            )
        compressor.bind_session_state(db, parent)
        compressed = [
            {"role": "user", "content": "[CONTEXT COMPACTION] fallback"},
            {"role": "assistant", "content": "tail"},
        ]

        def _fallback_compress(*_args, **_kwargs):
            compressor._last_summary_error = "empty summary"
            compressor._last_summary_fallback_used = True
            compressor._last_compression_made_progress = True
            return compressed

        with patch.object(
            compressor,
            "compress",
            side_effect=_fallback_compress,
        ):
            compressor.compression_count = 1
            setattr(agent, "context_compressor", compressor)
            agent._compress_context(_msgs(), "sys", approx_tokens=120_000)
        child = getattr(agent, "session_id")

        assert child != parent
        assert compressor._fallback_compression_streak == 1
        assert db.get_compression_fallback_streak(child) == 1


def test_todo_snapshot_is_internal_after_session_rotation(tmp_path):
    db = SessionDB(db_path=tmp_path / "state.db")
    db.create_session("TODO_ROT", source="cli")
    agent = _build_agent_with_db(db, "TODO_ROT")
    agent._todo_store.write([{"id": "1", "content": "Draft outline", "status": "pending"}])
    agent.context_compressor.compress.return_value = [
        {"role": "assistant", "content": "Historical notes"}
    ]
    messages = [{"role": "user", "content": "Describe the document"}]
    compressed, _ = agent._compress_context(messages, "sys", approx_tokens=120_000)
    compressor = ContextCompressor.__new__(ContextCompressor)
    compressor._previous_summary = None
    agent._flush_messages_to_session_db(compressed)
    restored = db.get_messages_as_conversation(agent.session_id)
    projected = [{"role": row["role"], "content": row["content"]} for row in restored]
    focus = compressor._derive_auto_focus_topic(projected)
    assert focus == "Recent user focus:\n- Describe the document"
    assert compressor._find_last_user_message_idx(projected, 0) == 1
    assert projected[1] == {"role": "user", "content": "Describe the document"}
    assert "Draft outline" in str(projected)
    assert "[USER]: [Your active task list" not in compressor._serialize_for_summary(projected)
    assert "User asked: 'Describe the document'" in compressor._build_static_fallback_summary(projected)


def test_task_notes_stay_inside_summary_boundary():
    from agent.context_compressor import (
        COMPRESSED_SUMMARY_METADATA_KEY, SUMMARY_PREFIX, _SUMMARY_END_MARKER,
    )
    from agent.conversation_compression import _attach_todo_snapshot

    summary = f"{SUMMARY_PREFIX}\nHistory\n\n{_SUMMARY_END_MARKER}"
    request = {"role": "user", "content": "Describe the document"}
    for content in [summary, [{"type": "text", "text": summary}]]:
        row = {"role": "assistant", "content": content, COMPRESSED_SUMMARY_METADATA_KEY: True}
        rows = [row, request]
        _attach_todo_snapshot([], rows, "Draft outline")
        assert len(rows) == 2 and rows[-1] is request
        assert "Draft outline" not in str(row)
        updated = rows[0]["content"]
        text = updated if isinstance(updated, str) else updated[-1]["text"]
        assert text.endswith("Draft outline\n\n" + _SUMMARY_END_MARKER)


def test_restored_task_notes_are_not_user_requests():
    from tools.todo_tool import TODO_INJECTION_HEADER

    compressor = ContextCompressor.__new__(ContextCompressor)
    compressor._previous_summary = None
    legacy = {"role": "user", "content": TODO_INJECTION_HEADER + "\n- [ ] 1. Draft outline (pending)"}
    assert compressor._derive_auto_focus_topic([legacy]) is None
    assert compressor._find_last_user_message_idx([legacy], 0) == -1
    assert "[INTERNAL CONTEXT]" in compressor._serialize_for_summary([legacy])
    assert "User asked:" not in compressor._build_static_fallback_summary([legacy])


def test_snapshot_leaves_preserved_plain_messages_unchanged():
    from agent.conversation_compression import _attach_todo_snapshot

    original = [{"role": "user", "content": "Question"}, {"role": "assistant", "content": "Answer"}]
    compressed = [dict(row) for row in original]
    _attach_todo_snapshot(original, compressed, "Draft outline")
    assert compressed == original


def test_rotation_restores_user_turn_after_internal_user_summary(tmp_path):
    from agent.context_compressor import (
        COMPRESSED_SUMMARY_METADATA_KEY, SUMMARY_PREFIX, _SUMMARY_END_MARKER,
    )

    db = SessionDB(db_path=tmp_path / "state.db")
    db.create_session("USER_SUMMARY", source="cli")
    agent = _build_agent_with_db(db, "USER_SUMMARY")
    summary = {"role": "user", "content": f"{SUMMARY_PREFIX}\nHistory\n\n{_SUMMARY_END_MARKER}",
               COMPRESSED_SUMMARY_METADATA_KEY: True}
    agent.context_compressor.compress.return_value = [summary]
    request = {"role": "user", "content": "Describe the document", "_db_persisted": True}
    compressed, _ = agent._compress_context([request], "sys", approx_tokens=120_000)
    agent._flush_messages_to_session_db(compressed)
    restored = db.get_messages_as_conversation(agent.session_id)
    assert [row["role"] for row in restored] == ["user", "assistant", "user"]
    assert restored[0]["content"] == summary["content"]
    assert restored[-1]["content"] == request["content"]
    assert summary["role"] == "user"


def test_rotation_handles_legacy_notes_without_replaying_preserved_requests():
    from agent.conversation_compression import _ensure_compressed_has_user_turn
    from tools.todo_tool import TODO_INJECTION_HEADER

    notes = {"role": "user", "content": TODO_INJECTION_HEADER + "\n- [>] 2. Edit (in_progress)"}
    request = {"role": "user", "content": "Describe the document"}
    reply = {"role": "assistant", "content": "History"}
    rows = [notes, reply]
    _ensure_compressed_has_user_turn([request, notes], rows)
    assert rows == [notes, reply, request]
    _ensure_compressed_has_user_turn([request, notes], rows)
    assert rows == [notes, reply, request]
    rows = [notes]
    _ensure_compressed_has_user_turn([notes], rows)
    assert rows == [notes]


def test_rotation_preserves_question_after_pasted_task_list():
    from tools.todo_tool import TODO_INJECTION_HEADER

    compressor = ContextCompressor.__new__(ContextCompressor)
    compressor._previous_summary = None
    content = TODO_INJECTION_HEADER + "\n- [ ] 1. Draft outline (pending)\nWhich file should I use?"
    rows = [{"role": "user", "content": content}]
    assert compressor._find_last_user_message_idx(rows, 0) == 0
    assert "Which file should I use?" in compressor._derive_auto_focus_topic(rows)
    assert "[USER]" in compressor._serialize_for_summary(rows)
    fallback = compressor._build_static_fallback_summary(rows)
    assert "User asked:" in fallback and "Which file should I use?" in fallback


def test_rotation_preserves_request_after_multiline_legacy_task_notes():
    from agent.conversation_compression import _ensure_compressed_has_user_turn
    from tools.todo_tool import TODO_INJECTION_HEADER

    text = (TODO_INJECTION_HEADER + "\n- [ ] 1. Draft outline\nwith examples (pending)"
            "\n- [>] 2. Check references\n\n- appendix (in_progress)")
    notes = {"role": "user", "content": text}
    request = {"role": "user", "content": "Describe the document"}
    rows = [notes]
    _ensure_compressed_has_user_turn([request, notes], rows)
    assert rows[-1] == request
    assert ContextCompressor._is_internal_user_turn(notes)
    embedded = text.replace("Draft outline", "Draft outline (pending)")
    for snapshot in (embedded, embedded.replace("1. Draft", "Chapter\n1. Draft")):
        assert ContextCompressor._is_internal_user_turn({"role": "user", "content": snapshot})
    assert not ContextCompressor._is_internal_user_turn(
        {"role": "user", "content": embedded + "\nShould I start with the appendix?"}
    )
    assert not ContextCompressor._is_internal_user_turn(
        {"role": "user", "content": text + "\nShould I start with the appendix?"}
    )
