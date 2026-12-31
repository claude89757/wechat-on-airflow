"""Outgoing green-bubble classification and recent-sent self-echo suppression."""

from __future__ import annotations

import io
import logging
from datetime import UTC, datetime, timedelta
from pathlib import Path

from PIL import Image, ImageDraw

from wechat_bridge.ledger import BridgeLedger, payload_hash
from wechat_bridge.reader import (
    InboundReader,
    IncomingMessage,
    parse_chat_page_source,
    verified_visual_messages,
    visual_bubbles_to_messages,
)
from wechat_bridge.settings import BridgeSettings
from wechat_bridge.visual_chat import (
    OcrBox,
    cluster_ocr_bubbles,
    latest_inbound_video_bubble,
    parse_visual_chat_bubbles,
)

CHAT_BACKGROUND = (237, 237, 237)
OUTGOING_GREEN = (149, 236, 105)
INBOUND_WHITE = (255, 255, 255)
SCREEN = (1080, 2340)
SENT_REPLY = (
    "可以试试更轻的背景音乐，保留一点的击球声。"
    "@热血运动摇滚 也可以换成更干净的球声，弱化环境声。"
    "@@清新松弛风 片尾再收一个干净的结束名~"
)


def _settings(tmp_path: Path) -> BridgeSettings:
    return BridgeSettings(
        device_name="phone",
        appium_url="http://127.0.0.1:6002",
        allowlisted_chats=("Tt",),
        group_prefixes=(),
        self_display_names=("ZacksBot",),
        mention_names=("ZacksBot",),
        group_video_pair_window_seconds=180,
        ledger_path=tmp_path / "ledger.sqlite3",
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
        webhook_max_attempts=3,
        drive_max_attempts=3,
        cleanup_local_after_delivery=False,
        bind_host="127.0.0.1",
        bind_port=7002,
        http_timeout_seconds=5.0,
    )


def _png_with_bubble(
    *,
    fill: tuple[int, int, int],
    box: tuple[int, int, int, int],
) -> tuple[Image.Image, bytes]:
    image = Image.new("RGB", SCREEN, CHAT_BACKGROUND)
    draw = ImageDraw.Draw(image)
    draw.rounded_rectangle(box, radius=16, fill=fill)
    buffer = io.BytesIO()
    image.save(buffer, format="PNG")
    return image, buffer.getvalue()


class FakeSurface:
    def __init__(self, messages):
        self.messages = messages

    def collect(self, allowlisted_chats, self_display_names, group_prefixes=()):
        return list(self.messages)

    def save_latest_video(self, chat_name):
        raise AssertionError("video export should not run in this test")

    def close(self):
        return None


def _record_sent_reply(ledger: BridgeLedger, chat_name: str, text: str) -> None:
    status, _row = ledger.claim_reply(
        idempotency_key="echo-reply-1",
        payload_hash_value=payload_hash({"receiver": chat_name, "messages": [text]}),
        receiver=chat_name,
        messages=[text],
        device_name="phone",
    )
    assert status == "queued"
    ledger.mark_reply("echo-reply-1", "sent", result={"success": True})


def test_green_left_ocr_box_is_classified_as_outgoing():
    image, png = _png_with_bubble(fill=OUTGOING_GREEN, box=(180, 420, 640, 560))
    line = OcrBox(text="的击球声。", left=210, top=450, right=360, bottom=492)
    bubbles = cluster_ocr_bubbles([line], screen_width=SCREEN[0], image=image)
    assert len(bubbles) == 1
    assert bubbles[0].side == "right"
    messages = visual_bubbles_to_messages(
        bubbles,
        chat_name="Tt",
        received_at="1710000000000",
        is_group=False,
        screen_width=SCREEN[0],
    )
    assert messages == []

    tsv = (
        "level\tpage_num\tblock_num\tpar_num\tline_num\tword_num\tleft\ttop\twidth\theight\tconf\ttext\n"
        "5\t1\t1\t1\t1\t1\t210\t450\t150\t42\t92\t的击球声。\n"
    )
    parsed, size = parse_visual_chat_bubbles(png, tsv=tsv, media_regions=[])
    assert size == SCREEN
    assert parsed[0].side == "right"
    inbound = visual_bubbles_to_messages(
        parsed,
        chat_name="Tt",
        received_at="1710000000000",
        is_group=False,
        screen_width=SCREEN[0],
    )
    assert inbound == []


