from __future__ import annotations

import json
import sys
from pathlib import Path

WEB_ROOT = Path(__file__).resolve().parents[1]
if str(WEB_ROOT) not in sys.path:
    sys.path.insert(0, str(WEB_ROOT))

from backend import app as web_app


SAMPLE_WORKFLOW = json.dumps(
    {
        "1": {
            "class_type": "LoadImage",
            "inputs": {"image": "demo.png"},
        },
        "2": {
            "class_type": "CLIPTextEncode",
            "inputs": {"text": "hello world"},
        },
    },
    ensure_ascii=False,
)


def test_resolve_workflow_library_root_env(monkeypatch, tmp_path: Path) -> None:
    default_root = tmp_path / "app-data"
    shared_root = tmp_path / "shared-data"
    shared_root.mkdir(parents=True)

    monkeypatch.delenv("RH_WORKFLOW_LIBRARY_ROOT", raising=False)
    assert web_app._resolve_workflow_library_root(default_root) == default_root

    monkeypatch.setenv("RH_WORKFLOW_LIBRARY_ROOT", str(shared_root))
    assert web_app._resolve_workflow_library_root(default_root) == shared_root.resolve()

    # Passing the ``workflow`` child directory itself resolves to its parent.
    monkeypatch.setenv("RH_WORKFLOW_LIBRARY_ROOT", str(shared_root / "workflow"))
    assert web_app._resolve_workflow_library_root(default_root) == shared_root.resolve()


def test_shared_workflow_library_isolated_from_data_root(monkeypatch, tmp_path: Path) -> None:
    app_data = tmp_path / "ps-data"
    shared_library = tmp_path / "desk-data"
    shared_workflow_root = shared_library / "workflow"

    monkeypatch.setattr(web_app, "DATA_ROOT", app_data)
    monkeypatch.setattr(web_app, "WORKFLOW_LIBRARY_ROOT", shared_library)
    monkeypatch.setattr(web_app, "WORKFLOW_ROOT", shared_workflow_root)
    monkeypatch.setattr(web_app, "OUTPUT_ROOT", app_data / "outputs")
    monkeypatch.setattr(web_app, "KEYS_PATH", app_data / "keys.json")
    monkeypatch.setattr(web_app, "ACCOUNTS_PATH", app_data / "accounts.json")
    monkeypatch.setattr(web_app, "DB_PATH", app_data / "tasks.sqlite3")

    store = web_app.LocalStore()
    try:
        folder = store.create_workflow_folder("ps")
        workflow_id, saved_path, _ = store.save_workflow(
            "demo_shared.json",
            SAMPLE_WORKFLOW,
            remote_workflow_id="123456",
        )
        store.set_workflow_folder(workflow_id, folder["id"])

        assert saved_path.parent == shared_workflow_root / workflow_id
        assert (shared_library / "workflow-registry.json").is_file()
        assert (shared_library / "workflow-folders.json").is_file()
        assert not (app_data / "workflow-registry.json").exists()
        assert not (app_data / "workflow-folders.json").exists()
        assert not (app_data / "workflow").exists()
        assert (app_data / "tasks.sqlite3").is_file()

        # Re-reading through a second LocalStore pointing at a different DATA_ROOT
        # but the same WORKFLOW_ROOT must see the exact same workflow & folder.
        other_data = tmp_path / "desk-runtime"
        monkeypatch.setattr(web_app, "DATA_ROOT", other_data)
        monkeypatch.setattr(web_app, "OUTPUT_ROOT", other_data / "outputs")
        monkeypatch.setattr(web_app, "KEYS_PATH", other_data / "keys.json")
        monkeypatch.setattr(web_app, "ACCOUNTS_PATH", other_data / "accounts.json")
        monkeypatch.setattr(web_app, "DB_PATH", other_data / "tasks.sqlite3")

        other_store = web_app.LocalStore()
        try:
            workflows = other_store.workflows()
            assert [item["id"] for item in workflows] == [workflow_id]
            assert workflows[0]["folder_id"] == folder["id"]
            detail = other_store.workflow_detail(workflow_id)
            assert detail["record"]["id"] == workflow_id
            assert detail["workflow"]["2"]["inputs"]["text"] == "hello world"
            assert [item["name"] for item in other_store.workflow_folders()] == ["ps"]
        finally:
            other_store.close()
    finally:
        store.close()
