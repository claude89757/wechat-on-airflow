"""Regression tests for WeChat gray quote-reply boxes, scroll-shift OCR jitter, and companion guardrails."""

from __future__ import annotations

import io
import subprocess
from pathlib import Path

from PIL import Image, ImageDraw

from wechat_bridge.companion import SYSTEM_PROMPT, CompanionAgent
from wechat_bridge.ledger import BridgeLedger
from wechat_bridge.matching import mentions_bot
from wechat_bridge.reader import (
    InboundReader,
    IncomingMessage,
    _align_visual_duplicates,
    visual_bubbles_to_messages,
)
from wechat_bridge.replies import ReplyService
from wechat_bridge.runtime import BridgeRuntime
from wechat_bridge.settings import BridgeSettings
from wechat_bridge.visual_chat import (
    OcrBox,
    chat_text_ocr_bounds,
    cluster_ocr_bubbles,
    parse_visual_chat_bubbles,
)

SCREEN = (1080, 2340)
CHAT_BG = (237, 237, 237)
INBOUND_WHITE = (255, 255, 255)
OUTGOING_GREEN = (149, 236, 105)
QUOTE_GRAY_E5 = (229, 229, 229)
QUOTE_GRAY_EA = (234, 234, 234)


def _png_bytes(image: Image.Image) -> bytes:
    buf = io.BytesIO()
    image.save(buf, format="PNG")
    return buf.getvalue()


def _make_group_quote_reply_image(quote_fill: tuple[int, int, int]) -> Image.Image:
    image = Image.new("RGB", SCREEN, CHAT_BG)
    draw = ImageDraw.Draw(image)
    # 吴尚Shawn's message (white bubble)
    draw.rounded_rectangle((190, 1410, 895, 1675), radius=16, fill=INBOUND_WHITE)
    # Tt's white bubble ("私聊小程序给我看下")
    draw.rounded_rectangle((190, 1930, 580, 2020), radius=16, fill=INBOUND_WHITE)
    # Gray quote-reply box directly below Tt's white bubble
    draw.rounded_rectangle((190, 2030, 895, 2155), radius=12, fill=quote_fill)
    return image


def test_gray_quote_box_is_stripped_and_does_not_trigger_mention():
    for quote_fill in (QUOTE_GRAY_E5, QUOTE_GRAY_EA):
        image = _make_group_quote_reply_image(quote_fill)
        lines = [
            OcrBox(text="吴尚Shawn", left=175, top=1360, right=340, bottom=1386),
            OcrBox(
                text="@Zacks老板，我充了咱们APP的年度会员，",
                left=204,
                top=1430,
                right=878,
                bottom=1474,
            ),
            OcrBox(
                text="前海运动公园能不能加监控?",
                left=204,
                top=1490,
                right=680,
                bottom=1534,
            ),
            OcrBox(text="Tt", left=175, top=1886, right=203, bottom=1909),
            OcrBox(text="私聊小程序给我看下", left=204, top=1950, right=560, bottom=1998),
            OcrBox(
                text="吴尚Shawn:@Zacks老板，我充了咱们",
                left=204,
                top=2042,
                right=880,
                bottom=2084,
            ),
            OcrBox(
                text="APP的年度会员，但是现在有一个场地..…",
                left=204,
                top=2092,
                right=870,
                bottom=2138,
            ),
        ]
        bubbles = cluster_ocr_bubbles(lines, screen_width=SCREEN[0], image=image)
        messages = visual_bubbles_to_messages(
            bubbles,
            chat_name="Zacks网球场预定小助手",
            received_at="2027-01-01T07:32:20Z",
            is_group=True,
            screen_width=SCREEN[0],
        )
        assert len(messages) == 2
        assert messages[0].sender == "吴尚Shawn"
        assert mentions_bot(messages[0].text, ("Zacks",))
        assert messages[1].sender == "Tt"
        assert messages[1].text == "私聊小程序给我看下"
        assert not mentions_bot(messages[1].text, ("Zacks",))