def test_white_left_ocr_box_stays_inbound():
    image, _png = _png_with_bubble(fill=INBOUND_WHITE, box=(160, 420, 520, 520))
    line = OcrBox(text="这个视频换背景音乐", left=180, top=448, right=470, bottom=490)
    bubbles = cluster_ocr_bubbles([line], screen_width=SCREEN[0], image=image)
    assert bubbles[0].side == "left"
    messages = visual_bubbles_to_messages(
        bubbles,
        chat_name="Tt",
        received_at="1710000000000",
        is_group=False,
        screen_width=SCREEN[0],
    )
    assert [(item.message_type, item.text) for item in messages] == [("text", "这个视频换背景音乐")]


def test_geometry_still_classifies_without_image():
    left = OcrBox(text="这个视频换背景音乐", left=180, top=448, right=470, bottom=490)
    right = OcrBox(text="收到", left=820, top=500, right=900, bottom=532)
    bubbles = cluster_ocr_bubbles([left, right], screen_width=SCREEN[0])
    sides = {item.text: item.side for item in bubbles}
    assert sides["这个视频换背景音乐"] == "left"
    assert sides["收到"] == "right"


def test_recent_sent_reply_echo_guard_drops_fragments(tmp_path, caplog):
    settings = _settings(tmp_path)
    ledger = BridgeLedger(settings.ledger_path)
    _record_sent_reply(ledger, "Tt", SENT_REPLY)
    fragments = [
        IncomingMessage(
            chat_name="Tt",
            sender="Tt",
            message_type="text",
            text="的击球声。",
            received_at="1710000000000",
            fingerprint="ocr:Tt:1:的击球声。",
        ),
        IncomingMessage(
            chat_name="Tt",
            sender="Tt",
            message_type="text",
            text="@热血运动摇滚",
            received_at="1710000000001",
            fingerprint="ocr:Tt:2:@热血运动摇滚",
        ),
        IncomingMessage(
            chat_name="Tt",
            sender="Tt",
            message_type="text",
            text="1",
            received_at="1710000000002",
            fingerprint="ocr:Tt:3:1",
        ),
        IncomingMessage(
            chat_name="Tt",
            sender="Tt",
            message_type="text",
            text="选1",
            received_at="1710000000003",
            fingerprint="ocr:Tt:4:选1",
        ),
        IncomingMessage(
            chat_name="Tt",
            sender="Tt",
            message_type="text",
            text="换个节奏更快的",
            received_at="1710000000004",
            fingerprint="ocr:Tt:5:换个节奏更快的",
        ),
    ]
    reader = InboundReader(
        settings,
        ledger,
        notification_surface=FakeSurface(fragments),
        clock=lambda: datetime.now(UTC),
    )
    with caplog.at_level(logging.INFO, logger="wechat_bridge.reader"):
        recorded = reader.sweep(deadline=10**9)
    stored = [ledger.get_inbound(event_id)["text"] for event_id in recorded]
    assert stored == [
        "的击球声。",
        "@热血运动摇滚",
        "1",
        "选1",
        "换个节奏更快的",
    ]
    assert "skipped self-echo" not in caplog.text


def test_echo_guard_ignores_old_sent_replies(tmp_path):
    settings = _settings(tmp_path)
    ledger = BridgeLedger(settings.ledger_path)
    _record_sent_reply(ledger, "Tt", SENT_REPLY)
    stale = (datetime.now(UTC) - timedelta(minutes=11)).replace(microsecond=0)
    stale_stamp = stale.isoformat().replace("+00:00", "Z")
    with ledger.connection() as database:
        database.execute(
            "UPDATE replies SET updated_at=? WHERE idempotency_key=?",
            (stale_stamp, "echo-reply-1"),
        )
    inbound = IncomingMessage(
        chat_name="Tt",
        sender="Tt",
        message_type="text",
        text="的击球声。",
        received_at="1710000000000",
        fingerprint="ocr:Tt:old:的击球声。",
    )
    reader = InboundReader(
        settings,
        ledger,
        notification_surface=FakeSurface([inbound]),
        clock=lambda: datetime.now(UTC),
    )
    recorded = reader.sweep(deadline=10**9)
    assert len(recorded) == 1
    assert ledger.get_inbound(recorded[0])["text"] == "的击球声。"


