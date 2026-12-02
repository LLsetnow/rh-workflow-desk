from __future__ import annotations

import http.client
import json
import threading
from pathlib import Path

from backend import app as web_app
from backend import server as web_server


def _configure_web_paths(tmp_path: Path, monkeypatch) -> None:
    data_root = tmp_path / "data"
    monkeypatch.setattr(web_app, "DATA_ROOT", data_root)
    monkeypatch.setattr(web_app, "WORKFLOW_ROOT", data_root / "workflow")
    monkeypatch.setattr(web_app, "OUTPUT_ROOT", data_root / "outputs")
    monkeypatch.setattr(web_app, "KEYS_PATH", data_root / "keys.json")
    monkeypatch.setattr(web_app, "ACCOUNTS_PATH", data_root / "accounts.json")
    monkeypatch.setattr(web_app, "DB_PATH", data_root / "tasks.sqlite3")
    monkeypatch.setattr(web_app, "default_local_output_dir", lambda: data_root / "outputs")
    monkeypatch.setattr(web_server, "DATA_ROOT", data_root)


def test_task_outputs_table_backfills_legacy_rows_and_reconciles_on_refresh(tmp_path, monkeypatch):
    _configure_web_paths(tmp_path, monkeypatch)
    store = web_app.LocalStore()
    output_root = tmp_path / "data" / "outputs"
    task_id = "task_db_backfill"
    task_folder = output_root / task_id
    task_folder.mkdir(parents=True)
    image_path = task_folder / "frame_1.png"
    image_path.write_bytes(b"png-bytes")
    try:
        workflow_id, _, _ = store.save_workflow(
            "demo.json",
            json.dumps({"1": {"class_type": "SaveImage", "inputs": {}}}),
        )
        store.create_task(
            {
                "id": task_id,
                "created_at": 1000,
                "workflow_path": str(tmp_path / "demo.json"),
                "workflow_name": "demo.json",
                "registered_workflow_id": workflow_id,
                "files": {},
                "prompts": {},
                "output_dir": str(output_root),
            }
        )
        store.update_task(
            task_id,
            status="completed",
            completed_at=2000,
            outputs_json=json.dumps(
                [
                    {"kind": "file", "path": str(image_path), "name": "frame_1.png", "mime": "image/png", "rating": 4, "tags": ["案例"]},
                    {"kind": "text", "node_id": "9", "text": "hello world"},
                ],
                ensure_ascii=False,
            ),
        )
        # Simulate an upgraded database where task_outputs has not been populated yet.
        with store._lock:
            store._db.execute("DELETE FROM task_outputs")
            store._db.execute("UPDATE tasks SET outputs_synced=0, workflow_available=-1, output_file_count=0")
            store._db.commit()
    finally:
        store.close()
        store._db.close()

    reopened = web_app.LocalStore()
    manager = web_app.TaskManager(reopened)
    try:
        # Verify startup backfilled task_outputs and output_file_count.
        row = reopened._db.execute(
            "SELECT outputs_synced, output_file_count FROM tasks WHERE id=?",
            (task_id,),
        ).fetchone()
        assert int(row["outputs_synced"]) == 1
        assert int(row["output_file_count"]) == 1

        # Verify normal public_outputs reads purely from SQLite without parsing workflow JSON files.
        def _fail_workflows():
            raise AssertionError("public_outputs must not call store.workflows() or parse workflow_api.json")

        monkeypatch.setattr(reopened, "workflows", _fail_workflows)
        initial = web_app.public_outputs(reopened, manager)
        assert initial["summary"]["total"] == 2
        assert initial["summary"]["image"] == 1
        assert initial["summary"]["text"] == 1
        assert initial["summary"]["tag_counts"]["案例"] == 1
        assert initial["outputs"][0]["registered_workflow_id"] == workflow_id
        assert initial["outputs"][0]["rating"] == 4

        # Simulate deleting the output file in Finder: normal SQLite read stays fast without stat(),
        # while explicit refresh=True reconciles disk deletions into SQLite.
        image_path.unlink()
        cached_view = web_app.public_outputs(reopened, manager)
        assert cached_view["summary"]["total"] == 2

        refreshed = web_app.public_outputs(reopened, manager, refresh=True)
        assert refreshed["summary"]["total"] == 1
        assert refreshed["summary"]["image"] == 0
        assert refreshed["summary"]["text"] == 1

        # Subsequent normal read reflects the reconciled database state.
        after_refresh = web_app.public_outputs(reopened, manager)
        assert after_refresh["summary"]["total"] == 1
    finally:
        manager.close()
        reopened.close()
        reopened._db.close()