def test_parse_visual_chat_bubbles_ignores_gray_quote_box_with_fallback():
    image = _make_group_quote_reply_image(QUOTE_GRAY_E5)
    png = _png_bytes(image)
    crop_left, crop_top, _crop_right, _crop_bottom = chat_text_ocr_bounds(SCREEN[0], SCREEN[1])
    tsv = (
        "level\tpage_num\tblock_num\tpar_num\tline_num\tword_num\tleft\ttop\twidth\theight\tconf\ttext\n"
        f"5\t1\t1\t1\t1\t1\t{175 - crop_left}\t{1886 - crop_top}\t28\t23\t92\tTt\n"
        f"5\t1\t2\t1\t1\t1\t{204 - crop_left}\t{1950 - crop_top}\t356\t48\t92\t私聊小程序给我看下\n"
        f"5\t1\t3\t1\t1\t1\t{204 - crop_left}\t{2042 - crop_top}\t676\t42\t92\t吴尚Shawn:@Zacks老板，我充了咱们\n"
    )

    def fake_runner(*_args, **_kwargs) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(args=["tesseract"], returncode=0, stdout=tsv, stderr="")

    bubbles, _size = parse_visual_chat_bubbles(png, runner=fake_runner, media_regions=[])
    messages = visual_bubbles_to_messages(
        bubbles,
        chat_name="Zacks网球场预定小助手",
        received_at="2027-01-01T07:32:20Z",
        is_group=True,
        screen_width=SCREEN[0],
    )
    assert [(m.sender, m.text) for m in messages] == [("Tt", "私聊小程序给我看下")]
    assert not mentions_bot(messages[0].text, ("Zacks",))


def test_standalone_and_outgoing_gray_quote_boxes_never_become_inbound():
    image = Image.new("RGB", SCREEN, CHAT_BG)
    draw = ImageDraw.Draw(image)
    # Standalone quote box near top of viewport (parent bubble scrolled off)
    draw.rounded_rectangle((190, 260, 880, 360), radius=12, fill=QUOTE_GRAY_E5)
    # Outgoing green bubble + wide gray quote box below it
    draw.rounded_rectangle((540, 800, 920, 890), radius=16, fill=OUTGOING_GREEN)
    draw.rounded_rectangle((220, 900, 920, 995), radius=12, fill=QUOTE_GRAY_E5)

    lines = [
        OcrBox(text="吴尚Shawn:@Zacks 顶部的引用", left=204, top=280, right=860, bottom=330),
        OcrBox(text="好的我看看", left=560, top=820, right=890, bottom=868),
        OcrBox(text="Tt:@Zacks 我自己的引用回复", left=236, top=920, right=900, bottom=972),
    ]
    bubbles = cluster_ocr_bubbles(lines, screen_width=SCREEN[0], image=image)
    messages = visual_bubbles_to_messages(
        bubbles,
        chat_name="Zacks网球场预定小助手",
        received_at="2027-01-01T07:32:20Z",
        is_group=True,
        screen_width=SCREEN[0],
    )
    assert messages == []


def test_align_visual_duplicates_skips_scroll_shifted_ocr_jitter():
    previous = [
        {
            "text": "私聊小程序给我看下 吴尚Shawn:@Zacks老板，我充了咱们 APP的年度会员，但是现在有一个场地..…",
            "message_type": "text",
            "sender": "Tt",
            "left": 193,
            "top": 1946,
            "right": 884,
            "bottom": 2144,
        }
    ]
    shifted_jitter = IncomingMessage(
        chat_name="Zacks网球场预定小助手",
        sender="Tt",
        message_type="text",
        text="私聊小程序给我看下 吴尚Shawn:@Zacks老板，我充了咱们 APP的年度会员，但是现在有一个场地.….",
        received_at="2027-01-01T07:36:04Z",
        fingerprint="ocr:Zacks网球场预定小助手:193,1346,884,1547:jitter",
        is_group=True,
        mentioned_bot=True,
        left=193,
        top=1346,
        right=884,
        bottom=1547,
    )
    skipped = _align_visual_duplicates([shifted_jitter], previous, [])
    assert id(shifted_jitter) in skipped


def test_align_visual_duplicates_keeps_distinct_short_and_different_sender_messages():
    previous = [
        {
            "text": "2",
            "message_type": "text",
            "sender": "Tt",
            "left": 200,
            "top": 1940,
            "right": 260,
            "bottom": 1990,
        },
        {
            "text": "@Zacks老板，请问前海运动公园网球场能不能加监控?",
            "message_type": "text",
            "sender": "Alice",
            "left": 200,
            "top": 1500,
            "right": 860,
            "bottom": 1620,
        },
    ]
    short_new = IncomingMessage(
        chat_name="Tt",
        sender="Tt",
        message_type="text",
        text="3",
        received_at="2027-01-01T07:36:04Z",
        fingerprint="ocr:Tt:200,1940,260,1990:3",
        is_group=False,
        left=200,
        top=1940,
        right=260,
        bottom=1990,
    )
    different_sender = IncomingMessage(
        chat_name="Zacks网球场预定小助手",
        sender="Bob",
        message_type="text",
        text="@Zacks老板，请问前海运动公园网球场能不能加监控？",
        received_at="2027-01-01T07:36:04Z",
        fingerprint="ocr:Zacks网球场预定小助手:200,1400,860,1520:bob",
        is_group=True,
        mentioned_bot=True,
        left=200,
        top=1400,
        right=860,
        bottom=1520,
    )
    skipped = _align_visual_duplicates([short_new, different_sender], previous, [])
    assert id(short_new) not in skipped
    assert id(different_sender) not in skipped