def _chat_png_with_video_bubbles(*, include_inbound: bool, include_outgoing: bool) -> bytes:
    image = Image.new("RGB", SCREEN, CHAT_BACKGROUND)
    draw = ImageDraw.Draw(image)
    draw.ellipse((28, 420, 132, 524), fill=(80, 80, 80))
    draw.ellipse((948, 420, 1052, 524), fill=(40, 120, 70))
    if include_inbound:
        draw.rectangle((176, 430, 500, 760), fill=(36, 48, 62))
        draw.ellipse((310, 560, 366, 616), fill=(245, 245, 245))
    if include_outgoing:
        draw.rectangle((560, 430, 920, 760), fill=(48, 62, 80))
        draw.ellipse((710, 560, 766, 616), fill=(245, 245, 245))
    buffer = io.BytesIO()
    image.save(buffer, format="PNG")
    return buffer.getvalue()


def test_right_aligned_outgoing_video_is_never_inbound():
    png = _chat_png_with_video_bubbles(include_inbound=True, include_outgoing=True)
    tsv = (
        "level\tpage_num\tblock_num\tpar_num\tline_num\tword_num\tleft\ttop\twidth\theight\tconf\ttext\n"
        "5\t1\t1\t1\t1\t1\t196\t710\t54\t24\t92\t0:32\n"
        "5\t1\t2\t1\t2\t1\t580\t710\t54\t24\t92\t0:30\n"
    )
    bubbles, size = parse_visual_chat_bubbles(png, tsv=tsv)
    assert size == SCREEN
    inbound_video = latest_inbound_video_bubble(bubbles, screen_width=SCREEN[0])
    assert inbound_video is not None
    assert inbound_video.left < SCREEN[0] * 0.5
    outgoing = [
        item
        for item in bubbles
        if item.message_type == "video" and (item.side != "left" or item.left >= SCREEN[0] * 0.5)
    ]
    assert all(item.side != "left" for item in outgoing)
    messages = verified_visual_messages(
        png,
        chat_name="Tt",
        received_at="1710000000000",
        is_group=False,
        header_verified=True,
        tsv=tsv,
    )
    video_messages = [item for item in messages if item.message_type == "video"]
    assert len(video_messages) == 1
    assert video_messages[0].left < SCREEN[0] * 0.5
    assert all(item.left < SCREEN[0] * 0.5 for item in video_messages)

    outgoing_only = _chat_png_with_video_bubbles(include_inbound=False, include_outgoing=True)
    outgoing_tsv = (
        "level\tpage_num\tblock_num\tpar_num\tline_num\tword_num\tleft\ttop\twidth\theight\tconf\ttext\n"
        "5\t1\t1\t1\t1\t1\t580\t710\t54\t24\t92\t0:30\n"
    )
    outgoing_messages = verified_visual_messages(
        outgoing_only,
        chat_name="Tt",
        received_at="1710000000000",
        is_group=False,
        header_verified=True,
        tsv=outgoing_tsv,
    )
    assert [item for item in outgoing_messages if item.message_type == "video"] == []

    source = """
    <hierarchy>
      <node bounds="[0,0][1080,2340]" text="">
        <node bounds="[176,430][500,760]" text="0:32" />
        <node bounds="[560,430][920,760]" text="0:30" />
      </node>
    </hierarchy>
    """
    parsed = parse_chat_page_source(source, chat_name="Tt")
    inbound = [item for item in parsed if not item.outgoing and item.message_type == "video"]
    outgoing_nodes = [item for item in parsed if item.outgoing and item.message_type == "video"]
    assert [(item.text, item.left) for item in inbound] == [("0:32", 176)]
    assert outgoing_nodes and outgoing_nodes[0].text == "0:30"
