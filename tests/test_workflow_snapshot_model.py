import json

import pytest

import backend.app as web_app
from tests.test_app import _configure_web_paths


def test_library_save_creates_complete_three_file_package(tmp_path, monkeypatch):
    _configure_web_paths(tmp_path, monkeypatch)
    store = web_app.LocalStore()
    try:
        workflow_id, workflow_path, _ = store.save_workflow(
            "demo.json",
            json.dumps({"1": {"class_type": "SaveImage", "inputs": {}}}),
        )
        prompt_group_path = web_app.WORKFLOW_ROOT / f"{workflow_id}.prompt_group.json"
        registration_path = store._workflow_registry_entry_path(workflow_id)
        assert workflow_path.is_file()
        assert prompt_group_path.is_file()
        assert registration_path.is_file()
        registration = json.loads(registration_path.read_text(encoding="utf-8"))
        assert registration["workflow_file"] == f"workflows/{workflow_id}.json"
        assert registration["prompt_group_file"] == f"workflows/{workflow_id}.prompt_group.json"
        assert json.loads(prompt_group_path.read_text(encoding="utf-8"))["items"] == []
    finally:
        store._db.close()


def test_library_save_prunes_manual_config_for_bypassed_node(tmp_path, monkeypatch):
    _configure_web_paths(tmp_path, monkeypatch)
    store = web_app.LocalStore()
    try:
        workflow = {
            "1": {"class_type": "CLIPTextEncode", "inputs": {"text": "保留"}},
        }
        input_config = {
            "mode": "manual",
            "items": [
                {"id": "97:steps", "node_id": "97", "field": "steps", "kind": "number"},
                {"id": "1:text", "node_id": "1", "field": "text", "kind": "text"},
            ],
        }
        workflow_id, _, _ = store.save_workflow(
            "bypassed.json", json.dumps(workflow), input_config=input_config,
        )
        saved_items = store.workflow_record(workflow_id)["input_config"]["items"]
        assert [item["id"] for item in saved_items] == ["1:text"]
    finally:
        store._db.close()


def test_replacement_migrates_active_telegram_reference_before_retiring_old_package(tmp_path, monkeypatch):
    _configure_web_paths(tmp_path, monkeypatch)
    store = web_app.LocalStore()
    try:
        account = store.add_account("账号", "cn")
        workflow = {
            "1": {"class_type": "LoadImage", "inputs": {"image": "input.png"}},
            "2": {"class_type": "SaveImage", "inputs": {"images": ["1", 0]}},
        }
        old_id, _, _ = store.save_workflow(
            "old.json", json.dumps(workflow), account_id=account["id"], remote_workflow_id="1"
        )
        store.set_telegram_settings("token", "1", False)
        store.set_telegram_inbound_settings(old_id, False)
        result = store.replace_workflow(
            old_id,
            "new.json",
            json.dumps(workflow),
            account_id=account["id"],
            remote_workflow_id="2",
        )
        new_id = result["record"]["id"]
        assert new_id != old_id
        assert store._read_json_file()["telegram_inbound_workflow_id"] == new_id
        assert store.workflow_record(new_id)["name"] == "new.json"
        with pytest.raises(web_app.RhCliError) as excinfo:
            store.workflow_record(old_id)
        assert excinfo.value.code == "WORKFLOW_NOT_FOUND"
    finally:
        store._db.close()


def test_direct_delete_rejects_active_reference(tmp_path, monkeypatch):
    _configure_web_paths(tmp_path, monkeypatch)
    store = web_app.LocalStore()
    try:
        workflow_id, _, _ = store.save_workflow(
            "active.json",
            json.dumps({"1": {"class_type": "LoadImage", "inputs": {"image": "x.png"}}}),
        )
        store.set_telegram_settings("token", "1", False)
        store.set_telegram_inbound_settings(workflow_id, False)
        with pytest.raises(web_app.RhCliError) as excinfo:
            store.delete_workflow(workflow_id)
        assert excinfo.value.code == "WORKFLOW_REFERENCED"
        assert store.workflow_record(workflow_id)["id"] == workflow_id
    finally:
        store._db.close()


