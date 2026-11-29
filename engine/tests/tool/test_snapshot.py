from __future__ import annotations

from pathlib import Path

import pytest

import engine.tool.snapshot as snapshot_mod
from engine.tool.snapshot import _MAX_VERSIONS_PER_FILE, FileSnapshot, get_snapshot


@pytest.fixture()
def snap(tmp_path: Path, monkeypatch) -> FileSnapshot:
    """FileSnapshot writing backups under tmp_path instead of ~/.agent-smith."""
    import common.config

    monkeypatch.setattr(common.config, "DATA_DIR", tmp_path / "data")
    return FileSnapshot("test-session")


def test_track_and_rewind_restores_previous_content(snap: FileSnapshot, tmp_path: Path):
    target = tmp_path / "file.txt"
    target.write_text("v1", encoding="utf-8")

    assert snap.track(str(target))
    target.write_text("v2", encoding="utf-8")

    assert snap.rewind(str(target))
    assert target.read_text(encoding="utf-8") == "v1"


def test_track_caps_versions_and_prunes_backup_files(snap: FileSnapshot, tmp_path: Path):
    target = tmp_path / "file.txt"
    extra = 5

    for i in range(_MAX_VERSIONS_PER_FILE + extra):
        target.write_text(f"content-{i}", encoding="utf-8")
        assert snap.track(str(target))

    import os

    resolved = os.path.realpath(str(target))
    versions = snap._tracked[resolved]
    assert len(versions) == _MAX_VERSIONS_PER_FILE
    # Pruned backups are removed from disk; surviving ones still exist.
    assert all((snap._backup_dir / name).is_file() for name in versions)
    assert len(list(snap._backup_dir.iterdir())) == _MAX_VERSIONS_PER_FILE

    # After pruning, new backups must not collide with surviving names
    # (regression: version numbers derived from len(versions) would reuse
    # and overwrite a still-referenced backup).
    target.write_text("newest", encoding="utf-8")
    assert snap.track(str(target))
    assert len(set(snap._tracked[resolved])) == _MAX_VERSIONS_PER_FILE

    # rewind restores the content saved by the latest track call
    target.write_text("clobbered", encoding="utf-8")
    assert snap.rewind(str(target))
    assert target.read_text(encoding="utf-8") == "newest"


def test_track_missing_file_marks_creation_and_rewind_deletes(
    snap: FileSnapshot, tmp_path: Path
):
    target = tmp_path / "new.txt"
    assert snap.track(str(target))  # file does not exist yet
    target.write_text("created", encoding="utf-8")

    assert snap.rewind(str(target))
    assert not target.exists()


def test_get_snapshot_reuses_session_instance(tmp_path: Path, monkeypatch):
    import common.config

    monkeypatch.setattr(common.config, "DATA_DIR", tmp_path / "data")
    monkeypatch.setattr(snapshot_mod, "_active_snapshots", {})

    first = snapshot_mod.get_snapshot("s1")
    assert snapshot_mod.get_snapshot("s1") is first
    assert snapshot_mod.get_snapshot("s2") is not first


def test_snapshot_rejects_traversal_session_ids():
    with pytest.raises(ValueError):
        FileSnapshot("../escape")
    with pytest.raises(ValueError):
        get_snapshot("..")


def test_run_checkpoint_multi_edit_restores_pre_run_content_and_deletes_new_file(
    snap: FileSnapshot, tmp_path: Path
):
    existing = tmp_path / "app.py"
    existing.write_text("v0\n", encoding="utf-8")
    created = tmp_path / "new_module.py"

    # Multiple edits to existing file + one new file within the same run_id
    assert snap.track(str(existing), run_id="run-1")
    existing.write_text("v1\n", encoding="utf-8")
    assert snap.track(str(existing), run_id="run-1")
    existing.write_text("v2\n", encoding="utf-8")
    assert snap.track(str(created), run_id="run-1")
    created.write_text("created\n", encoding="utf-8")

    checkpoints = snap.list_checkpoints()
    assert len(checkpoints) == 1
    assert checkpoints[0]["run_id"] == "run-1"
    assert len(checkpoints[0]["files"]) == 2

    outcome = snap.rewind_run("run-1")
    assert outcome["rewound"] is True
    assert outcome["run_id"] == "run-1"
    assert existing.read_text(encoding="utf-8") == "v0\n"
    assert not created.exists()
    assert len(outcome["restored_files"]) == 1
    assert len(outcome["deleted_files"]) == 1
    assert snap.list_checkpoints() == []


def test_run_checkpoint_persists_manifest_across_instances(tmp_path: Path, monkeypatch):
    import common.config

    monkeypatch.setattr(common.config, "DATA_DIR", tmp_path / "data")
    target = tmp_path / "config.yaml"
    target.write_text("port: 8000\n", encoding="utf-8")

    first = FileSnapshot("persist-session")
    assert first.track(str(target), run_id="run-a")
    target.write_text("port: 9000\n", encoding="utf-8")

    # Re-instantiate as if server restarted
    reloaded = FileSnapshot("persist-session")
    cps = reloaded.list_checkpoints()
    assert [cp["run_id"] for cp in cps] == ["run-a"]

    outcome = reloaded.rewind_run()
    assert outcome["rewound"] is True
    assert outcome["run_id"] == "run-a"
    assert target.read_text(encoding="utf-8") == "port: 8000\n"


def test_tool_registry_execute_records_pre_write_snapshot_under_context(
    tmp_path: Path, monkeypatch
):
    import asyncio
    import common.config
    from engine.tool.interface import ToolCall
    from engine.tool.registry import ToolRegistry
    from engine.tool.snapshot import use_snapshot_context

    monkeypatch.setattr(common.config, "DATA_DIR", tmp_path / "data")
    monkeypatch.setattr(snapshot_mod, "_active_snapshots", {})

    target = tmp_path / "hello.txt"
    target.write_text("before", encoding="utf-8")

    async def write_file(path: str, content: str) -> str:
        Path(path).write_text(content, encoding="utf-8")
        return "ok"

    registry = ToolRegistry()
    registry.register(
        "write_file",
        "Write file",
        {
            "type": "object",
            "properties": {"path": {"type": "string"}, "content": {"type": "string"}},
            "required": ["path", "content"],
        },
        write_file,
        is_write_tool=True,
        side_effect="write",
        path_args=("path",),
    )

    async def run():
        with use_snapshot_context("reg-sess", "run-xyz"):
            res = await registry.execute(
                ToolCall(
                    id="c1",
                    name="write_file",
                    arguments={"path": str(target), "content": "after"},
                )
            )
            assert not res.is_error

    asyncio.run(run())
    assert target.read_text(encoding="utf-8") == "after"

    snap = get_snapshot("reg-sess")
    outcome = snap.rewind_run("run-xyz")
    assert outcome["rewound"] is True
    assert target.read_text(encoding="utf-8") == "before"