def test_persist_does_not_reingest_scroll_shifted_ocr_jitter(tmp_path: Path):
    ledger_path = tmp_path / "ledger.sqlite3"
    ledger = BridgeLedger(ledger_path)
    settings = BridgeSettings(
        device_name="phone",
        appium_url="http://127.0.0.1:6002",
        allowlisted_chats=("Zacks网球场预定小助手",),
        group_prefixes=("Zacks",),
        self_display_names=("Zacks",),
        mention_names=("Zacks",),
        group_video_pair_window_seconds=180,
        ledger_path=ledger_path,
        media_dir=tmp_path / "media",
        lock_dir=tmp_path,
        sender_url="http://127.0.0.1:7001/v1/wechat/send",
        reply_token="reply-token",
        webhook_url="https://example.invalid/hook",
        webhook_secret="secret",
        drive_credentials_path="",
        drive_folder_id="",
        video_media_paths=("/sdcard/Movies/WeiXin",),
        poll_interval_seconds=15.0,
        max_lock_seconds=20.0,
        video_export_timeout_seconds=10.0,
        webhook_max_attempts=1,
        drive_max_attempts=1,
        cleanup_local_after_delivery=False,
        bind_host="127.0.0.1",
        bind_port=7002,
        http_timeout_seconds=5.0,
        companion_enabled=False,
    )
    reader = InboundReader(settings=settings, ledger=ledger)

    first = IncomingMessage(
        chat_name="Zacks网球场预定小助手",
        sender="Tt",
        message_type="text",
        text="@Zacks 老板帮忙看看这个场地能不能加监控..…",
        received_at="2027-01-01T07:32:20Z",
        fingerprint="ocr:Zacks网球场预定小助手:193,1946,884,2144:first",
        is_group=True,
        mentioned_bot=True,
        left=193,
        top=1946,
        right=884,
        bottom=2144,
    )
    second_shifted = IncomingMessage(
        chat_name="Zacks网球场预定小助手",
        sender="Tt",
        message_type="text",
        text="@Zacks 老板帮忙看看这个场地能不能加监控.….",
        received_at="2027-01-01T07:36:04Z",
        fingerprint="ocr:Zacks网球场预定小助手:193,1346,884,1547:second",
        is_group=True,
        mentioned_bot=True,
        left=193,
        top=1346,
        right=884,
        bottom=1547,
    )

    recorded_1 = reader.persist_messages([first])
    assert len(recorded_1) == 1
    recorded_2 = reader.persist_messages([second_shifted])
    assert recorded_2 == []


def test_companion_system_prompt_forbids_unexecutable_promises():
    assert "严禁冒充人工客服" in SYSTEM_PROMPT
    assert "私发小程序" in SYSTEM_PROMPT
    assert "代问技术团队" in SYSTEM_PROMPT
    assert "新增球场监控" in SYSTEM_PROMPT
    assert "退款" in SYSTEM_PROMPT
    assert "视频分析剪辑助手" in SYSTEM_PROMPT
    assert "群主本人回复" in SYSTEM_PROMPT


class _FakeSender:
    def __init__(self) -> None:
        self.calls: list[dict] = []

    def send(self, **kwargs):
        self.calls.append(kwargs)
        return {"success": True, "sent_count": len(kwargs["messages"])}

    def status(self, _idempotency_key: str, _payload_hash_value: str):
        return {"status": "not_found"}


class _FakeNotificationSurface:
    def __init__(self, messages: list[IncomingMessage]) -> None:
        self.messages = messages

    def collect(self, *_args, **_kwargs) -> list[IncomingMessage]:
        return list(self.messages)


class _FakeWorkerQueue:
    def __init__(self) -> None:
        self.enqueued: list[dict] = []

    def enqueue_task(self, payload: dict):
        self.enqueued.append(payload)
        return ("enqueued", {"task_id": "worker-task-1"})


