from __future__ import annotations

import json
import subprocess
import threading
import time
from pathlib import Path

import pytest

from backend.telegram import (
    TelegramNotifier,
    TelegramRequestNotSentError,
    TelegramRequestOutcomeUnknownError,
)


class FakeStore:
    def __init__(self, data: dict | None = None, task: dict | None = None) -> None:
        self.data = data or {}
        self._sent: set[tuple[str, str]] = set()
        self._deliveries: dict[tuple[str, str], dict[str, object]] = {}
        self._delivery_lock = threading.Lock()
        self._task = task or {"workflow_name": "测试工作流"}

    def _read_json_file(self) -> dict:
        return dict(self.data)

    def task(self, task_id: str) -> dict:
        return {"id": task_id, **self._task}

    def telegram_delivery_sent(self, task_id: str, delivery_key: str) -> bool:
        return (task_id, delivery_key) in self._sent

    def mark_telegram_delivery_sent(self, task_id: str, delivery_key: str) -> None:
        self._sent.add((task_id, delivery_key))

    def claim_telegram_delivery(self, task_id, delivery_key, claim_id, *, lease_ms, allow_unknown=False):
        key = (task_id, delivery_key)
        now = int(time.time() * 1000)
        with self._delivery_lock:
            current = self._deliveries.get(key)
            if current:
                status = current["status"]
                if status == "sent":
                    return False
                if status == "unknown" and not allow_unknown:
                    return False
                if status == "sending" and int(current["claim_until"]) > now:
                    return False
            self._deliveries[key] = {
                "status": "sending",
                "claimed_by": claim_id,
                "claim_until": now + int(lease_ms),
                "attempts": int(current["attempts"]) + 1 if current else 1,
            }
            return True

    def finish_telegram_delivery(self, task_id, delivery_key, claim_id, status, error=""):
        key = (task_id, delivery_key)
        with self._delivery_lock:
            current = self._deliveries.get(key)
            if current and current.get("status") == "sending" and current.get("claimed_by") == claim_id:
                self._deliveries[key] = {
                    **current,
                    "status": status,
                    "claimed_by": "",
                    "claim_until": 0,
                    "error": error,
                }


def test_telegram_settings_never_exposes_bot_token():
    store = FakeStore({"telegram_bot_token": "123456:secret-token", "telegram_chat_id": "-1001", "telegram_enabled": True})

    settings = TelegramNotifier(store).settings()

    assert settings["configured"] is True
    assert settings["enabled"] is True
    assert settings["chat_id"] == "-1001"
    assert "123456:secret-token" not in str(settings)


def test_telegram_settings_split_push_and_inbound_chat_ids():
    store = FakeStore(
        {
            "telegram_bot_token": "123456:secret-token",
            "telegram_push_chat_id": "5468961835",
            "telegram_inbound_chat_id": "*, -1002",
            "telegram_enabled": True,
        }
    )

    settings = TelegramNotifier(store).settings()

    assert settings["push_chat_id"] == "5468961835"
    assert settings["push_chat_ids"] == ["5468961835"]
    assert settings["inbound_chat_id"] == "*, -1002"
    assert settings["inbound_chat_ids"] == ["*", "-1002"]
    assert settings["inbound_any_chat"] is True
    assert settings["push_configured"] is True
    assert settings["inbound_configured"] is True


def test_parse_chat_ids_trims_deduplicates_and_accepts_chinese_comma():
    assert TelegramNotifier.parse_chat_ids(" -1001，-1002, -1001, @channel ") == ["-1001", "-1002", "@channel"]


def test_chat_id_allowed_accepts_wildcard_for_any_chat():
    assert TelegramNotifier.chat_id_allowed("*", "-1009876543210") is True
    assert TelegramNotifier.chat_id_allowed("5468961835", "-1009876543210") is False