def test_task_snapshot_survives_library_replacement(tmp_path, monkeypatch):
    _configure_web_paths(tmp_path, monkeypatch)
    store = web_app.LocalStore()
    manager = web_app.TaskManager(store)
    try:
        workflow = {"1": {"class_type": "SaveImage", "inputs": {}}}
        old_id, _, _ = store.save_workflow("old.json", json.dumps(workflow), remote_workflow_id="1")
        task = manager.submit_task(
            old_id,
            {},
            {},
            None,
            None,
            remote_workflow_id="1",
            workflow_data=workflow,
            workflow_name="old.json",
        )
        store.replace_workflow(old_id, "new.json", json.dumps(workflow), remote_workflow_id="2")
        loaded = store.load_task_workflow(task["id"])
        assert loaded["workflow"] == workflow
        assert loaded["task"]["registered_workflow_id"] == old_id
        assert loaded["workflow_path"].endswith("workflow_api.json")
    finally:
        manager.close()
        store._db.close()


@pytest.mark.parametrize("media_edit", ["added", "removed"])
def test_qwen_history_resubmission_preserves_edited_snapshot(tmp_path, monkeypatch, media_edit):
    _configure_web_paths(tmp_path, monkeypatch)
    store = web_app.LocalStore()
    manager = web_app.TaskManager(store)
    image = tmp_path / "reference.png"
    image.write_bytes(b"local-reference")
    library_workflow = {
        "485": {"class_type": "TextEncodeQwenImage21", "inputs": {"prompt": "original"}},
        "7": {"class_type": "RandomNoise", "inputs": {"noise_seed": 0, "mode": "fixed"}},
    }
    if media_edit == "removed":
        library_workflow["470"] = {"class_type": "LoadImage", "inputs": {"image": "original.png"}}
        library_workflow["485"]["inputs"]["images.image_1"] = ["470", 0]
    snapshot = {
        "485": {"class_type": "TextEncodeQwenImage21", "inputs": {"prompt": "saved prompt"}},
        "7": {"class_type": "RandomNoise", "inputs": {"noise_seed": 42, "mode": "fixed"}},
    }
    files = {}
    config = {"mode": "manual", "items": [{"id": "485:prompt", "kind": "prompt"}]}
    if media_edit == "added":
        snapshot["523"] = {"class_type": "LoadImage", "inputs": {"image": str(image)}}
        snapshot["485"]["inputs"]["images.image_1"] = ["523", 0]
        files["523:image"] = str(image)
        config["items"].append({"id": "523:image", "kind": "file", "required": True})
    try:
        workflow_id, library_path, _ = store.save_workflow(
            "qwen.json", json.dumps(library_workflow), remote_workflow_id="123456",
        )
        library_before = library_path.read_bytes()
        original = manager.submit_task(
            workflow_id, files, {"485:prompt": "saved prompt"}, None, None,
            remote_workflow_id="123456", workflow_data=snapshot,
            workflow_input_config=config, random_noise={"7": {"seed": 42, "mode": "fixed"}},
        )
        original_path = store.task_snapshot_path(original)
        snapshot_before = original_path.read_bytes()
        loaded = store.load_task_replay(original["id"])
        saved_task = loaded["task"]
        replay = manager.submit_task(
            loaded["workflow_id"], saved_task["files"], saved_task["prompts"], None, None,
            remote_workflow_id=saved_task["remote_workflow_id"],
            workflow_data=loaded["workflow"], workflow_input_config=loaded["input_config"],
            random_noise=saved_task["random_noise"], resolution=saved_task["resolution"],
            custom_inputs=saved_task["custom_inputs"], bypassed_nodes=saved_task["bypassed_nodes"],
        )
        replay_snapshot = json.loads(store.task_snapshot_path(replay).read_text(encoding="utf-8"))
        assert replay_snapshot == loaded["workflow"]
        assert replay["files"] == files
        assert replay["input_config"] == loaded["input_config"]
        assert replay["random_noise"] == saved_task["random_noise"]
        assert replay["registered_workflow_id"] == workflow_id
        assert library_path.read_bytes() == library_before
        assert original_path.read_bytes() == snapshot_before
    finally:
        manager.close()
        store._db.close()