def _build_group_policy_runtime(tmp_path: Path):
    ledger_path = tmp_path / "ledger.sqlite3"
    settings = BridgeSettings(
        device_name="phone",
        appium_url="http://127.0.0.1:6002",
        allowlisted_chats=("Zacks网球场预定小助手", "Tt"),
        group_prefixes=("Zacks",),
        self_display_names=("Zacks",),
        mention_names=("Zacks",),
        group_video_pair_window_seconds=180,
        ledger_path=ledger_path,
        media_dir=tmp_path / "media",
        lock_dir=tmp_path,
        sender_url="http://127.0.0.1:7001/v1/wechat/send",
        reply_token="reply-token",
        webhook_url="https://example.invalid/hook",
        webhook_secret="secret",
        drive_credentials_path="",
        drive_folder_id="",
        video_media_paths=("/sdcard/Movies/WeiXin",),
        poll_interval_seconds=15.0,
        max_lock_seconds=20.0,
        video_export_timeout_seconds=10.0,
        webhook_max_attempts=1,
        drive_max_attempts=1,
        cleanup_local_after_delivery=False,
        bind_host="127.0.0.1",
        bind_port=7002,
        http_timeout_seconds=5.0,
        companion_enabled=True,
        companion_fallback_enabled=True,
        worker_dispatch_enabled=True,
    )
    settings.media_dir.mkdir(parents=True, exist_ok=True)
    ledger = BridgeLedger(ledger_path)
    sender = _FakeSender()
    worker_queue = _FakeWorkerQueue()
    runtime = BridgeRuntime(
        settings,
        ledger=ledger,
        replies=ReplyService(ledger, sender, "phone"),
        companion=CompanionAgent(
            enabled=True,
            api_key="",
            base_url="https://example.invalid/v1",
            model="test-model",
            timeout_seconds=2.0,
            fallback_enabled=True,
        ),
        worker_queue=worker_queue,
    )
    runtime.reader.chat_surface_factory = None
    return runtime, sender, worker_queue


def test_group_ordinary_mention_suppresses_companion_but_still_pairs_with_video(tmp_path: Path):
    runtime, sender, _worker_queue = _build_group_policy_runtime(tmp_path)
    group = "Zacks网球场预定小助手"
    mention = IncomingMessage(
        chat_name=group,
        sender="Alice",
        message_type="text",
        text="@Zacks 帮我剪辑成日漫风格",
        received_at="2027-01-01T07:40:00Z",
        fingerprint="grp-mention-1",
        is_group=True,
        mentioned_bot=True,
    )
    runtime.reader.notification_surface = _FakeNotificationSurface([mention])
    recorded = runtime.reader.sweep(deadline=10**9)
    assert len(recorded) == 1
    runtime._deliver_webhooks()

    # (a) ZERO companion replies sent to the group
    assert sender.calls == []
    mention_row = runtime.ledger.get_inbound(recorded[0])
    assert mention_row is not None
    assert mention_row["delivery_status"] == "delivered"
    assert mention_row["last_error"] == "group_companion_disabled"

    # (b) Subsequent video from the same sender STILL pairs with that @Zacks text
    video = IncomingMessage(
        chat_name=group,
        sender="Alice",
        message_type="video",
        text="0:15",
        received_at="2027-01-01T07:40:20Z",
        fingerprint="grp-video-1",
        is_group=True,
        left=200,
        top=1200,
        right=520,
        bottom=1620,
    )
    runtime.reader.notification_surface = _FakeNotificationSurface([video])
    video_recorded = runtime.reader.sweep(deadline=10**9)
    assert len(video_recorded) == 1
    video_row = runtime.ledger.get_inbound(video_recorded[0])
    assert video_row is not None
    assert video_row["paired_event_id"] == recorded[0]
    assert video_row["paired_text"] == "@Zacks 帮我剪辑成日漫风格"
    assert video_row["delivery_status"] == "pending_export"