def test_notify_task_routes_media_and_deduplicates(tmp_path: Path):
    output = tmp_path / "result.png"
    output.write_bytes(b"png")
    store = FakeStore(
        {"telegram_bot_token": "123456:secret-token", "telegram_chat_id": "-1001", "telegram_enabled": True}
    )
    notifier = TelegramNotifier(store)
    calls: list[tuple[str, dict, Path | None]] = []

    def fake_api_call(token, method, fields, file_field="", file_path=None):
        calls.append((method, {"file_field": file_field, **fields}, file_path))
        return {"ok": True}

    notifier._api_call = fake_api_call  # type: ignore[method-assign]
    saved = [{"kind": "file", "path": str(output), "name": "result.png", "mime": "image/png"}]

    assert notifier.notify_task("task-1", saved) == {"status": "sent", "sent": 1, "failed": 0}
    assert notifier.notify_task("task-1", saved) == {"status": "sent", "sent": 0, "failed": 0}
    assert calls[0][0] == "sendPhoto"
    assert calls[0][1]["file_field"] == "photo"
    assert calls[0][2] == output.resolve()
    assert calls[0][1]["caption"] == "测试工作流 · task-1"


def test_notify_task_sends_each_output_to_each_chat_and_deduplicates(tmp_path: Path):
    output = tmp_path / "result.png"
    output.write_bytes(b"png")
    store = FakeStore(
        {
            "telegram_bot_token": "123456:secret-token",
            "telegram_chat_id": "-1001, -1002",
            "telegram_enabled": True,
        }
    )
    notifier = TelegramNotifier(store)
    calls: list[str] = []
    notifier._api_call = lambda token, method, fields, file_field="", file_path=None: (calls.append(fields["chat_id"]) or {"ok": True})  # type: ignore[method-assign]
    saved = [{"kind": "file", "path": str(output), "name": "result.png", "mime": "image/png"}]

    assert notifier.notify_task("task-1", saved) == {"status": "sent", "sent": 2, "failed": 0}
    assert notifier.notify_task("task-1", saved) == {"status": "sent", "sent": 0, "failed": 0}
    assert calls == ["-1001", "-1002"]


def test_notify_task_can_target_a_selected_subset_of_configured_chats(tmp_path: Path):
    output = tmp_path / "result.png"
    output.write_bytes(b"png")
    store = FakeStore(
        {
            "telegram_bot_token": "123456:secret-token",
            "telegram_chat_id": "-1001, -1002, -1003",
            "telegram_enabled": True,
        }
    )
    notifier = TelegramNotifier(store)
    calls: list[str] = []
    notifier._api_call = lambda token, method, fields, file_field="", file_path=None: (calls.append(fields["chat_id"]) or {"ok": True})  # type: ignore[method-assign]
    saved = [{"kind": "file", "path": str(output), "name": "result.png", "mime": "image/png"}]

    assert notifier.notify_task("task-1", saved, force=True, chat_ids=["-1003", "-1001"]) == {"status": "sent", "sent": 2, "failed": 0}
    assert calls == ["-1003", "-1001"]


def test_test_connection_sends_to_each_configured_chat():
    store = FakeStore({"telegram_bot_token": "token", "telegram_chat_id": "-1001, -1002"})
    notifier = TelegramNotifier(store)
    calls: list[str] = []
    notifier._api_call = lambda token, method, fields, file_field="", file_path=None: (calls.append(fields["chat_id"]) or {"ok": True})  # type: ignore[method-assign]

    result = notifier.test_connection()

    assert result["ok"] is True
    assert "2 个" in result["message"]
    assert calls == ["-1001", "-1002"]


def test_disabled_telegram_does_not_send():
    store = FakeStore({"telegram_bot_token": "token", "telegram_chat_id": "chat", "telegram_enabled": False})
    notifier = TelegramNotifier(store)
    notifier._api_call = lambda *args, **kwargs: (_ for _ in ()).throw(AssertionError("should not send"))  # type: ignore[method-assign]

    assert notifier.notify_task("task-1", []) == {"status": "disabled", "sent": 0, "failed": 0}


def test_telegram_inbound_output_sends_when_auto_push_is_disabled_and_deduplicates(tmp_path: Path):
    output = tmp_path / "result.mp4"
    output.write_bytes(b"mp4")
    store = FakeStore(
        {
            "telegram_bot_token": "123456:secret-token",
            "telegram_chat_id": "-1001",
            "telegram_enabled": False,
        },
        task={"workflow_name": "入站工作流", "submission_source": "telegram"},
    )
    notifier = TelegramNotifier(store)
    calls: list[str] = []
    notifier._api_call = lambda token, method, fields, file_field="", file_path=None: (calls.append(method) or {"ok": True})  # type: ignore[method-assign]
    saved = [{"kind": "file", "path": str(output), "name": "result.mp4", "mime": "video/mp4"}]

    assert notifier.notify_task("task-telegram", saved) == {"status": "sent", "sent": 1, "failed": 0}
    store.data["telegram_enabled"] = True
    assert notifier.notify_task("task-telegram", saved) == {"status": "sent", "sent": 0, "failed": 0}
    assert calls == ["sendVideo"]