def test_legacy_field_config_merges_same_node_fields_and_expands_all_node_params():
    workflow = {
        "2": {
            "class_type": "KSampler",
            "_meta": {"title": "采样器"},
            "inputs": {"steps": 20, "cfg": 7.0, "denoise": 1.0, "model": ["1", 0]},
        },
        "10": {
            "class_type": "LoadImage",
            "_meta": {"title": "人物参考图"},
            "inputs": {"image": "portrait.png"},
        },
    }
    legacy = {
        "mode": "manual",
        "items": [
            {"id": "2:steps", "node_id": "2", "field": "steps", "label": "步数", "kind": "number", "required": True},
            {"id": "10:image", "node_id": "10", "field": "image", "label": "人物参考图 · image", "kind": "file", "required": True},
            {"id": "2:cfg", "node_id": "2", "field": "cfg", "label": "引导强度", "kind": "number", "required": False},
        ],
    }

    normalized = web_app.normalize_workflow_input_config(workflow, legacy)
    assert normalized["version"] == 2
    assert [node["node_id"] for node in normalized["nodes"]] == ["2", "10"]
    assert normalized["nodes"][0]["label"] == "采样器"
    assert normalized["nodes"][1]["label"] == "人物参考图"
    assert [item["id"] for item in normalized["items"]] == ["2:steps", "2:cfg", "2:denoise", "10:image"]
    assert normalized["items"][0]["required"] is True
    assert normalized["items"][1]["required"] is False
    assert normalized["items"][2]["required"] is False

    analysis = web_app.configured_workflow_analysis(workflow, normalized)
    assert [item["id"] for item in analysis["custom_inputs"]] == ["2:steps", "2:cfg", "2:denoise"]
    assert [item["id"] for item in analysis["file_inputs"]] == ["10:image"]
    assert [node["node_id"] for node in analysis["input_nodes"]] == ["2", "10"]


def test_store_startup_auto_migrates_legacy_library_input_configs_idempotently(tmp_path, monkeypatch):
    _configure_web_paths(tmp_path, monkeypatch)
    store = web_app.LocalStore()
    try:
        workflow = {
            "79": {
                "class_type": "KSampler",
                "_meta": {"title": "采样器"},
                "inputs": {"steps": 25, "cfg": 6.5, "sampler_name": "euler"},
            }
        }
        workflow_id, _, _ = store.save_workflow("legacy_sampler.json", json.dumps(workflow))
        # Simulate an older on-disk manifest written before node-level v2 existed.
        entry_path = store._workflow_registry_entry_path(workflow_id)
        raw_entry = json.loads(entry_path.read_text(encoding="utf-8"))
        raw_entry["input_config"] = {
            "mode": "manual",
            "items": [
                {"id": "79:steps", "node_id": "79", "field": "steps", "label": "采样步数", "kind": "number", "required": False},
                {"id": "79:cfg", "node_id": "79", "field": "cfg", "label": "CFG", "kind": "number", "required": False},
            ],
        }
        entry_path.write_text(json.dumps(raw_entry, ensure_ascii=False, indent=2), encoding="utf-8")
    finally:
        store._db.close()

    migrated_store = web_app.LocalStore()
    try:
        record = migrated_store.workflow_record(workflow_id)
        config = record["input_config"]
        assert config["version"] == 2
        assert [node["node_id"] for node in config["nodes"]] == ["79"]
        assert [item["id"] for item in config["items"]] == ["79:steps", "79:cfg", "79:sampler_name"]
        on_disk = json.loads(migrated_store._workflow_registry_entry_path(workflow_id).read_text(encoding="utf-8"))
        assert on_disk["input_config"]["version"] == 2
        assert len(on_disk["input_config"]["nodes"]) == 1
    finally:
        migrated_store._db.close()


def test_node_level_config_preserves_telegram_inbound_on_multi_field_video_node():
    workflow = {
        "114": {
            "class_type": "VHS_LoadVideo",
            "_meta": {"title": "Load Video"},
            "inputs": {
                "video": "clip.mp4",
                "force_rate": 0,
                "force_size": "Disabled",
                "custom_width": 512,
                "custom_height": 512,
            },
        },
        "9": {
            "class_type": "RandomNoise",
            "_meta": {"title": "RandomNoise"},
            "inputs": {"noise_seed": 1, "mode": "randomize"},
        },
    }
    config = {
        "mode": "manual",
        "nodes": [
            {"node_id": "114", "label": "源视频", "required": True},
            {"node_id": "9", "label": "随机种子", "required": False},
        ],
    }
    normalized = web_app.normalize_workflow_input_config(workflow, config)
    file_input = web_app.telegram_inbound_file_input(
        {"workflow": workflow, "record": {"input_config": normalized}},
        "video",
    )
    assert file_input["id"] == "114:video"
    analysis = web_app.configured_workflow_analysis(workflow, normalized)
    assert [item["id"] for item in analysis["file_inputs"]] == ["114:video"]
    assert [item["id"] for item in analysis["custom_inputs"]] == [
        "114:force_rate",
        "114:force_size",
        "114:custom_width",
        "114:custom_height",
    ]
    assert all(not item["required"] for item in analysis["custom_inputs"])