def test_group_companion_disabled_junk_mention_does_not_steal_video_pair(tmp_path: Path):
    """Later non-instruction @Zacks must not displace an earlier real edit ask."""
    runtime, sender, _worker_queue = _build_group_policy_runtime(tmp_path)
    group = "Zacks网球场预定小助手"
    instruction = IncomingMessage(
        chat_name=group,
        sender="Alice",
        message_type="text",
        text="@Zacks 帮我剪辑成日漫风格",
        received_at="2027-01-01T07:50:00Z",
        fingerprint="grp-mention-real",
        is_group=True,
        mentioned_bot=True,
    )
    junk = IncomingMessage(
        chat_name=group,
        sender="Alice",
        message_type="text",
        text="@Zacks 2",
        received_at="2027-01-01T07:50:10Z",
        fingerprint="grp-mention-junk",
        is_group=True,
        mentioned_bot=True,
    )
    runtime.reader.notification_surface = _FakeNotificationSurface([instruction])
    instruction_ids = runtime.reader.sweep(deadline=10**9)
    runtime._deliver_webhooks()
    assert len(instruction_ids) == 1
    instruction_row = runtime.ledger.get_inbound(instruction_ids[0])
    assert instruction_row is not None
    assert instruction_row["last_error"] == "group_companion_disabled"

    runtime.reader.notification_surface = _FakeNotificationSurface([junk])
    junk_ids = runtime.reader.sweep(deadline=10**9)
    runtime._deliver_webhooks()
    assert len(junk_ids) == 1
    junk_row = runtime.ledger.get_inbound(junk_ids[0])
    assert junk_row is not None
    assert junk_row["last_error"] == "group_companion_disabled"
    assert sender.calls == []

    video = IncomingMessage(
        chat_name=group,
        sender="Alice",
        message_type="video",
        text="0:15",
        received_at="2027-01-01T07:50:30Z",
        fingerprint="grp-video-after-junk",
        is_group=True,
        left=200,
        top=1200,
        right=520,
        bottom=1620,
    )
    runtime.reader.notification_surface = _FakeNotificationSurface([video])
    video_ids = runtime.reader.sweep(deadline=10**9)
    assert len(video_ids) == 1
    video_row = runtime.ledger.get_inbound(video_ids[0])
    assert video_row is not None
    assert video_row["paired_event_id"] == instruction_ids[0]
    assert video_row["paired_text"] == "@Zacks 帮我剪辑成日漫风格"
    assert video_row["delivery_status"] == "pending_export"


def test_group_video_followup_and_cancel_still_work_and_private_companion_works(tmp_path: Path):
    runtime, sender, worker_queue = _build_group_policy_runtime(tmp_path)
    group = "Zacks网球场预定小助手"

    # Create an active video session + lease for Alice in the group
    _outcome, video_row = runtime.ledger.record_inbound(
        {
            "event_id": "vid-alice-1",
            "chat_name": group,
            "sender": "Alice",
            "message_type": "video",
            "text": "0:12",
            "received_at": "2027-01-01T07:41:00Z",
            "delivery_status": "delivered",
            "fingerprint": "grp-vid-alice-1",
            "is_group": True,
            "mentioned_bot": True,
            "google_drive_file_id": "drive-1",
            "google_drive_web_view_link": "https://drive.google.com/file/d/drive-1/view",
        }
    )
    runtime.ledger.open_video_session(
        chat_name=group,
        sender="Alice",
        event_id="vid-alice-1",
        ttl_seconds=600,
    )
    runtime.leases.issue_for_admitted_video(video_row)

    # (c1) Group video_follow_up still routes to worker_queue
    followup = IncomingMessage(
        chat_name=group,
        sender="Alice",
        message_type="text",
        text="@Zacks 2",
        received_at="2027-01-01T07:41:10Z",
        fingerprint="grp-followup-1",
        is_group=True,
        mentioned_bot=True,
    )
    runtime.reader.notification_surface = _FakeNotificationSurface([followup])
    runtime.reader.sweep(deadline=10**9)
    runtime._deliver_webhooks()
    assert len(worker_queue.enqueued) == 1
    assert worker_queue.enqueued[0]["event_type"] == "video_follow_up"

    # (c2) Group cancel command still cancels active task and replies
    cancel_msg = IncomingMessage(
        chat_name=group,
        sender="Alice",
        message_type="text",
        text="@Zacks 取消",
        received_at="2027-01-01T07:41:20Z",
        fingerprint="grp-cancel-1",
        is_group=True,
        mentioned_bot=True,
    )
    runtime.reader.notification_surface = _FakeNotificationSurface([cancel_msg])
    runtime.reader.sweep(deadline=10**9)
    runtime._deliver_webhooks()
    assert any(call["receiver"] == group for call in sender.calls)
    assert runtime.ledger.get_active_task_lease(chat_name=group, sender="Alice") is None

    # (d) Private chat companion replies still work
    private_msg = IncomingMessage(
        chat_name="Tt",
        sender="Tt",
        message_type="text",
        text="在么",
        received_at="2027-01-01T07:41:30Z",
        fingerprint="priv-msg-1",
        is_group=False,
    )
    runtime.reader.notification_surface = _FakeNotificationSurface([private_msg])
    runtime.reader.sweep(deadline=10**9)
    runtime._deliver_webhooks()
    assert any(call["receiver"] == "Tt" for call in sender.calls)