def test_manual_telegram_upload_can_send_when_automatic_push_is_disabled(tmp_path: Path):
    output = tmp_path / "result.png"
    output.write_bytes(b"png")
    store = FakeStore(
        {"telegram_bot_token": "123456:secret-token", "telegram_chat_id": "-1001", "telegram_enabled": False}
    )
    notifier = TelegramNotifier(store)
    calls: list[str] = []
    notifier._api_call = lambda token, method, fields, file_field="", file_path=None: (calls.append(method) or {"ok": True})  # type: ignore[method-assign]

    saved = [{"kind": "file", "path": str(output), "name": "result.png", "mime": "image/png"}]

    assert notifier.notify_task("task-1", saved, force=True)["sent"] == 1
    assert calls == ["sendPhoto"]


def test_single_manual_output_keeps_original_output_index_for_deduplication(tmp_path: Path):
    first = tmp_path / "first.png"
    second = tmp_path / "second.png"
    first.write_bytes(b"first")
    second.write_bytes(b"second")
    store = FakeStore({"telegram_bot_token": "123456:secret-token", "telegram_chat_id": "-1001"})
    notifier = TelegramNotifier(store)
    calls: list[Path | None] = []
    notifier._api_call = lambda token, method, fields, file_field="", file_path=None: (calls.append(file_path) or {"ok": True})  # type: ignore[method-assign]

    outputs = [
        {"kind": "file", "path": str(first), "name": "first.png", "mime": "image/png"},
        {"kind": "file", "path": str(second), "name": "second.png", "mime": "image/png"},
    ]

    assert notifier.notify_task("task-1", [outputs[1]], force=True, output_indices=[1])["sent"] == 1
    assert notifier.notify_task("task-1", outputs, force=True)["sent"] == 1
    assert calls == [second.resolve(), first.resolve()]


def test_concurrent_notifiers_claim_one_delivery_only(tmp_path: Path):
    output = tmp_path / "result.png"
    output.write_bytes(b"png")
    store = FakeStore({"telegram_bot_token": "token", "telegram_chat_id": "chat", "telegram_enabled": True})
    first = TelegramNotifier(store)
    second = TelegramNotifier(store)
    started = threading.Event()
    release = threading.Event()
    calls: list[Path | None] = []

    def fake_api(token, method, fields, file_field="", file_path=None):
        calls.append(file_path)
        started.set()
        assert release.wait(2)
        return {"ok": True}

    first._api_call = fake_api  # type: ignore[method-assign]
    second._api_call = fake_api  # type: ignore[method-assign]
    saved = [{"kind": "file", "path": str(output), "name": "result.png", "mime": "image/png"}]
    result: dict[str, dict] = {}

    worker = threading.Thread(target=lambda: result.setdefault("first", first.notify_task("task-1", saved)))
    worker.start()
    assert started.wait(1)
    result["second"] = second.notify_task("task-1", saved)
    release.set()
    worker.join(timeout=2)

    assert result["first"] == {"status": "sent", "sent": 1, "failed": 0}
    assert result["second"] == {"status": "sent", "sent": 0, "failed": 0}
    assert calls == [output.resolve()]