def test_submit_state_returns_lightweight_task_summaries_and_task_endpoint_returns_full_detail(tmp_path, monkeypatch):
    _configure_web_paths(tmp_path, monkeypatch)
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    server = web_server.AppServer(("127.0.0.1", 0))
    output_root = tmp_path / "data" / "outputs"
    task_id = "task_summary_detail"
    task_folder = output_root / task_id
    task_folder.mkdir(parents=True)
    media_path = task_folder / "clip.mp4"
    media_path.write_bytes(b"mp4data")

    server.store.create_task(
        {
            "id": task_id,
            "created_at": 5000,
            "workflow_path": str(tmp_path / "wf.json"),
            "workflow_name": "wf.json",
            "files": {"1:image": "/tmp/a.png"},
            "prompts": {"2:text": "prompt"},
            "output_dir": str(output_root),
        }
    )
    server.store.update_task(
        task_id,
        status="completed",
        completed_at=9000,
        outputs_json=json.dumps(
            [{"kind": "file", "path": str(media_path), "name": "clip.mp4", "mime": "video/mp4"}],
            ensure_ascii=False,
        ),
    )
    server.store.append_stage_log(task_id, "complete", "任务完成")

    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    conn = http.client.HTTPConnection("127.0.0.1", server.server_address[1])
    try:
        conn.request("GET", "/api/state?scope=submit")
        res = conn.getresponse()
        assert res.status == 200
        state_payload = json.loads(res.read())
        assert len(state_payload["tasks"]) == 1
        summary = state_payload["tasks"][0]
        assert summary["id"] == task_id
        assert summary["summary_only"] is True
        assert summary["output_file_count"] == 1
        assert summary["outputs"] == []
        assert summary["stage_logs"] == []

        conn.request("GET", f"/api/tasks/{task_id}")
        res = conn.getresponse()
        assert res.status == 200
        detail = json.loads(res.read())
        assert detail["id"] == task_id
        assert len(detail["outputs"]) == 1
        assert detail["outputs"][0]["name"] == "clip.mp4"
        assert len(detail["stage_logs"]) >= 2
        assert "key_name" in detail
        assert "elapsed_ms" in detail

        conn.request("GET", f"/api/tasks/{task_id}/output/0")
        res = conn.getresponse()
        assert res.status == 200
        assert res.read() == b"mp4data"

        media_path.unlink()
        conn.request("GET", "/api/outputs?refresh=1")
        res = conn.getresponse()
        assert res.status == 200
        refreshed = json.loads(res.read())
        assert refreshed["summary"]["total"] == 0
    finally:
        conn.close()
        server.shutdown()
        thread.join(timeout=2)
        server.server_close()


def test_keys_and_accounts_json_reads_use_stat_cache_and_refresh_on_disk_changes(tmp_path, monkeypatch):
    _configure_web_paths(tmp_path, monkeypatch)
    store = web_app.LocalStore()
    try:
        account = store.add_account("主账号", "ai")
        store.set_output_dir(str(tmp_path / "custom-out"))

        read_count = 0
        original_read_text = Path.read_text

        def counting_read_text(self, *args, **kwargs):
            nonlocal read_count
            if self in {web_app.KEYS_PATH, web_app.ACCOUNTS_PATH}:
                read_count += 1
            return original_read_text(self, *args, **kwargs)

        monkeypatch.setattr(Path, "read_text", counting_read_text)

        # Repeated reads hit the stat-keyed cache without re-reading keys.json or accounts.json.
        for _ in range(5):
            assert store.output_dir() == str((tmp_path / "custom-out").resolve())
            assert store.accounts()[0]["id"] == account["id"]
        assert read_count == 0

        # External modification to keys.json invalidates the cache immediately.
        updated = json.loads(original_read_text(web_app.KEYS_PATH, encoding="utf-8"))
        updated["personal_capacity"] = 2
        tmp_file = web_app.KEYS_PATH.with_suffix(".ext.tmp")
        tmp_file.write_text(json.dumps(updated), encoding="utf-8")
        tmp_file.replace(web_app.KEYS_PATH)

        assert store.personal_capacity() == 2
        assert read_count == 1
    finally:
        store.close()
        store._db.close()


def test_reopened_store_skips_redundant_startup_backfill_and_caches_telegram_inbound_workflows(tmp_path, monkeypatch):
    _configure_web_paths(tmp_path, monkeypatch)
    store = web_app.LocalStore()
    output_root = tmp_path / "data" / "outputs"
    task_id = "task_startup_fast"
    task_folder = output_root / task_id
    task_folder.mkdir(parents=True)
    image_path = task_folder / "out.png"
    image_path.write_bytes(b"png")
    try:
        account = store.add_account("主账号", "ai")
        store.save_workflow(
            "tg-image.json",
            json.dumps({"1": {"class_type": "LoadImage", "inputs": {"image": "a.png"}}}),
            account_id=account["id"],
            remote_workflow_id="remote-1",
        )
        store.create_task(
            {
                "id": task_id,
                "created_at": 1000,
                "workflow_path": str(tmp_path / "tg-image.json"),
                "workflow_name": "tg-image.json",
                "files": {},
                "prompts": {},
                "output_dir": str(output_root),
            }
        )
        store.update_task(
            task_id,
            status="completed",
            completed_at=2000,
            outputs_json=json.dumps([{"kind": "file", "path": str(image_path), "mime": "image/png"}]),
        )
    finally:
        store.close()
        store._db.close()

    reopened = web_app.LocalStore()
    try:
        # Already synced image task should not trigger any background reconcile or ffprobe work.
        assert reopened._outputs_reconcile_task_ids == []
        assert reopened._usage_backfill_task_ids == []

        # Telegram inbound workflow lookup should not call workflow_detail() or re-read unchanged JSON files.
        def _fail_detail(_workflow_id):
            raise AssertionError("telegram_inbound_workflows should not invoke workflow_detail()")

        monkeypatch.setattr(reopened, "workflow_detail", _fail_detail)
        first = reopened.telegram_inbound_workflows()
        assert len(first) == 1
        second = reopened.telegram_inbound_workflows()
        assert second == first
    finally:
        reopened.close()
        reopened._db.close()