def test_not_sent_request_is_retried_but_unknown_outcome_is_not(monkeypatch, tmp_path: Path):
    monkeypatch.setattr("backend.telegram.time.sleep", lambda _seconds: None)
    output = tmp_path / "result.png"
    output.write_bytes(b"png")
    saved = [{"kind": "file", "path": str(output), "name": "result.png", "mime": "image/png"}]

    retry_store = FakeStore({"telegram_bot_token": "token", "telegram_chat_id": "chat", "telegram_enabled": True})
    retry_notifier = TelegramNotifier(retry_store)
    retry_calls = 0

    def retryable_api(*_args, **_kwargs):
        nonlocal retry_calls
        retry_calls += 1
        if retry_calls == 1:
            raise TelegramRequestNotSentError("not sent")
        return {"ok": True}

    retry_notifier._api_call = retryable_api  # type: ignore[method-assign]
    assert retry_notifier.notify_task("task-retry", saved) == {"status": "sent", "sent": 1, "failed": 0}
    assert retry_calls == 2

    unknown_store = FakeStore({"telegram_bot_token": "token", "telegram_chat_id": "chat", "telegram_enabled": True})
    unknown_notifier = TelegramNotifier(unknown_store)
    unknown_calls = 0

    def unknown_api(*_args, **_kwargs):
        nonlocal unknown_calls
        unknown_calls += 1
        raise TelegramRequestOutcomeUnknownError("unknown")

    unknown_notifier._api_call = unknown_api  # type: ignore[method-assign]
    assert unknown_notifier.notify_task("task-unknown", saved) == {"status": "partial", "sent": 0, "failed": 1}
    assert unknown_notifier.notify_task("task-unknown", saved)["sent"] == 0
    assert unknown_calls == 1


def test_image_file_reference_prefers_full_resolution_photo():
    reference = TelegramNotifier.image_file_reference(
        {
            "message": {
                "photo": [
                    {"file_id": "small", "width": 320, "height": 320},
                    {"file_id": "large", "width": 1280, "height": 1280},
                ]
            }
        }
    )

    assert reference == {"file_id": "large", "name": "telegram-photo.jpg", "mime": "image/jpeg"}


def test_image_file_reference_accepts_image_document_and_ignores_video():
    notifier = TelegramNotifier(FakeStore())

    assert notifier.image_file_reference({"message": {"document": {"file_id": "image", "file_name": "input.png"}}}) == {
        "file_id": "image",
        "name": "input.png",
        "mime": "image/*",
    }
    assert notifier.image_file_reference({"message": {"document": {"file_id": "video", "mime_type": "video/mp4"}}}) is None


def test_poll_updates_requests_messages_and_callback_queries():
    store = FakeStore({"telegram_bot_token": "token", "telegram_chat_id": "chat"})
    notifier = TelegramNotifier(store)
    calls = []

    def fake_api_get(token, method, params):
        calls.append(params)
        return {"ok": True, "result": []}

    notifier._api_get = fake_api_get  # type: ignore[method-assign]

    assert notifier.poll_updates(7) == []
    assert '"message","callback_query"' in calls[0]["allowed_updates"]
    assert calls[0]["offset"] == 7


def test_send_message_serializes_inline_keyboard():
    store = FakeStore({"telegram_bot_token": "token", "telegram_chat_id": "chat"})
    notifier = TelegramNotifier(store)
    calls = []
    notifier._api_call = lambda token, method, fields, file_field="", file_path=None: (calls.append((method, fields)) or {"ok": True})  # type: ignore[method-assign]

    notifier.send_message(
        "请选择",
        reply_markup={"inline_keyboard": [[{"text": "工作流 A", "callback_data": "rh_switch:wf_a"}]]},
    )

    assert calls[0][0] == "sendMessage"
    assert json.loads(calls[0][1]["reply_markup"])["inline_keyboard"][0][0]["callback_data"] == "rh_switch:wf_a"


def _make_test_video(path: Path, *extra_args: str, input_spec: str = "testsrc2=s=720x1280:d=2") -> None:
    ffmpeg = TelegramNotifier._find_binary("ffmpeg")
    if not ffmpeg:
        pytest.skip("ffmpeg is required for video metadata tests")
    subprocess.run(
        [
            ffmpeg,
            "-hide_banner",
            "-loglevel",
            "error",
            "-y",
            "-f",
            "lavfi",
            "-i",
            input_spec,
            *extra_args,
            "-c:v",
            "libx264",
            "-pix_fmt",
            "yuv420p",
            str(path),
        ],
        check=True,
    )


def _probe_image_size(tmp_path: Path, data: bytes) -> tuple[int, int]:
    ffprobe = TelegramNotifier._find_binary("ffprobe")
    assert ffprobe is not None
    image_path = tmp_path / "probed_thumb.jpg"
    image_path.write_bytes(data)
    result = subprocess.run(
        [
            ffprobe,
            "-v",
            "error",
            "-select_streams",
            "v:0",
            "-show_entries",
            "stream=width,height",
            "-of",
            "csv=p=0:s=x",
            str(image_path),
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    width_text, _, height_text = result.stdout.strip().partition("x")
    return int(width_text), int(height_text)


def test_send_video_includes_dimensions_duration_streaming_and_proportional_thumbnail(tmp_path: Path):
    video = tmp_path / "portrait.mp4"
    _make_test_video(video, input_spec="testsrc2=s=720x1280:d=2")
    store = FakeStore({"telegram_bot_token": "token", "telegram_chat_id": "-1001", "telegram_enabled": True})
    notifier = TelegramNotifier(store)
    calls: list[tuple[str, dict[str, str], Path | None, dict[str, tuple[str, str, bytes]] | None]] = []

    def fake_api_call(token, method, fields, file_field="", file_path=None, extra_files=None):
        calls.append((method, dict(fields), file_path, extra_files))
        return {"ok": True}

    notifier._api_call = fake_api_call  # type: ignore[method-assign]
    saved = [{"kind": "file", "path": str(video), "name": "portrait.mp4", "mime": "video/mp4"}]

    assert notifier.notify_task("task-video", saved) == {"status": "sent", "sent": 1, "failed": 0}
    assert len(calls) == 1
    method, fields, file_path, extra_files = calls[0]
    assert method == "sendVideo"
    assert file_path == video.resolve()
    assert fields["width"] == "720"
    assert fields["height"] == "1280"
    assert fields["duration"] == "2"
    assert fields["supports_streaming"] == "true"
    assert fields["thumbnail"] == "attach://video_thumbnail"
    assert extra_files is not None and "video_thumbnail" in extra_files
    thumb_name, thumb_mime, thumb_bytes = extra_files["video_thumbnail"]
    assert thumb_name == "thumbnail.jpg"
    assert thumb_mime == "image/jpeg"
    assert thumb_bytes.startswith(b"\xff\xd8") and thumb_bytes.endswith(b"\xff\xd9")
    assert len(thumb_bytes) <= TelegramNotifier.MAX_VIDEO_THUMBNAIL_BYTES
    assert _probe_image_size(tmp_path, thumb_bytes) == (180, 320)


def test_send_video_respects_rotation_and_non_square_sar(tmp_path: Path):
    ffmpeg = TelegramNotifier._find_binary("ffmpeg")
    if not ffmpeg:
        pytest.skip("ffmpeg is required for video metadata tests")
    raw_landscape = tmp_path / "raw_landscape.mp4"
    _make_test_video(raw_landscape, input_spec="testsrc2=s=1280x720:d=1.4")
    rotated = tmp_path / "rotated.mp4"
    subprocess.run(
        [
            ffmpeg,
            "-hide_banner",
            "-loglevel",
            "error",
            "-y",
            "-display_rotation:v:0",
            "90",
            "-i",
            str(raw_landscape),
            "-c",
            "copy",
            str(rotated),
        ],
        check=True,
    )
    anamorphic = tmp_path / "anamorphic.mp4"
    _make_test_video(anamorphic, "-vf", "setsar=32/27", input_spec="testsrc2=s=720x480:d=1.2")

    rotated_fields, rotated_files = TelegramNotifier._video_upload_payload(rotated, {"mime": "video/mp4"})
    assert rotated_fields["width"] == "720"
    assert rotated_fields["height"] == "1280"
    assert rotated_fields["duration"] == "1"
    assert _probe_image_size(tmp_path, rotated_files["video_thumbnail"][2]) == (180, 320)

    sar_fields, sar_files = TelegramNotifier._video_upload_payload(anamorphic, {"mime": "video/mp4"})
    assert sar_fields["width"] == "853"
    assert sar_fields["height"] == "480"
    assert _probe_image_size(tmp_path, sar_files["video_thumbnail"][2]) == (320, 180)


def test_probe_video_metadata_mp4_fallback_without_ffprobe(monkeypatch, tmp_path: Path):
    ffmpeg = TelegramNotifier._find_binary("ffmpeg")
    if not ffmpeg:
        pytest.skip("ffmpeg is required for video metadata tests")
    portrait = tmp_path / "portrait_moov_end.mp4"
    _make_test_video(portrait, input_spec="testsrc2=s=720x1280:d=2")
    raw_landscape = tmp_path / "landscape.mp4"
    _make_test_video(raw_landscape, input_spec="testsrc2=s=1280x720:d=2")
    rotated = tmp_path / "rotated_fallback.mp4"
    subprocess.run(
        [
            ffmpeg,
            "-hide_banner",
            "-loglevel",
            "error",
            "-y",
            "-display_rotation:v:0",
            "90",
            "-i",
            str(raw_landscape),
            "-c",
            "copy",
            str(rotated),
        ],
        check=True,
    )

    monkeypatch.setattr(TelegramNotifier, "_find_binary", staticmethod(lambda _name: None))

    store = FakeStore({"telegram_bot_token": "token", "telegram_chat_id": "-1001", "telegram_enabled": True})
    notifier = TelegramNotifier(store)
    captured: list[dict[str, str]] = []
    notifier._api_call = lambda token, method, fields, file_field="", file_path=None: (captured.append(dict(fields)) or {"ok": True})  # type: ignore[method-assign]

    saved = [
        {"kind": "file", "path": str(portrait), "name": portrait.name, "mime": "video/mp4"},
        {"kind": "file", "path": str(rotated), "name": rotated.name, "mime": "video/mp4"},
    ]
    assert notifier.notify_task("task-fallback", saved) == {"status": "sent", "sent": 2, "failed": 0}
    assert len(captured) == 2
    for fields in captured:
        assert fields["width"] == "720"
        assert fields["height"] == "1280"
        assert fields["duration"] == "2"
        assert fields["supports_streaming"] == "true"
        assert "thumbnail" not in fields


def test_api_call_encodes_video_metadata_and_thumbnail_multipart(monkeypatch, tmp_path: Path):
    video = tmp_path / "clip.mp4"
    video.write_bytes(b"FAKE-VIDEO-BYTES")
    thumb_bytes = b"\xff\xd8FAKE-JPEG\xff\xd9"
    sent_state: dict[str, object] = {}

    class FakeResponse:
        def read(self, _limit: int = -1) -> bytes:
            return json.dumps({"ok": True, "result": {}}).encode("utf-8")

    class FakeHTTPSConnection:
        def __init__(self, host: str, timeout: int = 60) -> None:
            sent_state["host"] = host
            sent_state["timeout"] = timeout
            self.headers: dict[str, str] = {}
            self.body = bytearray()

        def putrequest(self, verb: str, path: str) -> None:
            sent_state["verb"] = verb
            sent_state["path"] = path

        def putheader(self, name: str, value: str) -> None:
            self.headers[name] = value

        def endheaders(self) -> None:
            sent_state["headers"] = dict(self.headers)

        def send(self, data: bytes) -> None:
            self.body.extend(data)

        def getresponse(self) -> FakeResponse:
            sent_state["body"] = bytes(self.body)
            return FakeResponse()

        def close(self) -> None:
            pass

    monkeypatch.setattr("backend.telegram.http.client.HTTPSConnection", FakeHTTPSConnection)

    notifier = TelegramNotifier(FakeStore())
    payload = notifier._api_call(
        "bot-token",
        "sendVideo",
        {
            "chat_id": "-1001",
            "caption": "demo",
            "width": "720",
            "height": "1280",
            "duration": "5",
            "supports_streaming": "true",
            "thumbnail": "attach://video_thumbnail",
        },
        "video",
        video,
        extra_files={"video_thumbnail": ("thumbnail.jpg", "image/jpeg", thumb_bytes)},
    )

    assert payload["ok"] is True
    assert sent_state["timeout"] == 120
    headers = sent_state["headers"]
    body = sent_state["body"]
    assert isinstance(headers, dict) and isinstance(body, bytes)
    assert int(headers["Content-Length"]) == len(body)
    assert b'name="width"\r\n\r\n720\r\n' in body
    assert b'name="height"\r\n\r\n1280\r\n' in body
    assert b'name="duration"\r\n\r\n5\r\n' in body
    assert b'name="supports_streaming"\r\n\r\ntrue\r\n' in body
    assert b'name="thumbnail"\r\n\r\nattach://video_thumbnail\r\n' in body
    assert b'name="video_thumbnail"; filename="thumbnail.jpg"\r\nContent-Type: image/jpeg\r\n\r\n' + thumb_bytes + b"\r\n" in body
    assert b'name="video"; filename="clip.mp4"' in body
    assert b"FAKE-VIDEO-BYTES\r\n" in body
