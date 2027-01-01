"""Visual WeChat chat parsing for empty Huawei accessibility dumps."""

from __future__ import annotations

import csv
import hashlib
import io
import logging
import os
import re
import subprocess
import tempfile
from collections import OrderedDict
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from wechat_bridge.matching import (
    OCR_CONFUSABLE_PREFIX_MIN_LENGTH,
    canonical_chat_name,
    is_ocr_confusable,
)
from wechat_bridge.notifications import VOICE_DURATION_PATTERN, classify_message_type

LOGGER = logging.getLogger(__name__)

VISUAL_OCR_OMP_THREAD_LIMIT = "1"
VISUAL_OCR_TIMEOUT_SECONDS = 20
CHAT_VIEWPORT = (0.0, 0.105, 1.0, 0.925)
# Exclude the unread-count badge, back arrow, "..." menu, status bar, and chat content.
CHAT_HEADER_VIEWPORT = (0.20, 0.045, 0.80, 0.095)
# Main chat list: skip avatars and unread badges (x<=184 on 1080px), keep titles/previews/timestamps.
# Top sits below the "微信(N)" app bar (text ends near y=188 on 1080x2340) and above the
# pinned first row title (ink starts near y=280). The previous 0.13 top (y=304) cut through
# that title and OCR turned it into Latin garbage that was dropped as noise.
CHAT_LIST_VIEWPORT = (0.175, 0.095, 0.96, 0.91)
CHAT_LIST_UNREAD_MIN_PIXELS = 36
CHAT_LIST_AVATAR_LEFT_RATIO = 0.095
CHAT_LIST_AVATAR_RIGHT_RATIO = 0.22
CHAT_LIST_UNREAD_BAND_RATIO = 0.62
VISUAL_OCR_OEM = "1"
# Drop left/right avatar columns from chat text OCR; origin_x keeps full-screen coordinates.
CHAT_TEXT_OCR_X = (0.145, 0.855)
HEADER_OCR_PSM = "7"
HEADER_OCR_FALLBACK_PSM = "11"
HEADER_OCR_FALLBACK_SCALE = 1.5
# Existing non-ellipsis prefix match: visible title must be long and cover most of the name.
HEADER_PREFIX_MIN_LENGTH = 8
HEADER_PREFIX_MIN_RATIO = 0.6
# Middle-ellipsis match: both sides must be distinctive so a shared stem like "Zacks" cannot collide.
HEADER_ELLIPSIS_MIN_PREFIX = 7
HEADER_ELLIPSIS_MIN_SUFFIX = 2
HEADER_ELLIPSIS_MIN_OMITTED = 2
_HEADER_ELLIPSIS_NOISE = "，,、。．·._-—–:："
_HEADER_PUNCT_FOLD_CHARS = frozenset(_HEADER_ELLIPSIS_NOISE)
_HEADER_ELLIPSIS_MARKER = re.compile(
    rf"[{re.escape(_HEADER_ELLIPSIS_NOISE)}]*"
    rf"(?:(?:\.{{2,}}|…+)[{re.escape(_HEADER_ELLIPSIS_NOISE)}]*)+"
)
DURATION_PATTERN = re.compile(r"^\d{1,2}:\d{2}$")
TIME_DIVIDER_PATTERN = re.compile(
    r"^(?:昨天|今天|星期[一二三四五六日天]|周[一二三四五六日天])?\s*"
    r"(?:上午|下午|晚上|凌晨|中午)?\s*"
    r"\d{1,2}[:：]\d{2}$"
)
SKIP_TEXTS = {
    "微信",
    "通讯录",
    "发现",
    "我",
    "发送",
    "按住说话",
    "按住 说话",
    "转文字",
    "转为文字",
}
VOICE_UI_LABELS = frozenset({"转文字", "转为文字"})
NOISY_VOICE_DURATION_PATTERN = re.compile(r"""(?:^|[^0-9])(\d{1,2})\s*["″']""")
VOICE_BUBBLE_MIN_HEIGHT = 70
VOICE_BUBBLE_MAX_HEIGHT = 150
VOICE_BUBBLE_MIN_WIDTH = 100
VOICE_BUBBLE_MAX_WIDTH = 520
VOICE_CUE_MIN_DX = 10
VOICE_CUE_MAX_DX = 120
VOICE_UNREAD_RED_MIN_R = 200
VOICE_UNREAD_RED_MAX_G = 95
VOICE_UNREAD_RED_MAX_B = 95
VOICE_UNREAD_DOT_MIN_PIXELS = 6
VOICE_UNREAD_DOT_MAX_PIXELS = 220
VOICE_UNREAD_DOT_MAX_SPAN = 36
VOICE_PILL_MIN_PIXELS = 18
VOICE_PILL_MIN_WIDTH = 28
VOICE_PILL_MAX_WIDTH = 140
VOICE_PILL_MIN_HEIGHT = 16
VOICE_PILL_MAX_HEIGHT = 72
SENDER_LABEL_LEFT_RATIO = (0.12, 0.28)
SAVE_VIDEO_LABELS = ("保存视频", "保存到手机", "保存")
LEFT_SIDE_RATIO = 0.48
RIGHT_SIDE_RATIO = 0.55
OUTGOING_VIDEO_CENTER_RATIO = 0.50
OUTGOING_VIDEO_LEFT_RATIO = 0.25
OUTGOING_VIDEO_RIGHT_RATIO = 0.80
CENTER_BAND = (0.38, 0.62)
AVATAR_STRIP_RATIO = 0.14
MIN_VIDEO_BUBBLE_RATIO = 0.16
OUTGOING_GREEN_MIN_G = 170
OUTGOING_GREEN_DELTA_R = 22
OUTGOING_GREEN_DELTA_B = 35
OUTGOING_GREEN_FRACTION = 0.15
OUTGOING_GREEN_PAD = 8
OUTGOING_GREEN_SAMPLE_STEP = 2
OUTGOING_GREEN_MIN_SAMPLES = 8
WHITE_BUBBLE_SCAN_X_RATIO = 0.167
WHITE_BUBBLE_MIN_HEIGHT_RATIO = 0.055
WHITE_BUBBLE_CHANNEL_MIN = 240
WHITE_BUBBLE_DARK_CHANNEL_MAX = 90
WHITE_BUBBLE_MIN_DARK_PIXELS = 8
WHITE_BUBBLE_WHITE_FRACTION = 0.55
WHITE_BUBBLE_GREEN_FRACTION = 0.12
WHITE_BUBBLE_SAMPLE_STEP = 2
WHITE_BUBBLE_OCR_BORDER = 8
WHITE_BUBBLE_FALLBACK_MAX = 4
WHITE_BUBBLE_OCR_CACHE_SIZE = 64
WHITE_BUBBLE_OVERLAP_RATIO = 0.25
NON_CHAT_MARKERS = ("订场列表", "查找场馆列表")
_WHITE_BUBBLE_OCR_CACHE: OrderedDict[str, str] = OrderedDict()
_CJK_PATTERN = re.compile(r"[\u4e00-\u9fff]")
_OCR_TOKEN_PATTERN = re.compile(r"\S+")
_OCR_NOISE_SYMBOLS = frozenset("|°+=＝·•")
_OCR_WORD_LIKE_TOKEN = re.compile(r"[A-Za-z0-9]{2,}")
_OCR_ALNUM_CORE = re.compile(r"[A-Za-z0-9]+")
_OCR_DASH_BOX_PATTERN = re.compile(r"[—–―−‐‑‒─━═]+")
_SHORT_USER_REPLY_WORDS = frozenset({"ok", "yes", "no", "hi", "bgm"})
OCR_STRETCHED_ASCII_CHAR_ASPECT_MIN = 0.95
OCR_STRETCHED_ASCII_MIN_HEIGHT = 18
OCR_LOW_CONFIDENCE_ASCII_MAX = 45.0
OCR_SHORT_UPPER_ASCII_MAX_LEN = 4
OCR_SHORT_UPPER_ASCII_CHAR_ASPECT_MIN = 0.62
OCR_SHORT_UPPER_ASCII_CONF_MAX = 85.0


@dataclass(frozen=True)
class OcrBox:
    text: str
    left: int
    top: int
    right: int
    bottom: int
    conf: float | None = None

    @property
    def center_x(self) -> float:
        return (self.left + self.right) / 2

    @property
    def center_y(self) -> float:
        return (self.top + self.bottom) / 2

    @property
    def height(self) -> int:
        return max(self.bottom - self.top, 1)

    @property
    def width(self) -> int:
        return max(self.right - self.left, 1)


@dataclass(frozen=True)
class ChatBubble:
    text: str
    left: int
    top: int
    right: int
    bottom: int
    side: str
    message_type: str
    role: str = "message"
    is_downloading: bool = False

    @property
    def tap_point(self) -> tuple[int, int]:
        return ((self.left + self.right) // 2, (self.top + self.bottom) // 2)


@dataclass(frozen=True)
class ChatListRow:
    chat_name: str
    left: int
    top: int
    right: int
    bottom: int
    has_unread: bool
    preview_digest: str
    preview_text: str = ""
    timestamp_text: str = ""

    @property
    def row_bounds(self) -> tuple[int, int, int, int]:
        return (self.left, self.top, self.right, self.bottom)

    def tap_point(self, screen_width: int) -> tuple[int, int]:
        width = max(int(screen_width), 1)
        return (int(width * 0.45), (self.top + self.bottom) // 2)


@dataclass(frozen=True)
class MediaRegion:
    left: int
    top: int
    right: int
    bottom: int
    has_play_button: bool = False
    is_downloading: bool = False

    @property
    def tap_point(self) -> tuple[int, int]:
        return ((self.left + self.right) // 2, (self.top + self.bottom) // 2)


def ocr_subprocess_env() -> dict[str, str]:
    env = os.environ.copy()
    if not env.get("OMP_THREAD_LIMIT", "").strip():
        env["OMP_THREAD_LIMIT"] = VISUAL_OCR_OMP_THREAD_LIMIT
    return env


def chat_viewport_bounds(width: int, height: int) -> tuple[int, int, int, int]:
    left = round(width * CHAT_VIEWPORT[0])
    top = round(height * CHAT_VIEWPORT[1])
    right = round(width * CHAT_VIEWPORT[2])
    bottom = round(height * CHAT_VIEWPORT[3])
    return (left, top, max(right, left + 1), max(bottom, top + 1))


def chat_header_bounds(width: int, height: int) -> tuple[int, int, int, int]:
    left = round(width * CHAT_HEADER_VIEWPORT[0])
    top = round(height * CHAT_HEADER_VIEWPORT[1])
    right = round(width * CHAT_HEADER_VIEWPORT[2])
    bottom = round(height * CHAT_HEADER_VIEWPORT[3])
    return (left, top, max(right, left + 1), max(bottom, top + 1))


def chat_text_ocr_bounds(width: int, height: int) -> tuple[int, int, int, int]:
    _left, top, _right, bottom = chat_viewport_bounds(width, height)
    left = round(width * CHAT_TEXT_OCR_X[0])
    right = round(width * CHAT_TEXT_OCR_X[1])
    return (left, top, max(right, left + 1), max(bottom, top + 1))


def chat_list_ocr_bounds(width: int, height: int) -> tuple[int, int, int, int]:
    left = round(width * CHAT_LIST_VIEWPORT[0])
    top = round(height * CHAT_LIST_VIEWPORT[1])
    right = round(width * CHAT_LIST_VIEWPORT[2])
    bottom = round(height * CHAT_LIST_VIEWPORT[3])
    return (left, top, max(right, left + 1), max(bottom, top + 1))


def normalize_chat_header(value: str) -> str:
    canonical = canonical_chat_name(value)
    return "".join(character for character in canonical if not character.isspace()).casefold()


def _fold_header_punctuation(value: str) -> str:
    return "".join(character for character in value if character not in _HEADER_PUNCT_FOLD_CHARS)


def _prefix_header_covers(shorter: str, longer: str) -> bool:
    return (
        bool(shorter)
        and longer.startswith(shorter)
        and len(shorter)
        >= max(HEADER_PREFIX_MIN_LENGTH, int(len(longer) * HEADER_PREFIX_MIN_RATIO))
    )


def _middle_ellipsis_matches(prefix: str, suffix: str, requested_key: str) -> bool:
    prefix_folded = _fold_header_punctuation(prefix)
    suffix_folded = _fold_header_punctuation(suffix)
    requested_folded = _fold_header_punctuation(requested_key)
    if len(prefix_folded) < HEADER_ELLIPSIS_MIN_PREFIX:
        return False
    if len(suffix_folded) < HEADER_ELLIPSIS_MIN_SUFFIX:
        return False
    if not requested_folded.startswith(prefix_folded):
        return False
    if not requested_folded.endswith(suffix_folded):
        return False
    omitted = len(requested_folded) - len(prefix_folded) - len(suffix_folded)
    return omitted >= HEADER_ELLIPSIS_MIN_OMITTED


def _trailing_ellipsis_matches(prefix: str, requested_key: str) -> bool:
    prefix_folded = _fold_header_punctuation(prefix)
    requested_folded = _fold_header_punctuation(requested_key)
    if not prefix_folded or prefix_folded == requested_folded:
        return False
    if len(requested_folded) - len(prefix_folded) < 1:
        return False
    return _prefix_header_covers(prefix_folded, requested_folded)


def _ellipsis_header_matches(observed_key: str, requested_key: str) -> bool:
    matches = list(_HEADER_ELLIPSIS_MARKER.finditer(observed_key))
    if len(matches) != 1:
        return False
    marker = matches[0]
    prefix = observed_key[: marker.start()]
    suffix = observed_key[marker.end() :]
    if prefix and suffix:
        return _middle_ellipsis_matches(prefix, suffix, requested_key)
    if prefix and not suffix:
        return _trailing_ellipsis_matches(prefix, requested_key)
    return False


def header_matches_chat_name(header: str, chat_name: str) -> bool:
    observed = header.strip()
    requested = chat_name.strip()
    if not observed or not requested:
        return False
    if observed == requested:
        return True
    observed_key = normalize_chat_header(observed)
    requested_key = normalize_chat_header(requested)
    if observed_key == requested_key:
        return True
    shorter, longer = sorted((observed_key, requested_key), key=len)
    if _prefix_header_covers(shorter, longer):
        return True
    if _ellipsis_header_matches(observed_key, requested_key):
        return True

    # Permit one OCR confusable only within the leading alphanumeric token.
    left = re.match(r"[a-z0-9]+", observed_key)
    right = re.match(r"[a-z0-9]+", requested_key)
    if left is None or right is None:
        return False
    a, b = left.group(), right.group()
    if len(a) != len(b) or len(a) < OCR_CONFUSABLE_PREFIX_MIN_LENGTH:
        return False
    differences = [index for index in range(len(a)) if a[index] != b[index]]
    if len(differences) != 1:
        return False
    index = differences[0]
    if not is_ocr_confusable(a[index], b[index]):
        return False
    matching_letters = sum(
        1 for offset, character in enumerate(a) if offset != index and "a" <= character <= "z"
    )
    if matching_letters < 2:
        return False
    corrected = observed_key[:index] + b[index] + observed_key[index + 1 :]
    if corrected == requested_key:
        return True
    shorter, longer = sorted((corrected, requested_key), key=len)
    return _prefix_header_covers(shorter, longer) or _ellipsis_header_matches(
        corrected, requested_key
    )


def join_ocr_header_text(lines: Sequence[OcrBox]) -> str:
    return " ".join(item.text.strip() for item in lines if item.text.strip()).strip()


def _ascii_alnum_length(token: str) -> int:
    return sum(1 for character in token if character.isascii() and character.isalnum())


def _token_has_ocr_noise_symbol(token: str) -> bool:
    return any(character in _OCR_NOISE_SYMBOLS for character in token)


def _is_cjk_only_token(token: str) -> bool:
    return bool(token) and all(_CJK_PATTERN.fullmatch(character) for character in token)


def _is_short_ascii_ocr_fragment(token: str) -> bool:
    if _is_cjk_only_token(token):
        return False
    core = _ascii_alnum_length(token)
    if core == 0:
        return _token_has_ocr_noise_symbol(token) or any(
            not character.isalnum() and not character.isspace() for character in token
        )
    return core <= 2 or _token_has_ocr_noise_symbol(token)


def _is_mixed_case_ascii_fragment(token: str) -> bool:
    letters = [character for character in token if character.isascii() and character.isalpha()]
    if len(letters) < 2 or len(letters) > 2:
        return False
    return letters[0].isupper() != letters[1].isupper()


def _is_fragmented_ascii_ocr_noise(stripped: str, tokens: Sequence[str], cjk: int) -> bool:
    if cjk > 1:
        return False
    fragments = [token for token in tokens if _is_short_ascii_ocr_fragment(token)]
    if not fragments:
        return False
    has_noise_symbol = any(character in _OCR_NOISE_SYMBOLS for character in stripped)
    if has_noise_symbol:
        return True
    mixed_case_fragments = [token for token in fragments if _is_mixed_case_ascii_fragment(token)]
    if len(mixed_case_fragments) >= 2:
        return True
    if len(fragments) >= 3 and mixed_case_fragments:
        return True
    return len(fragments) >= 4


def compact_ocr_text(text: str) -> str:
    return re.sub(r"\s+", "", text)


def _is_genuine_short_user_reply(stripped: str) -> bool:
    compact = compact_ocr_text(stripped)
    if compact.isdigit():
        return True
    return compact.casefold() in _SHORT_USER_REPLY_WORDS


def _ascii_alnum_core(token: str) -> str:
    return "".join(_OCR_ALNUM_CORE.findall(token))


def _is_short_symbol_ocr_noise(stripped: str, tokens: Sequence[str], cjk: int) -> bool:
    if cjk > 0 or _is_genuine_short_user_reply(stripped):
        return False
    if not _OCR_WORD_LIKE_TOKEN.search(stripped):
        return True
    has_dash_or_box = bool(_OCR_DASH_BOX_PATTERN.search(stripped))
    has_symbol_noise = any(
        not character.isalnum()
        and not character.isspace()
        and _CJK_PATTERN.fullmatch(character) is None
        for character in stripped
    )
    if not has_dash_or_box and not has_symbol_noise:
        return False
    short_ascii_fragments = [token for token in tokens if 1 <= len(_ascii_alnum_core(token)) <= 2]
    if not short_ascii_fragments:
        return False
    has_long_word = any(len(_ascii_alnum_core(token)) >= 3 for token in tokens)
    return has_dash_or_box or not has_long_word


def is_garbled_ocr_text(text: str) -> bool:
    stripped = text.strip()
    if not stripped or stripped in {"[视频]", "[图片]", "[语音]"} or stripped.startswith("[语音]"):
        return False
    if is_voice_duration(stripped) or stripped in VOICE_UI_LABELS:
        return False
    if _is_genuine_short_user_reply(stripped):
        return False
    if any(marker in stripped for marker in NON_CHAT_MARKERS):
        return True
    cjk = len(_CJK_PATTERN.findall(stripped))
    tokens = _OCR_TOKEN_PATTERN.findall(stripped)
    if _is_short_symbol_ocr_noise(stripped, tokens, cjk):
        return True
    symbols = sum(
        1
        for character in stripped
        if not character.isalnum()
        and not character.isspace()
        and _CJK_PATTERN.fullmatch(character) is None
    )
    if symbols >= 3 and len(tokens) >= 5:
        return True
    if symbols >= 4 and cjk <= 2:
        return True
    latin_letters = sum(1 for character in stripped if character.isascii() and character.isalpha())
    if (
        len(tokens) >= 6
        and latin_letters >= 6
        and cjk <= 2
        and all(len(token) <= 4 for token in tokens)
    ):
        return True
    return _is_fragmented_ascii_ocr_noise(stripped, tokens, cjk)


def is_suspicious_ascii_ocr_box(box: OcrBox) -> bool:
    """Reject CJK/UI regions misread by OCR as stretched or low-confidence ASCII."""
    stripped = box.text.strip()
    if not stripped or stripped in {"[视频]", "[图片]", "[语音]"} or stripped.startswith("[语音]"):
        return False
    if is_duration_badge(stripped) or is_voice_duration(stripped) or stripped in VOICE_UI_LABELS:
        return False
    if voice_duration_seconds_from_ocr(stripped) is not None:
        return False
    if _is_genuine_short_user_reply(stripped):
        return False
    if _CJK_PATTERN.search(stripped):
        return False
    latin = sum(1 for character in stripped if character.isascii() and character.isalpha())
    if latin < 2:
        return False
    if box.conf is not None and box.conf < OCR_LOW_CONFIDENCE_ASCII_MAX:
        return True
    tokens = _OCR_TOKEN_PATTERN.findall(stripped)
    if (
        len(tokens) == 1
        and len(stripped) <= 10
        and box.height >= OCR_STRETCHED_ASCII_MIN_HEIGHT
        and box.width > 0
    ):
        char_aspect = box.width / (len(stripped) * box.height)
        if char_aspect >= OCR_STRETCHED_ASCII_CHAR_ASPECT_MIN:
            return True
        if (
            2 <= len(stripped) <= OCR_SHORT_UPPER_ASCII_MAX_LEN
            and stripped.isascii()
            and stripped.isalpha()
            and stripped.isupper()
            and char_aspect >= OCR_SHORT_UPPER_ASCII_CHAR_ASPECT_MIN
            and (box.conf is None or box.conf < OCR_SHORT_UPPER_ASCII_CONF_MAX)
        ):
            return True
    return False


def min_video_bubble_size(screen_width: int) -> int:
    return max(round(screen_width * MIN_VIDEO_BUBBLE_RATIO), 1)


def avatar_strip_right(screen_width: int) -> int:
    return max(round(screen_width * AVATAR_STRIP_RATIO), 1)


def is_outgoing_video_bounds(
    left: int,
    top: int,
    right: int,
    bottom: int,
    *,
    screen_width: int,
) -> bool:
    del top, bottom
    if screen_width <= 0:
        return False
    center_x = (int(left) + int(right)) / 2
    if center_x > screen_width * OUTGOING_VIDEO_CENTER_RATIO:
        return True
    if int(right) > screen_width * OUTGOING_VIDEO_RIGHT_RATIO:
        return True
    return int(left) > screen_width * OUTGOING_VIDEO_LEFT_RATIO and center_x >= (
        screen_width * LEFT_SIDE_RATIO
    )


def is_plausible_inbound_video_bounds(
    left: int,
    top: int,
    right: int,
    bottom: int,
    *,
    screen_width: int,
    require_min_size: bool = True,
) -> bool:
    if screen_width <= 0:
        return False
    if is_outgoing_video_bounds(
        left,
        top,
        right,
        bottom,
        screen_width=screen_width,
    ):
        return False
    if left < avatar_strip_right(screen_width):
        return False
    if (left + right) / 2 > screen_width * LEFT_SIDE_RATIO:
        return False
    if not require_min_size:
        return True
    min_size = min_video_bubble_size(screen_width)
    return (right - left) >= min_size and (bottom - top) >= min_size


def is_duration_badge(text: str) -> bool:
    return bool(DURATION_PATTERN.fullmatch(text.strip()))


def is_voice_duration(text: str) -> bool:
    stripped = text.strip().replace(" ", "")
    if not stripped:
        return False
    if VOICE_DURATION_PATTERN.fullmatch(stripped):
        return True
    return bool(re.fullmatch(r"\d{1,2}[\"″']", stripped))


def voice_duration_seconds_from_ocr(text: str) -> int | None:
    stripped = text.strip()
    if not stripped:
        return None
    match = NOISY_VOICE_DURATION_PATTERN.search(stripped)
    if match is None:
        compact = stripped.replace(" ", "")
        match = NOISY_VOICE_DURATION_PATTERN.search(compact)
    if match is None:
        return None
    seconds = int(match.group(1))
    if 1 <= seconds <= 60:
        return seconds
    return None


def voice_event_text(text: str) -> str:
    stripped = text.strip()
    seconds = voice_duration_seconds_from_ocr(stripped)
    if seconds is not None:
        return f'[语音] {seconds}"'
    match = re.search(r"(\d{1,2})\s*[\"″']", stripped)
    if match:
        found = int(match.group(1))
        if 1 <= found <= 60:
            return f'[语音] {found}"'
    if stripped.startswith("[语音]"):
        return stripped
    return "[语音]"


def is_time_divider(text: str, *, centered: bool = False) -> bool:
    stripped = text.strip()
    if not stripped or not TIME_DIVIDER_PATTERN.fullmatch(stripped):
        return False
    if is_duration_badge(stripped) and not centered:
        # Bare 0:32 on a left-side bubble is a video duration, not a chat timestamp.
        return False
    return True


def classify_visual_text(text: str) -> str:
    stripped = text.strip()
    classified = classify_message_type(stripped)
    if classified == "video" or is_duration_badge(stripped):
        return "video"
    if classified == "voice" or is_voice_duration(stripped):
        return "voice"
    if voice_duration_seconds_from_ocr(stripped) is not None and is_garbled_ocr_text(stripped):
        return "voice"
    if classified != "text":
        return classified
    return "text"


def _join_ocr_tokens(tokens: Sequence[str]) -> str:
    parts: list[str] = []
    for raw in tokens:
        token = raw.strip()
        if not token:
            continue
        if parts and _needs_token_space(parts[-1], token):
            parts.append(" ")
        parts.append(token)
    return "".join(parts)


def _needs_token_space(previous: str, current: str) -> bool:
    left = previous[-1]
    right = current[0]
    return left.isascii() and left.isalnum() and right.isascii() and right.isalnum()


def parse_tesseract_tsv(
    value: str,
    *,
    origin_x: int = 0,
    origin_y: int = 0,
) -> list[OcrBox]:
    grouped_rows: dict[tuple[str, str, str, str], list[dict[str, str]]] = {}
    for row in csv.DictReader(io.StringIO(value), delimiter="\t"):
        text = (row.get("text") or "").strip()
        if not text:
            continue
        key = tuple(row.get(name, "") for name in ("page_num", "block_num", "par_num", "line_num"))
        grouped_rows.setdefault(key, []).append(row)

    lines: list[OcrBox] = []
    for rows in grouped_rows.values():
        try:
            left = min(int(row["left"]) for row in rows)
            top = min(int(row["top"]) for row in rows)
            right = max(int(row["left"]) + int(row["width"]) for row in rows)
            bottom = max(int(row["top"]) + int(row["height"]) for row in rows)
        except (KeyError, TypeError, ValueError):
            continue
        text = _join_ocr_tokens([row.get("text") or "" for row in rows])
        if not text:
            continue
        confs: list[float] = []
        for row in rows:
            raw_conf = (row.get("conf") or "").strip()
            if not raw_conf:
                continue
            try:
                conf_val = float(raw_conf)
            except ValueError:
                continue
            if conf_val >= 0:
                confs.append(conf_val)
        mean_conf = (sum(confs) / len(confs)) if confs else None
        lines.append(
            OcrBox(
                text=text,
                left=origin_x + left,
                top=origin_y + top,
                right=origin_x + right,
                bottom=origin_y + bottom,
                conf=mean_conf,
            )
        )
    lines.sort(key=lambda item: (item.top, item.left))
    return lines


def parse_tesseract_word_lines(
    value: str,
    *,
    origin_x: int = 0,
    origin_y: int = 0,
) -> list[list[OcrBox]]:
    grouped_words: dict[tuple[str, str, str], list[OcrBox]] = {}
    for row in csv.DictReader(io.StringIO(value), delimiter="\t"):
        if str(row.get("level") or "").strip() != "5":
            continue
        text = (row.get("text") or "").strip()
        if not text:
            continue
        try:
            left = int(row["left"])
            top = int(row["top"])
            right = left + int(row["width"])
            bottom = top + int(row["height"])
        except (KeyError, TypeError, ValueError):
            continue
        key = (
            str(row.get("block_num") or ""),
            str(row.get("par_num") or ""),
            str(row.get("line_num") or ""),
        )
        grouped_words.setdefault(key, []).append(
            OcrBox(
                text=text,
                left=origin_x + left,
                top=origin_y + top,
                right=origin_x + right,
                bottom=origin_y + bottom,
            )
        )

    lines: list[list[OcrBox]] = []
    for words in grouped_words.values():
        words.sort(key=lambda item: (item.left, item.top))
        lines.append(words)
    lines.sort(
        key=lambda items: (min(item.top for item in items), min(item.left for item in items))
    )
    return lines


def _union_ocr_boxes(boxes: Sequence[OcrBox], *, text: str) -> OcrBox:
    return OcrBox(
        text=text,
        left=min(item.left for item in boxes),
        top=min(item.top for item in boxes),
        right=max(item.right for item in boxes),
        bottom=max(item.bottom for item in boxes),
    )


def find_ocr_label_in_word_lines(
    word_lines: Sequence[Sequence[OcrBox]],
    labels: Sequence[str] = SAVE_VIDEO_LABELS,
) -> tuple[OcrBox, str] | None:
    ordered_labels = sorted(
        (label for label in labels if compact_ocr_text(label)),
        key=lambda label: len(compact_ocr_text(label)),
        reverse=True,
    )
    for label in ordered_labels:
        compact_label = compact_ocr_text(label)
        for words in word_lines:
            for start in range(len(words)):
                compact = ""
                matched: list[OcrBox] = []
                for word in words[start:]:
                    compact += compact_ocr_text(word.text)
                    matched.append(word)
                    if compact == compact_label:
                        return _union_ocr_boxes(matched, text=label), label
                    if len(compact) >= len(compact_label):
                        break
    return None


def _ordered_ocr_labels(labels: Sequence[str]) -> list[str]:
    return sorted(
        (label for label in labels if compact_ocr_text(label)),
        key=lambda label: len(compact_ocr_text(label)),
        reverse=True,
    )


def _compact_span_to_original(text: str, start: int, end: int) -> tuple[int, int]:
    compact_index = 0
    original_start: int | None = None
    original_end = len(text)
    for index, character in enumerate(text):
        if character.isspace():
            continue
        if compact_index == start and original_start is None:
            original_start = index
        compact_index += 1
        if compact_index == end:
            original_end = index + 1
            break
    if original_start is None:
        original_start = 0
    return original_start, max(original_end, original_start + 1)


def slice_ocr_box_for_span(
    box: OcrBox,
    *,
    start: int,
    end: int,
    text: str,
    basis: str | None = None,
) -> OcrBox:
    source = box.text if basis is None else basis
    length = max(len(source), 1)
    clamped_start = min(max(start, 0), length)
    clamped_end = min(max(end, clamped_start + 1), length)
    width = max(box.right - box.left, 1)
    left = box.left + round((clamped_start / length) * width)
    right = box.left + round((clamped_end / length) * width)
    if right <= left:
        right = min(box.right, left + 1)
        left = max(box.left, right - 1)
    return OcrBox(
        text=text,
        left=left,
        top=box.top,
        right=max(right, left + 1),
        bottom=box.bottom,
    )


def slice_ocr_box_for_label(box: OcrBox, label: str) -> OcrBox | None:
    compact_label = compact_ocr_text(label)
    compact_text = compact_ocr_text(box.text)
    if not compact_label or compact_label not in compact_text:
        return None
    if compact_label == compact_text:
        return OcrBox(
            text=label,
            left=box.left,
            top=box.top,
            right=box.right,
            bottom=box.bottom,
        )
    start = compact_text.find(compact_label)
    original_start, original_end = _compact_span_to_original(
        box.text,
        start,
        start + len(compact_label),
    )
    return slice_ocr_box_for_span(
        box,
        start=original_start,
        end=original_end,
        text=label,
        basis=box.text,
    )


def locate_ocr_label_in_words(words: Sequence[OcrBox], label: str) -> OcrBox | None:
    compact_label = compact_ocr_text(label)
    if not compact_label:
        return None
    pieces: list[tuple[OcrBox, str]] = []
    for word in words:
        compact_word = compact_ocr_text(word.text)
        if compact_word:
            pieces.append((word, compact_word))
    joined = "".join(compact_word for _word, compact_word in pieces)
    start = joined.find(compact_label)
    if start < 0:
        return None
    end = start + len(compact_label)
    matched: list[OcrBox] = []
    cursor = 0
    for word, compact_word in pieces:
        word_start = cursor
        word_end = cursor + len(compact_word)
        cursor = word_end
        overlap_start = max(start, word_start)
        overlap_end = min(end, word_end)
        if overlap_end <= overlap_start:
            continue
        if overlap_start == word_start and overlap_end == word_end:
            matched.append(word)
            continue
        local_start, local_end = _compact_span_to_original(
            word.text,
            overlap_start - word_start,
            overlap_end - word_start,
        )
        matched.append(
            slice_ocr_box_for_span(
                word,
                start=local_start,
                end=local_end,
                text=label,
                basis=word.text,
            )
        )
    if not matched:
        return None
    union = _union_ocr_boxes(matched, text=label)
    return union


def find_ocr_label_from_tsv(
    tsv: str,
    labels: Sequence[str] = SAVE_VIDEO_LABELS,
    *,
    origin_x: int = 0,
    origin_y: int = 0,
) -> OcrBox | None:
    ordered_labels = _ordered_ocr_labels(labels)
    word_lines = parse_tesseract_word_lines(tsv, origin_x=origin_x, origin_y=origin_y)
    for label in ordered_labels:
        for words in word_lines:
            found = locate_ocr_label_in_words(words, label)
            if found is not None:
                return found
    lines = parse_tesseract_tsv(tsv, origin_x=origin_x, origin_y=origin_y)
    return find_ocr_label(lines, labels)


def run_tesseract_tsv(
    image_path: Path,
    *,
    timeout: int = VISUAL_OCR_TIMEOUT_SECONDS,
    runner: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
    psm: str = "6",
    lang: str = "chi_sim+eng",
) -> str:
    try:
        result = runner(
            [
                "tesseract",
                str(image_path),
                "stdout",
                "-l",
                lang,
                "--oem",
                VISUAL_OCR_OEM,
                "--psm",
                psm,
                "tsv",
            ],
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
            env=ocr_subprocess_env(),
        )
    except subprocess.TimeoutExpired:
        LOGGER.warning("chat OCR timed out after %ss", timeout)
        return ""
    except FileNotFoundError:
        LOGGER.warning("tesseract is required for visual chat OCR")
        return ""
    except OSError as exc:
        LOGGER.warning("chat OCR failed error=%s", type(exc).__name__)
        return ""
    if result.returncode != 0:
        LOGGER.warning("chat OCR failed returncode=%s", result.returncode)
        return ""
    return result.stdout or ""


def _load_rgb_image(png: bytes) -> Any | None:
    try:
        from PIL import Image
    except ImportError:
        LOGGER.warning("Pillow is required for visual WeChat chat parsing")
        return None
    try:
        return Image.open(io.BytesIO(png)).convert("RGB")
    except Exception as exc:
        LOGGER.warning("chat screenshot decode failed error=%s", type(exc).__name__)
        return None


def png_image_size(png: bytes) -> tuple[int, int] | None:
    image = _load_rgb_image(png)
    if image is None:
        return None
    width, height = image.size
    return (int(width), int(height))


def png_rgb_pixels(png: bytes) -> tuple[list[tuple[int, int, int]], int, int] | None:
    image = _load_rgb_image(png)
    sample = _image_sample_source(image)
    if sample is None:
        return None
    pixels, width, height = sample
    rgb_pixels = [
        (int(pixel[0]), int(pixel[1]), int(pixel[2]))
        for pixel in pixels
        if isinstance(pixel, tuple) and len(pixel) >= 3
    ]
    if len(rgb_pixels) < width * height:
        return None
    return rgb_pixels, width, height


def _suppress_chat_list_icon_pixels(image: Any) -> Any:
    """Whiten yellow/green title icons that make chi_sim+eng misread the next glyphs.

    The green badge beside 大沙河分支机构 is inside the chat-list OCR crop. After the
    crop top is raised to include the pinned first row, that icon is read as Latin
    garbage (SADDAM) together with the title. Red mention text is left intact.
    """
    load = getattr(image, "load", None)
    size = getattr(image, "size", None)
    if not callable(load) or not isinstance(size, tuple):
        return image
    pixels = load()
    width, height = size
    for y in range(height):
        for x in range(width):
            pixel = pixels[x, y]
            if not isinstance(pixel, tuple) or len(pixel) < 3:
                continue
            red, green, blue = int(pixel[0]), int(pixel[1]), int(pixel[2])
            if (
                green > 140
                and red > 120
                and blue < 150
                and green > blue + 35
                and red > blue + 15
                and not (red > 170 and green < 120 and blue < 120)
            ):
                pixels[x, y] = (255, 255, 255)
    return image


def ocr_image_tsv(
    png: bytes,
    *,
    crop_chat_viewport: bool = True,
    crop_bounds: tuple[int, int, int, int] | None = None,
    timeout: int = VISUAL_OCR_TIMEOUT_SECONDS,
    runner: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
    psm: str = "6",
    scale: float = 1.0,
    suppress_chat_list_icons: bool = False,
) -> tuple[str, tuple[int, int, int, int], tuple[int, int]]:
    image = _load_rgb_image(png)
    if image is None:
        return "", (0, 0, 0, 0), (0, 0)
    width, height = image.size
    if crop_bounds is not None:
        bounds = crop_bounds
    elif crop_chat_viewport:
        bounds = chat_viewport_bounds(width, height)
    else:
        bounds = (0, 0, width, height)
    cropped = image.crop(bounds)
    if suppress_chat_list_icons:
        cropped = _suppress_chat_list_icon_pixels(cropped)
    if scale != 1.0:
        cropped = _scale_ocr_image(cropped, scale)
        if cropped is None:
            return "", bounds, (width, height)
    cropped = _prepare_ocr_image(cropped)
    with tempfile.TemporaryDirectory() as tmp:
        image_path = Path(tmp) / "chat.png"
        cropped.save(image_path)
        tsv = run_tesseract_tsv(image_path, timeout=timeout, runner=runner, psm=psm)
    return tsv, bounds, (width, height)


def _prepare_ocr_image(image: Any) -> Any:
    convert = getattr(image, "convert", None)
    if not callable(convert):
        return image
    try:
        return convert("L")
    except Exception:
        return image


EMPTY_CHAT_LIST_PREVIEW_DIGEST = hashlib.sha256(b"").hexdigest()[:16]


def chat_list_preview_digest(preview_text: str, timestamp_text: str = "") -> str:
    normalized = " ".join(f"{preview_text} {timestamp_text}".split()).casefold()
    if not normalized:
        return ""
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()[:16]


def _quantized_band_luma(
    pixels: Sequence[tuple[int, int, int]],
    *,
    width: int,
    height: int,
    bounds: tuple[int, int, int, int],
    cols: int,
    rows: int,
    bucket_size: int = 20,
) -> list[int]:
    left = max(min(bounds[0], width), 0)
    top = max(min(bounds[1], height), 0)
    right = max(min(bounds[2], width), left)
    bottom = max(min(bounds[3], height), top)
    band_w = right - left
    band_h = bottom - top
    if band_w <= 0 or band_h <= 0:
        return []
    out: list[int] = []
    for row_idx in range(rows):
        y0 = top + (row_idx * band_h) // rows
        y1 = max(y0 + 1, top + ((row_idx + 1) * band_h) // rows)
        step_y = max((y1 - y0) // 4, 1)
        for col_idx in range(cols):
            x0 = left + (col_idx * band_w) // cols
            x1 = max(x0 + 1, left + ((col_idx + 1) * band_w) // cols)
            step_x = max((x1 - x0) // 4, 1)
            total = 0
            count = 0
            for y in range(y0, min(y1, height), step_y):
                row_off = y * width
                for x in range(x0, min(x1, width), step_x):
                    px = pixels[row_off + x]
                    total += (int(px[0]) + int(px[1]) + int(px[2])) // 3
                    count += 1
            mean_luma = (total // count) if count else 0
            out.append(min(mean_luma // bucket_size, 255))
    return out


def chat_list_row_visual_digest(
    pixels: Sequence[tuple[int, int, int]],
    *,
    width: int,
    height: int,
    row_bounds: tuple[int, int, int, int],
    title_top: int | None = None,
) -> str:
    if width <= 0 or height <= 0 or len(pixels) < width * height:
        return ""
    _left, top, _right, bottom = row_bounds
    top = max(min(top, height), 0)
    bottom = max(min(bottom, height), top)
    row_h = bottom - top
    if row_h < 16:
        return ""
    anchor = max(top, min(title_top, bottom - 4)) if title_top is not None else top
    preview_top = min(max(anchor + round(row_h * 0.32), top), max(bottom - 6, top))
    preview_bounds = (
        round(width * 0.18),
        preview_top,
        round(width * 0.96),
        max(bottom - 2, preview_top + 1),
    )
    ts_top = max(anchor - 6, top)
    ts_bottom = min(max(anchor + round(row_h * 0.45), ts_top + 4), bottom)
    ts_bounds = (
        round(width * 0.74),
        ts_top,
        round(width * 0.97),
        ts_bottom,
    )
    buckets = _quantized_band_luma(
        pixels, width=width, height=height, bounds=preview_bounds, cols=16, rows=4
    ) + _quantized_band_luma(pixels, width=width, height=height, bounds=ts_bounds, cols=6, rows=2)
    if not buckets:
        return ""
    return "visual:" + hashlib.sha256(bytes(buckets)).hexdigest()[:16]


def chat_list_row_has_unread(
    pixels: Sequence[tuple[int, int, int]],
    *,
    width: int,
    height: int,
    row_bounds: tuple[int, int, int, int],
) -> bool:
    if width <= 0 or height <= 0 or len(pixels) < width * height:
        return False
    _left, top, _right, bottom = row_bounds
    scan_right = min(width, max(round(width * CHAT_LIST_AVATAR_RIGHT_RATIO), 1))
    scan_left = min(max(round(width * CHAT_LIST_AVATAR_LEFT_RATIO), 0), scan_right)
    scan_top = min(max(top, 0), height)
    row_height = max(bottom - top, 1)
    scan_bottom = min(
        height, max(scan_top + 1, top + round(row_height * CHAT_LIST_UNREAD_BAND_RATIO))
    )
    hits = 0
    for y in range(scan_top, scan_bottom):
        row = y * width
        for x in range(scan_left, scan_right):
            pixel = pixels[row + x]
            if len(pixel) < 3:
                continue
            if _is_wechat_unread_red_pixel((int(pixel[0]), int(pixel[1]), int(pixel[2]))):
                hits += 1
                if hits >= CHAT_LIST_UNREAD_MIN_PIXELS:
                    return True
    return False


def _scale_ocr_image(image: Any, scale: float) -> Any | None:
    try:
        from PIL import Image
    except ImportError:
        LOGGER.warning("Pillow is required for visual WeChat chat parsing")
        return None
    width = max(round(image.width * scale), 1)
    height = max(round(image.height * scale), 1)
    return image.resize((width, height), Image.Resampling.LANCZOS)


def ocr_chat_header(
    png: bytes,
    *,
    timeout: int = VISUAL_OCR_TIMEOUT_SECONDS,
    runner: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
    psm: str = HEADER_OCR_PSM,
    scale: float = 1.0,
) -> str:
    image = _load_rgb_image(png)
    if image is None:
        return ""
    width, height = image.size
    bounds = chat_header_bounds(width, height)
    tsv, origin, _size = ocr_image_tsv(
        png,
        crop_bounds=bounds,
        timeout=timeout,
        runner=runner,
        psm=psm,
        scale=scale,
    )
    lines = parse_tesseract_tsv(tsv, origin_x=origin[0], origin_y=origin[1])
    return join_ocr_header_text(lines)


def verify_chat_header(
    png: bytes,
    chat_name: str,
    *,
    header_text: str | None = None,
    runner: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
) -> tuple[bool, str]:
    if header_text is not None:
        return header_matches_chat_name(header_text, chat_name), header_text
    observed = ocr_chat_header(png, runner=runner)
    if header_matches_chat_name(observed, chat_name):
        return True, observed
    fallback = ocr_chat_header(
        png,
        runner=runner,
        psm=HEADER_OCR_FALLBACK_PSM,
        scale=HEADER_OCR_FALLBACK_SCALE,
    )
    if header_matches_chat_name(fallback, chat_name):
        return True, fallback
    return False, fallback or observed


def is_wechat_outgoing_green(pixel: tuple[int, int, int]) -> bool:
    red, green, blue = pixel
    return (
        green >= OUTGOING_GREEN_MIN_G
        and (green - red) >= OUTGOING_GREEN_DELTA_R
        and (green - blue) >= OUTGOING_GREEN_DELTA_B
    )


def _image_sample_source(
    image: Any | None,
) -> tuple[Sequence[tuple[int, int, int]], int, int] | None:
    if image is None:
        return None
    size = getattr(image, "size", None)
    if not size or len(size) != 2:
        return None
    width, height = int(size[0]), int(size[1])
    if width <= 0 or height <= 0:
        return None
    getter = getattr(image, "get_flattened_data", None) or getattr(image, "getdata", None)
    if getter is None:
        return None
    pixels = list(getter())
    if len(pixels) < width * height:
        return None
    return pixels, width, height


def box_has_outgoing_green(
    box: OcrBox,
    pixels: Sequence[tuple[int, int, int]],
    *,
    width: int,
    height: int,
) -> bool:
    left = max(box.left - OUTGOING_GREEN_PAD, 0)
    top = max(box.top - OUTGOING_GREEN_PAD, 0)
    right = min(box.right + OUTGOING_GREEN_PAD, width)
    bottom = min(box.bottom + OUTGOING_GREEN_PAD, height)
    if right <= left or bottom <= top:
        return False
    green = 0
    sampled = 0
    for y in range(top, bottom, OUTGOING_GREEN_SAMPLE_STEP):
        row = y * width
        for x in range(left, right, OUTGOING_GREEN_SAMPLE_STEP):
            pixel = pixels[row + x]
            red, channel_g, blue = pixel
            if red < 90 and channel_g < 90 and blue < 90:
                continue
            sampled += 1
            if is_wechat_outgoing_green(pixel):
                green += 1
    if sampled < OUTGOING_GREEN_MIN_SAMPLES:
        return False
    return (green / sampled) >= OUTGOING_GREEN_FRACTION


def _line_side(
    box: OcrBox,
    screen_width: int,
    *,
    pixels: Sequence[tuple[int, int, int]] | None = None,
    screen_height: int = 0,
) -> str:
    if (
        pixels is not None
        and screen_height > 0
        and box_has_outgoing_green(
            box,
            pixels,
            width=screen_width,
            height=screen_height,
        )
    ):
        return "right"
    if _is_incoming_left_box(box, screen_width):
        return "left"
    ratio = box.center_x / max(screen_width, 1)
    if ratio <= LEFT_SIDE_RATIO:
        return "left"
    if ratio >= RIGHT_SIDE_RATIO:
        return "right"
    if _is_centered_system_box(box, screen_width):
        return "center"
    return "center"


def _is_centered_system_box(box: OcrBox, screen_width: int) -> bool:
    if screen_width <= 0:
        return False
    if box.left <= screen_width * 0.30:
        return False
    center = box.center_x / screen_width
    if not (CENTER_BAND[0] <= center <= CENTER_BAND[1]):
        return False
    left_margin = box.left
    right_margin = screen_width - box.right
    return abs(left_margin - right_margin) <= screen_width * 0.12


def _is_incoming_left_box(box: OcrBox, screen_width: int) -> bool:
    if screen_width <= 0:
        return False
    if _is_centered_system_box(box, screen_width):
        return False
    return box.left <= screen_width * 0.32 and box.right > box.left


def _boxes_overlap_x(left: OcrBox, right: OcrBox) -> bool:
    return not (left.right < right.left or right.right < left.left)


QUOTE_BOX_GREY_MIN = 210
QUOTE_BOX_GREY_MAX = 235
QUOTE_BOX_GREY_FRACTION = 0.35


def _is_chat_grey_pixel(pixel: tuple[int, int, int]) -> bool:
    red, green, blue = pixel
    return (
        QUOTE_BOX_GREY_MIN <= red <= 245
        and QUOTE_BOX_GREY_MIN <= green <= 245
        and QUOTE_BOX_GREY_MIN <= blue <= 245
        and max(red, green, blue) - min(red, green, blue) <= 16
    )


def _is_quote_box_grey_pixel(pixel: tuple[int, int, int]) -> bool:
    red, green, blue = pixel
    return (
        QUOTE_BOX_GREY_MIN <= red <= QUOTE_BOX_GREY_MAX
        and QUOTE_BOX_GREY_MIN <= green <= QUOTE_BOX_GREY_MAX
        and QUOTE_BOX_GREY_MIN <= blue <= QUOTE_BOX_GREY_MAX
        and max(red, green, blue) - min(red, green, blue) <= 16
    )


def box_has_quote_box_grey(
    box: OcrBox,
    pixels: Sequence[tuple[int, int, int]],
    *,
    width: int,
    height: int,
) -> bool:
    left = max(box.left - 4, 0)
    top = max(box.top - 4, 0)
    right = min(box.right + 4, width)
    bottom = min(box.bottom + 4, height)
    if right <= left or bottom <= top:
        return False
    quote_grey = 0
    white = 0
    green = 0
    sampled = 0
    for y in range(top, bottom, 2):
        row = y * width
        for x in range(left, right, 2):
            pixel = pixels[row + x]
            sampled += 1
            if is_wechat_outgoing_green(pixel):
                green += 1
            elif _is_near_white_pixel(pixel):
                white += 1
            elif _is_quote_box_grey_pixel(pixel):
                quote_grey += 1
    if sampled <= 0:
        return False
    if green / sampled >= 0.15 or white / sampled >= 0.35:
        return False
    return (quote_grey / sampled) >= QUOTE_BOX_GREY_FRACTION


def box_background_kind(
    box: OcrBox,
    pixels: Sequence[tuple[int, int, int]],
    *,
    width: int,
    height: int,
) -> str:
    left = max(box.left - 6, 0)
    top = max(box.top - 4, 0)
    right = min(box.right + 6, width)
    bottom = min(box.bottom + 4, height)
    if right <= left or bottom <= top:
        return "unknown"
    white = 0
    grey = 0
    green = 0
    sampled = 0
    for y in range(top, bottom, 2):
        row = y * width
        for x in range(left, right, 2):
            pixel = pixels[row + x]
            sampled += 1
            if is_wechat_outgoing_green(pixel):
                green += 1
            elif _is_near_white_pixel(pixel):
                white += 1
            elif _is_chat_grey_pixel(pixel):
                grey += 1
    if sampled <= 0:
        return "unknown"
    if green / sampled >= 0.15:
        return "green"
    if white / sampled >= 0.35:
        return "white"
    if grey / sampled >= 0.35:
        return "grey"
    return "unknown"


def _max_sender_label_height(screen_height: int = 0) -> int:
    if screen_height > 0:
        return max(68, round(screen_height * 0.032))
    return 68


def _looks_like_sender_label_geometry(
    upper: OcrBox,
    lower: OcrBox | None = None,
    *,
    screen_height: int = 0,
    allow_equal_height: bool = False,
) -> bool:
    max_height = _max_sender_label_height(screen_height)
    if upper.height > max_height or len(upper.text.strip()) > 32:
        return False
    if lower is None:
        return upper.width <= 260
    gap = lower.top - upper.bottom
    if gap < -4 or gap > 80:
        return False
    if not allow_equal_height and upper.height > lower.height * 0.85 and upper.height > 28:
        return False
    return True


def _looks_like_group_sender_label_box(
    line: OcrBox,
    screen_width: int,
    screen_height: int = 0,
) -> bool:
    if screen_width <= 0:
        return False
    max_height = _max_sender_label_height(screen_height)
    max_width = max(220, round(screen_width * 0.35))
    if line.height > max_height or len(line.text.strip()) > 32 or line.width > max_width:
        return False
    left_ratio = line.left / screen_width
    return SENDER_LABEL_LEFT_RATIO[0] <= left_ratio <= SENDER_LABEL_LEFT_RATIO[1]


def _line_is_sender_label(
    line: OcrBox,
    *,
    side: str,
    pixels: Sequence[tuple[int, int, int]] | None,
    screen_width: int,
    screen_height: int,
    following: OcrBox | None = None,
) -> bool:
    if side != "left":
        return False
    if classify_visual_text(line.text) != "text":
        return False
    if pixels is not None and screen_height > 0:
        kind = box_background_kind(line, pixels, width=screen_width, height=screen_height)
        if kind == "white":
            return False
        if kind == "grey" and _looks_like_group_sender_label_box(line, screen_width, screen_height):
            if following is None:
                return line.height <= 28
            if _looks_like_sender_label_geometry(
                line,
                following,
                screen_height=screen_height,
                allow_equal_height=True,
            ):
                return True
        if (
            kind == "grey"
            and following is not None
            and _looks_like_sender_label_geometry(
                line,
                following,
                screen_height=screen_height,
                allow_equal_height=True,
            )
        ):
            return True
    if following is None:
        return False
    return _looks_like_sender_label_geometry(
        line,
        following,
        screen_height=screen_height,
    )


def _should_split_nickname_and_bubble(
    upper: OcrBox,
    lower: OcrBox,
    *,
    pixels: Sequence[tuple[int, int, int]] | None,
    screen_width: int,
    screen_height: int,
) -> bool:
    if pixels is not None and screen_height > 0:
        upper_kind = box_background_kind(upper, pixels, width=screen_width, height=screen_height)
        lower_kind = box_background_kind(lower, pixels, width=screen_width, height=screen_height)
        if upper_kind == "grey" and lower_kind in {"white", "unknown"}:
            return True
        if upper_kind in {"white", "green"} and lower_kind == "grey":
            return True
        if upper_kind == "white" and lower_kind == "white":
            return False
    return _looks_like_sender_label_geometry(upper, lower)


def _is_voice_bubble_bounds(
    left: int,
    top: int,
    right: int,
    bottom: int,
    *,
    screen_width: int,
) -> bool:
    height = bottom - top
    width = right - left
    if height < VOICE_BUBBLE_MIN_HEIGHT or height > VOICE_BUBBLE_MAX_HEIGHT:
        return False
    if width < VOICE_BUBBLE_MIN_WIDTH or width > VOICE_BUBBLE_MAX_WIDTH:
        return False
    if screen_width > 0 and left < avatar_strip_right(screen_width):
        return False
    if screen_width > 0 and (left + right) / 2 > screen_width * LEFT_SIDE_RATIO:
        return False
    return True


def _is_wechat_unread_red_pixel(pixel: tuple[int, int, int]) -> bool:
    red, green, blue = pixel
    return (
        red >= VOICE_UNREAD_RED_MIN_R
        and green <= VOICE_UNREAD_RED_MAX_G
        and blue <= VOICE_UNREAD_RED_MAX_B
    )


def _is_voice_transcribe_pill_pixel(pixel: tuple[int, int, int]) -> bool:
    red, green, blue = pixel
    if max(red, green, blue) - min(red, green, blue) > 18:
        return False
    average = (red + green + blue) / 3
    return 175 <= average <= 228


def _voice_cue_scan_bounds(
    bubble_right: int,
    bubble_top: int,
    bubble_bottom: int,
    *,
    width: int,
    height: int,
) -> tuple[int, int, int, int]:
    left = min(max(bubble_right + VOICE_CUE_MIN_DX, 0), max(width - 1, 0))
    right = min(max(bubble_right + VOICE_CUE_MAX_DX, left + 1), width)
    center_y = (bubble_top + bubble_bottom) / 2
    half = max((bubble_bottom - bubble_top) / 2, 12)
    top = min(max(int(center_y - half), 0), max(height - 1, 0))
    bottom = min(max(int(center_y + half) + 1, top + 1), height)
    return left, top, right, bottom


def _region_has_unread_red_dot(
    pixels: Sequence[tuple[int, int, int]],
    *,
    width: int,
    height: int,
    bubble_right: int,
    bubble_top: int,
    bubble_bottom: int,
) -> bool:
    left, top, right, bottom = _voice_cue_scan_bounds(
        bubble_right,
        bubble_top,
        bubble_bottom,
        width=width,
        height=height,
    )
    hits: list[tuple[int, int]] = []
    for y in range(top, bottom):
        row = y * width
        for x in range(left, right):
            if _is_wechat_unread_red_pixel(pixels[row + x]):
                hits.append((x, y))
    if not (VOICE_UNREAD_DOT_MIN_PIXELS <= len(hits) <= VOICE_UNREAD_DOT_MAX_PIXELS):
        return False
    xs = [item[0] for item in hits]
    ys = [item[1] for item in hits]
    if max(xs) - min(xs) > VOICE_UNREAD_DOT_MAX_SPAN:
        return False
    if max(ys) - min(ys) > VOICE_UNREAD_DOT_MAX_SPAN:
        return False
    dot_center_y = (min(ys) + max(ys)) / 2
    bubble_center_y = (bubble_top + bubble_bottom) / 2
    return abs(dot_center_y - bubble_center_y) <= max((bubble_bottom - bubble_top) / 2, 16)


def _region_has_transcribe_pill(
    pixels: Sequence[tuple[int, int, int]],
    *,
    width: int,
    height: int,
    bubble_right: int,
    bubble_top: int,
    bubble_bottom: int,
) -> bool:
    left, top, right, bottom = _voice_cue_scan_bounds(
        bubble_right,
        bubble_top,
        bubble_bottom,
        width=width,
        height=height,
    )
    hits: list[tuple[int, int]] = []
    for y in range(top, bottom, 2):
        row = y * width
        for x in range(left, right, 2):
            if _is_voice_transcribe_pill_pixel(pixels[row + x]):
                hits.append((x, y))
    if len(hits) < VOICE_PILL_MIN_PIXELS:
        return False
    xs = [item[0] for item in hits]
    ys = [item[1] for item in hits]
    pill_width = max(xs) - min(xs)
    pill_height = max(ys) - min(ys)
    if not (VOICE_PILL_MIN_WIDTH <= pill_width <= VOICE_PILL_MAX_WIDTH):
        return False
    if not (VOICE_PILL_MIN_HEIGHT <= pill_height <= VOICE_PILL_MAX_HEIGHT):
        return False
    pill_center_y = (min(ys) + max(ys)) / 2
    bubble_center_y = (bubble_top + bubble_bottom) / 2
    return abs(pill_center_y - bubble_center_y) <= max((bubble_bottom - bubble_top) / 2, 16)


def _ocr_text_is_short_or_garbled(text: str) -> bool:
    stripped = text.strip()
    if not stripped:
        return True
    if is_garbled_ocr_text(stripped):
        return True
    return len(compact_ocr_text(stripped)) <= 8


def _overlapping_ocr_text(
    lines: Sequence[OcrBox],
    bounds: tuple[int, int, int, int],
) -> str:
    left, top, right, bottom = bounds
    parts: list[str] = []
    for line in lines:
        if _overlap_ratio((line.left, line.top, line.right, line.bottom), bounds) > 0.1 or (
            left <= line.center_x <= right and top <= line.center_y <= bottom
        ):
            text = line.text.strip()
            if text:
                parts.append(text)
    return " ".join(parts)


def _bubble_overlaps_voice(
    bubbles: Sequence[ChatBubble],
    bounds: tuple[int, int, int, int],
) -> bool:
    return any(
        bubble.side == "left"
        and bubble.message_type == "voice"
        and _overlap_ratio((bubble.left, bubble.top, bubble.right, bubble.bottom), bounds) > 0.2
        for bubble in bubbles
    )


def recover_visual_voice_bubbles(
    bubbles: Sequence[ChatBubble],
    *,
    image: Any | None,
    ocr_lines: Sequence[OcrBox] = (),
    screen_width: int = 0,
) -> list[ChatBubble]:
    sample_source = _image_sample_source(image)
    if sample_source is None:
        return list(bubbles)
    pixels, width, height = sample_source
    if screen_width > 0:
        width = screen_width
    recovered = list(bubbles)
    white_bounds = detect_left_white_text_bubbles(image)
    for bounds in white_bounds:
        left, top, right, bottom = bounds
        if not _is_voice_bubble_bounds(left, top, right, bottom, screen_width=width):
            continue
        if _bubble_overlaps_voice(recovered, bounds):
            continue
        overlapping = [
            bubble
            for bubble in recovered
            if bubble.side == "left"
            and bubble.role != "sender_label"
            and _overlap_ratio((bubble.left, bubble.top, bubble.right, bubble.bottom), bounds)
            > 0.15
        ]
        ocr_text = " ".join(
            part
            for part in (
                _overlapping_ocr_text(ocr_lines, bounds),
                " ".join(bubble.text for bubble in overlapping),
            )
            if part
        )
        seconds = voice_duration_seconds_from_ocr(ocr_text)
        has_dot = _region_has_unread_red_dot(
            pixels,
            width=width,
            height=height,
            bubble_right=right,
            bubble_top=top,
            bubble_bottom=bottom,
        )
        has_pill = _region_has_transcribe_pill(
            pixels,
            width=width,
            height=height,
            bubble_right=right,
            bubble_top=top,
            bubble_bottom=bottom,
        )
        usable_text = any(
            bubble.message_type == "text"
            and bubble.text.strip()
            and not _ocr_text_is_short_or_garbled(bubble.text)
            for bubble in overlapping
        )
        if usable_text and seconds is None:
            continue
        if seconds is None and not has_dot and not has_pill:
            continue
        if seconds is None and not _ocr_text_is_short_or_garbled(ocr_text) and overlapping:
            continue
        voice = ChatBubble(
            text=f'[语音] {seconds}"' if seconds is not None else "[语音]",
            left=left,
            top=top,
            right=right,
            bottom=bottom,
            side="left",
            message_type="voice",
        )
        recovered = [
            bubble
            for bubble in recovered
            if not (
                bubble.side == "left"
                and bubble.role != "sender_label"
                and bubble.message_type in {"text", "voice"}
                and _overlap_ratio((bubble.left, bubble.top, bubble.right, bubble.bottom), bounds)
                > 0.15
            )
        ]
        recovered.append(voice)
    recovered.sort(key=lambda item: (item.top, item.left))
    return recovered


def cluster_ocr_bubbles(
    lines: Sequence[OcrBox],
    *,
    screen_width: int,
    media_regions: Sequence[MediaRegion] = (),
    image: Any | None = None,
) -> list[ChatBubble]:
    sample_source = _image_sample_source(image)
    pixels = sample_source[0] if sample_source is not None else None
    screen_height = sample_source[2] if sample_source is not None else 0
    if sample_source is not None:
        screen_width = sample_source[1]
    media_regions = [
        region
        for region in media_regions
        if is_plausible_inbound_video_bounds(
            region.left,
            region.top,
            region.right,
            region.bottom,
            screen_width=screen_width,
            require_min_size=True,
        )
    ]
    usable: list[OcrBox] = []
    voice_hints: list[OcrBox] = []
    for line in lines:
        text = line.text.strip()
        if not text:
            continue
        if text in VOICE_UI_LABELS:
            voice_hints.append(line)
            continue
        noisy_voice = voice_duration_seconds_from_ocr(text) is not None
        if (
            text in SKIP_TEXTS
            or (is_garbled_ocr_text(text) and not noisy_voice)
            or (is_suspicious_ascii_ocr_box(line) and not noisy_voice)
        ):
            continue
        side = _line_side(
            line,
            screen_width,
            pixels=pixels,
            screen_height=screen_height,
        )
        ratio = line.center_x / max(screen_width, 1)
        centered = side == "center" or CENTER_BAND[0] <= ratio <= CENTER_BAND[1]
        if is_time_divider(text, centered=centered):
            continue
        if (
            pixels is not None
            and screen_height > 0
            and box_has_quote_box_grey(
                line,
                pixels,
                width=screen_width,
                height=screen_height,
            )
        ):
            continue
        usable.append(line)

    media_bubbles, usable = _collapse_ocr_lines_into_media_cards(
        usable,
        media_regions,
        screen_width=screen_width,
    )

    clusters: list[list[OcrBox]] = []
    for line in usable:
        placed = False
        side = _line_side(
            line,
            screen_width,
            pixels=pixels,
            screen_height=screen_height,
        )
        for cluster in clusters:
            last = cluster[-1]
            same_side = (
                _line_side(
                    last,
                    screen_width,
                    pixels=pixels,
                    screen_height=screen_height,
                )
                == side
            )
            close = line.top - last.bottom <= max(last.height, line.height) * 1.4
            split_nickname = _should_split_nickname_and_bubble(
                last,
                line,
                pixels=pixels,
                screen_width=screen_width,
                screen_height=screen_height,
            )
            if (
                same_side
                and close
                and not split_nickname
                and (_boxes_overlap_x(last, line) or side != "center")
            ):
                cluster.append(line)
                placed = True
                break
        if not placed:
            clusters.append([line])

    bubbles: list[ChatBubble] = []
    for cluster in clusters:
        text = " ".join(item.text.strip() for item in cluster if item.text.strip())
        left = min(item.left for item in cluster)
        top = min(item.top for item in cluster)
        right = max(item.right for item in cluster)
        bottom = max(item.bottom for item in cluster)
        side = _line_side(
            OcrBox(text=text, left=left, top=top, right=right, bottom=bottom),
            screen_width,
            pixels=pixels,
            screen_height=screen_height,
        )
        noisy_voice_seconds = voice_duration_seconds_from_ocr(text) if side == "left" else None
        if side == "left" and is_garbled_ocr_text(text) and noisy_voice_seconds is None:
            continue
        message_type = classify_visual_text(text)
        if (
            message_type == "video"
            and classify_message_type(text) != "video"
            and not any(is_duration_badge(item.text) for item in cluster)
        ):
            message_type = "text"
        duration_hit = any(is_duration_badge(item.text) for item in cluster)
        media_region = _matching_media_region(left, top, right, bottom, media_regions)
        media_hit = media_region is not None
        outgoing_video = is_outgoing_video_bounds(
            left,
            top,
            right,
            bottom,
            screen_width=screen_width,
        )
        if outgoing_video and (classify_visual_text(text) == "video" or duration_hit or media_hit):
            side = "right"
            message_type = "video"
            if classify_message_type(text) != "video":
                text = "[视频]"
        elif side == "left" and (
            classify_visual_text(text) == "video" or duration_hit or media_hit
        ):
            duration_ok = (classify_visual_text(text) == "video" or duration_hit) and (
                is_plausible_inbound_video_bounds(
                    left,
                    top,
                    right,
                    bottom,
                    screen_width=screen_width,
                    require_min_size=False,
                )
            )
            media_ok = (
                media_hit
                and media_region is not None
                and (media_region.has_play_button or media_region.is_downloading)
                and is_plausible_inbound_video_bounds(
                    left,
                    top,
                    right,
                    bottom,
                    screen_width=screen_width,
                    require_min_size=True,
                )
            )
            if duration_ok or media_ok:
                message_type = "video"
                if classify_message_type(text) != "video":
                    text = "[视频]"
            elif media_hit and message_type == "text":
                message_type = "image"
                if not text or classify_visual_text(text) == "text":
                    text = text or "[图片]"
        if message_type == "voice" or is_voice_duration(text) or noisy_voice_seconds is not None:
            message_type = "voice"
            text = (
                f'[语音] {noisy_voice_seconds}"'
                if noisy_voice_seconds is not None
                else voice_event_text(text)
            )
        bubbles.append(
            ChatBubble(
                text=text,
                left=left,
                top=top,
                right=right,
                bottom=bottom,
                side=side,
                message_type=message_type,
                is_downloading=bool(
                    message_type == "video"
                    and media_region is not None
                    and media_region.is_downloading
                ),
            )
        )

    bubbles.extend(media_bubbles)
    bubbles = _attach_voice_bubbles_from_hints(
        bubbles,
        voice_hints,
        screen_width=screen_width,
    )
    if image is not None:
        bubbles = recover_visual_voice_bubbles(
            bubbles,
            image=image,
            ocr_lines=lines,
            screen_width=screen_width,
        )

    for region in media_regions:
        if not is_plausible_inbound_video_bounds(
            region.left,
            region.top,
            region.right,
            region.bottom,
            screen_width=screen_width,
            require_min_size=True,
        ):
            continue
        if any(
            bubble.side == "left"
            and bubble.message_type in {"video", "image"}
            and _overlap_ratio(
                (bubble.left, bubble.top, bubble.right, bubble.bottom),
                (region.left, region.top, region.right, region.bottom),
            )
            > 0.2
            for bubble in bubbles
        ):
            continue
        if region.has_play_button or region.is_downloading:
            bubbles.append(
                ChatBubble(
                    text="[视频]",
                    left=region.left,
                    top=region.top,
                    right=region.right,
                    bottom=region.bottom,
                    side="left",
                    message_type="video",
                    is_downloading=region.is_downloading,
                )
            )
            continue
        bubbles.append(
            ChatBubble(
                text="[图片]",
                left=region.left,
                top=region.top,
                right=region.right,
                bottom=region.bottom,
                side="left",
                message_type="image",
            )
        )
    bubbles.sort(key=lambda item: (item.top, item.left))
    marked = _mark_sender_label_bubbles(
        bubbles,
        pixels=pixels,
        screen_width=screen_width,
        screen_height=screen_height,
    )
    return _drop_quote_reply_bubbles(
        marked,
        pixels=pixels,
        screen_width=screen_width,
        screen_height=screen_height,
    )


def _line_inside_media_region(line: OcrBox, region: MediaRegion) -> bool:
    if (
        region.left <= line.center_x <= region.right
        and region.top <= line.center_y <= region.bottom
    ):
        return True
    return (
        _overlap_ratio(
            (line.left, line.top, line.right, line.bottom),
            (region.left, region.top, region.right, region.bottom),
        )
        > 0.2
    )


def _collapse_ocr_lines_into_media_cards(
    lines: Sequence[OcrBox],
    media_regions: Sequence[MediaRegion],
    *,
    screen_width: int,
) -> tuple[list[ChatBubble], list[OcrBox]]:
    remaining = list(lines)
    bubbles: list[ChatBubble] = []
    for region in media_regions:
        if not is_plausible_inbound_video_bounds(
            region.left,
            region.top,
            region.right,
            region.bottom,
            screen_width=screen_width,
            require_min_size=True,
        ):
            continue
        inside = [line for line in remaining if _line_inside_media_region(line, region)]
        remaining = [line for line in remaining if line not in inside]
        duration_hit = any(is_duration_badge(item.text) for item in inside)
        is_video = bool(region.has_play_button or region.is_downloading or duration_hit)
        bubbles.append(
            ChatBubble(
                text="[视频]" if is_video else "[图片]",
                left=region.left,
                top=region.top,
                right=region.right,
                bottom=region.bottom,
                side="left",
                message_type="video" if is_video else "image",
                is_downloading=bool(is_video and region.is_downloading),
            )
        )
    return bubbles, remaining


def _attach_voice_bubbles_from_hints(
    bubbles: Sequence[ChatBubble],
    voice_hints: Sequence[OcrBox],
    *,
    screen_width: int,
) -> list[ChatBubble]:
    del screen_width
    updated = list(bubbles)
    for hint in voice_hints:
        already = any(
            item.side == "left" and item.message_type == "voice" and abs(item.top - hint.top) <= 80
            for item in updated
        )
        if already:
            continue
        neighbor = next(
            (
                item
                for item in updated
                if item.side == "left"
                and item.role != "sender_label"
                and item.left <= hint.left
                and abs(((item.top + item.bottom) / 2) - hint.center_y) <= 70
            ),
            None,
        )
        if neighbor is None:
            updated.append(
                ChatBubble(
                    text="[语音]",
                    left=max(hint.left - 220, 0),
                    top=max(hint.top - 24, 0),
                    right=hint.left,
                    bottom=hint.bottom + 24,
                    side="left",
                    message_type="voice",
                )
            )
            continue
        duration = neighbor.text if is_voice_duration(neighbor.text) else ""
        replacement = ChatBubble(
            text=voice_event_text(duration or neighbor.text),
            left=neighbor.left,
            top=neighbor.top,
            right=max(neighbor.right, hint.right),
            bottom=neighbor.bottom,
            side="left",
            message_type="voice",
        )
        updated = [replacement if item is neighbor else item for item in updated]
    return updated


def _cluster_overlaps_media(
    left: int,
    top: int,
    right: int,
    bottom: int,
    media_regions: Sequence[MediaRegion],
) -> bool:
    return _matching_media_region(left, top, right, bottom, media_regions) is not None


def _matching_media_region(
    left: int,
    top: int,
    right: int,
    bottom: int,
    media_regions: Sequence[MediaRegion],
) -> MediaRegion | None:
    for region in media_regions:
        if (
            _overlap_ratio(
                (left, top, right, bottom), (region.left, region.top, region.right, region.bottom)
            )
            > 0.15
        ):
            return region
    return None


def _drop_quote_reply_bubbles(
    bubbles: Sequence[ChatBubble],
    *,
    pixels: Sequence[tuple[int, int, int]] | None,
    screen_width: int,
    screen_height: int,
) -> list[ChatBubble]:
    if pixels is None or screen_height <= 0:
        return list(bubbles)
    max_gap = max(100, round(screen_height * 0.05))
    kept: list[ChatBubble] = []
    prev_message_kind: str | None = None
    prev_message_bottom = -1
    for bubble in bubbles:
        box = OcrBox(
            text=bubble.text,
            left=bubble.left,
            top=bubble.top,
            right=bubble.right,
            bottom=bubble.bottom,
        )
        kind = box_background_kind(box, pixels, width=screen_width, height=screen_height)
        if (
            bubble.message_type == "text"
            and bubble.role != "sender_label"
            and (
                box_has_quote_box_grey(box, pixels, width=screen_width, height=screen_height)
                or (
                    kind == "grey"
                    and prev_message_kind in {"white", "green"}
                    and -8 <= (bubble.top - prev_message_bottom) <= max_gap
                )
            )
        ):
            continue
        kept.append(bubble)
        if bubble.role != "sender_label":
            prev_message_kind = kind
            prev_message_bottom = bubble.bottom
    return kept


def _mark_sender_label_bubbles(
    bubbles: Sequence[ChatBubble],
    *,
    pixels: Sequence[tuple[int, int, int]] | None,
    screen_width: int,
    screen_height: int,
) -> list[ChatBubble]:
    marked: list[ChatBubble] = []
    ordered = list(bubbles)
    for index, bubble in enumerate(ordered):
        following = next(
            (
                item
                for item in ordered[index + 1 :]
                if item.side == "left" and item.role != "sender_label"
            ),
            None,
        )
        following_box = (
            OcrBox(
                text=following.text,
                left=following.left,
                top=following.top,
                right=following.right,
                bottom=following.bottom,
            )
            if following is not None
            else None
        )
        box = OcrBox(
            text=bubble.text,
            left=bubble.left,
            top=bubble.top,
            right=bubble.right,
            bottom=bubble.bottom,
        )
        if (
            bubble.side == "left"
            and bubble.message_type == "text"
            and _line_is_sender_label(
                box,
                side=bubble.side,
                pixels=pixels,
                screen_width=screen_width,
                screen_height=screen_height,
                following=following_box,
            )
        ):
            marked.append(
                ChatBubble(
                    text=bubble.text,
                    left=bubble.left,
                    top=bubble.top,
                    right=bubble.right,
                    bottom=bubble.bottom,
                    side=bubble.side,
                    message_type=bubble.message_type,
                    role="sender_label",
                )
            )
            continue
        marked.append(bubble)
    return marked


def _overlap_ratio(
    first: tuple[int, int, int, int],
    second: tuple[int, int, int, int],
) -> float:
    left = max(first[0], second[0])
    top = max(first[1], second[1])
    right = min(first[2], second[2])
    bottom = min(first[3], second[3])
    if right <= left or bottom <= top:
        return 0.0
    overlap = (right - left) * (bottom - top)
    area = max((first[2] - first[0]) * (first[3] - first[1]), 1)
    return overlap / area


def _is_chat_background(pixel: tuple[int, int, int]) -> bool:
    red, green, blue = pixel
    if green >= 130 and green >= red + 40 and green >= blue + 20:
        return True
    return red >= 220 and green >= 220 and blue >= 220


def _color_distance(left: tuple[int, int, int], right: tuple[int, int, int]) -> int:
    return abs(left[0] - right[0]) + abs(left[1] - right[1]) + abs(left[2] - right[2])


def detect_left_media_regions(
    pixels: Sequence[tuple[int, int, int]],
    *,
    width: int,
    height: int,
    viewport: tuple[int, int, int, int] | None = None,
) -> list[MediaRegion]:
    if width <= 0 or height <= 0 or len(pixels) < width * height:
        return []
    view = viewport or chat_viewport_bounds(width, height)
    step = 4
    sample_bg = pixels[min(view[1] * width + view[0], len(pixels) - 1)]
    mask_width = max((view[2] - view[0]) // step, 1)
    mask_height = max((view[3] - view[1]) // step, 1)
    mask = [False] * (mask_width * mask_height)
    avatar_right = avatar_strip_right(width)
    right_limit = max(width - avatar_strip_right(width), avatar_right + 1)
    min_size = min_video_bubble_size(width)
    for my in range(mask_height):
        y = min(view[1] + my * step, height - 1)
        for mx in range(mask_width):
            x = view[0] + mx * step
            if x < avatar_right or x >= right_limit or x >= width:
                continue
            pixel = pixels[y * width + x]
            if _is_chat_background(pixel):
                continue
            if _color_distance(pixel, sample_bg) < 40:
                continue
            mask[my * mask_width + mx] = True

    visited = [False] * len(mask)
    regions: list[MediaRegion] = []
    min_cells = 18
    for start, flagged in enumerate(mask):
        if not flagged or visited[start]:
            continue
        stack = [start]
        visited[start] = True
        cells: list[int] = []
        while stack:
            index = stack.pop()
            cells.append(index)
            cx = index % mask_width
            cy = index // mask_width
            for nx, ny in ((cx - 1, cy), (cx + 1, cy), (cx, cy - 1), (cx, cy + 1)):
                if nx < 0 or ny < 0 or nx >= mask_width or ny >= mask_height:
                    continue
                neighbor = ny * mask_width + nx
                if visited[neighbor] or not mask[neighbor]:
                    continue
                visited[neighbor] = True
                stack.append(neighbor)
        if len(cells) < min_cells:
            continue
        xs = [cell % mask_width for cell in cells]
        ys = [cell // mask_width for cell in cells]
        left = view[0] + min(xs) * step
        top = view[1] + min(ys) * step
        right = min(view[0] + (max(xs) + 1) * step, width)
        bottom = min(view[1] + (max(ys) + 1) * step, height)
        if not is_plausible_inbound_video_bounds(
            left,
            top,
            right,
            bottom,
            screen_width=width,
            require_min_size=True,
        ):
            continue
        if right - left < min_size or bottom - top < min_size:
            continue
        is_downloading = _region_has_download_progress_ring(
            pixels, width=width, height=height, bounds=(left, top, right, bottom)
        )
        has_play_button = (
            False
            if is_downloading
            else _region_has_play_button(
                pixels, width=width, height=height, bounds=(left, top, right, bottom)
            )
        )
        regions.append(
            MediaRegion(
                left=left,
                top=top,
                right=right,
                bottom=bottom,
                has_play_button=has_play_button,
                is_downloading=is_downloading,
            )
        )
    regions.sort(key=lambda item: item.top)
    return regions


def _region_has_download_progress_ring(
    pixels: Sequence[tuple[int, int, int]],
    *,
    width: int,
    height: int,
    bounds: tuple[int, int, int, int],
) -> bool:
    """Detect WeChat's centered circular progress ring + pause bars (||) on downloading videos."""
    left, top, right, bottom = bounds
    min_dim = min(right - left, bottom - top)
    if min_dim < 48:
        return False
    cx = (left + right) // 2
    cy = (top + bottom) // 2
    outer_r = max(min_dim // 8, 6)
    outer_bright = 0
    outer_total = 0
    for y in range(max(cy - outer_r, 0), min(cy + outer_r, height)):
        row_off = y * width
        for x in range(max(cx - outer_r, 0), min(cx + outer_r, width)):
            red, green, blue = pixels[row_off + x]
            outer_total += 1
            if red >= 200 and green >= 200 and blue >= 200:
                outer_bright += 1
    if outer_total <= 0 or (outer_bright / outer_total) >= 0.70:
        return False

    bar_half_h = max(min(int(min_dim * 0.08), 22), 5)
    scan_r = max(min(int(min_dim * 0.09), 24), 5)
    y_lo = max(cy - bar_half_h, 0)
    y_hi = min(cy + bar_half_h + 1, height)
    bar_rows = y_hi - y_lo
    if bar_rows < 6:
        return False

    col_ratios: dict[int, float] = {}
    for dx in range(-scan_r, scan_r + 1):
        x = cx + dx
        if x < 0 or x >= width:
            continue
        bright = 0
        for y in range(y_lo, y_hi):
            red, green, blue = pixels[y * width + x]
            if red >= 185 and green >= 185 and blue >= 185:
                bright += 1
        col_ratios[dx] = bright / bar_rows

    left_cols = [dx for dx, ratio in col_ratios.items() if dx < 0 and ratio >= 0.55]
    right_cols = [dx for dx, ratio in col_ratios.items() if dx > 0 and ratio >= 0.55]
    if not left_cols or not right_cols:
        return False
    max_bar_width = max(6, scan_r // 2 + 1)
    if len(left_cols) > max_bar_width or len(right_cols) > max_bar_width:
        return False
    left_center = sum(left_cols) / len(left_cols)
    right_center = sum(right_cols) / len(right_cols)
    if abs(abs(left_center) - abs(right_center)) > max(3, scan_r // 3):
        return False

    gap_lo = max(left_cols) + 1
    gap_hi = min(right_cols) - 1
    if gap_lo > gap_hi:
        return False
    gap_ratios = [col_ratios[dx] for dx in range(gap_lo, gap_hi + 1) if dx in col_ratios]
    if not gap_ratios:
        return False
    min_gap = min(gap_ratios)
    bar_peak = min(
        max(col_ratios[dx] for dx in left_cols), max(col_ratios[dx] for dx in right_cols)
    )
    if min_gap > 0.30 or (bar_peak - min_gap) < 0.35:
        return False

    # Confirm the two bars are vertically bounded (not full-height white stripes on a photo).
    pad = max(3, bar_half_h // 3)
    cap_band = max(3, bar_half_h // 2)
    cap_bright = 0
    cap_total = 0
    bar_sample_xs = [cx + round(left_center), cx + round(right_center)]
    for x in bar_sample_xs:
        if x < 0 or x >= width:
            continue
        for y_start, y_end in (
            (max(y_lo - pad - cap_band, top), max(y_lo - pad, top)),
            (min(y_hi + pad, bottom), min(y_hi + pad + cap_band, bottom)),
        ):
            for y in range(y_start, y_end):
                if 0 <= y < height:
                    red, green, blue = pixels[y * width + x]
                    cap_total += 1
                    if red >= 185 and green >= 185 and blue >= 185:
                        cap_bright += 1
    if cap_total > 0 and (cap_bright / cap_total) > 0.40:
        return False

    # Check for surrounding circular progress ring or arc (white or light-gray track).
    r_lo = max(int(min_dim * 0.11), scan_r + 2)
    r_hi = max(int(min_dim * 0.24), r_lo + 4)
    r_lo_sq = r_lo * r_lo
    r_hi_sq = r_hi * r_hi
    quadrants = [0, 0, 0, 0]
    ring_hits = 0
    for y in range(max(cy - r_hi, 0), min(cy + r_hi + 1, height)):
        dy = y - cy
        dy_sq = dy * dy
        row_off = y * width
        for x in range(max(cx - r_hi, 0), min(cx + r_hi + 1, width)):
            dx = x - cx
            dist_sq = dx * dx + dy_sq
            if r_lo_sq <= dist_sq <= r_hi_sq:
                red, green, blue = pixels[row_off + x]
                is_bright_ring = red >= 180 and green >= 180 and blue >= 180
                is_gray_track = (
                    red >= 150
                    and green >= 150
                    and blue >= 150
                    and max(red, green, blue) - min(red, green, blue) <= 35
                )
                if is_bright_ring or is_gray_track:
                    ring_hits += 1
                    if abs(dy) >= abs(dx):
                        quadrants[0 if dy < 0 else 1] += 1
                    else:
                        quadrants[2 if dx < 0 else 3] += 1
    return ring_hits >= 6 and any(hits >= 3 for hits in quadrants)


def _region_has_play_button(
    pixels: Sequence[tuple[int, int, int]],
    *,
    width: int,
    height: int,
    bounds: tuple[int, int, int, int],
) -> bool:
    left, top, right, bottom = bounds
    cx = (left + right) // 2
    cy = (top + bottom) // 2
    min_dim = min(right - left, bottom - top)
    radius = max(min_dim // 8, 6)
    bright = 0
    total = 0
    for y in range(max(cy - radius, 0), min(cy + radius, height)):
        row_off = y * width
        for x in range(max(cx - radius, 0), min(cx + radius, width)):
            red, green, blue = pixels[row_off + x]
            total += 1
            if red >= 200 and green >= 200 and blue >= 200:
                bright += 1
    if total <= 0:
        return False
    outer_ratio = bright / total
    if outer_ratio >= 0.18:
        return True
    # WeChat renders a hollow white circle around a centered white play triangle;
    # on dark or colored thumbnails the outer square bright ratio is ~0.12-0.15,
    # while the tight inner core has a distinct bright triangle and a surrounding ring.
    inner_r = max(min(min_dim // 12, 24), 5)
    inner_bright = 0
    inner_total = 0
    for y in range(max(cy - inner_r, 0), min(cy + inner_r, height)):
        row_off = y * width
        for x in range(max(cx - inner_r, 0), min(cx + inner_r, width)):
            red, green, blue = pixels[row_off + x]
            inner_total += 1
            if red >= 190 and green >= 190 and blue >= 190:
                inner_bright += 1
    if inner_total <= 0 or (inner_bright / inner_total) < 0.18:
        return False
    r_lo = max(int(min_dim * 0.11), inner_r + 2)
    r_hi = max(int(min_dim * 0.21), r_lo + 3)
    r_lo_sq = r_lo * r_lo
    r_hi_sq = r_hi * r_hi
    quadrants = [0, 0, 0, 0]  # top, bottom, left, right
    for y in range(max(cy - r_hi, 0), min(cy + r_hi + 1, height)):
        dy = y - cy
        dy_sq = dy * dy
        row_off = y * width
        for x in range(max(cx - r_hi, 0), min(cx + r_hi + 1, width)):
            dx = x - cx
            dist_sq = dx * dx + dy_sq
            if r_lo_sq <= dist_sq <= r_hi_sq:
                red, green, blue = pixels[row_off + x]
                if red >= 180 and green >= 180 and blue >= 180:
                    if abs(dy) >= abs(dx):
                        quadrants[0 if dy < 0 else 1] += 1
                    else:
                        quadrants[2 if dx < 0 else 3] += 1
    ring_quadrants = sum(1 for hits in quadrants if hits >= 3)
    return ring_quadrants >= 3 and outer_ratio < 0.70


def media_regions_from_png(png: bytes) -> list[MediaRegion]:
    image = _load_rgb_image(png)
    if image is None:
        return []
    width, height = image.size
    pixels = list(image.getdata())
    return detect_left_media_regions(pixels, width=width, height=height)


def reset_white_bubble_ocr_cache() -> None:
    _WHITE_BUBBLE_OCR_CACHE.clear()


def _is_near_white_pixel(pixel: tuple[int, int, int]) -> bool:
    red, green, blue = pixel
    return (
        red >= WHITE_BUBBLE_CHANNEL_MIN
        and green >= WHITE_BUBBLE_CHANNEL_MIN
        and blue >= WHITE_BUBBLE_CHANNEL_MIN
    )


def _is_dark_text_pixel(pixel: tuple[int, int, int]) -> bool:
    red, green, blue = pixel
    return (
        red <= WHITE_BUBBLE_DARK_CHANNEL_MAX
        and green <= WHITE_BUBBLE_DARK_CHANNEL_MAX
        and blue <= WHITE_BUBBLE_DARK_CHANNEL_MAX
    )


def _pixel_at(
    pixels: Sequence[tuple[int, int, int]],
    width: int,
    height: int,
    x: int,
    y: int,
) -> tuple[int, int, int]:
    clamped_x = min(max(x, 0), width - 1)
    clamped_y = min(max(y, 0), height - 1)
    return pixels[clamped_y * width + clamped_x]


def _trace_white_edge(
    pixels: Sequence[tuple[int, int, int]],
    *,
    width: int,
    height: int,
    start_x: int,
    y: int,
    step: int,
    limit: int,
) -> int:
    x = start_x
    last_white = start_x
    while True:
        next_x = x + step
        if step < 0 and next_x < limit:
            break
        if step > 0 and next_x > limit:
            break
        if not _is_near_white_pixel(_pixel_at(pixels, width, height, next_x, y)):
            break
        last_white = next_x
        x = next_x
    return last_white


def _white_run_padding_rows(top: int, bottom: int) -> tuple[int, ...]:
    height = max(bottom - top, 1)
    inset = min(max(height // 10, 2), max(height // 3, 2))
    mid = top + height // 2
    rows = (min(top + inset, bottom - 1), mid, max(bottom - 1 - inset, top))
    unique: list[int] = []
    for row in rows:
        if row not in unique:
            unique.append(row)
    return tuple(unique)


def _region_white_stats(
    pixels: Sequence[tuple[int, int, int]],
    *,
    width: int,
    height: int,
    bounds: tuple[int, int, int, int],
) -> tuple[float, float, int]:
    left, top, right, bottom = bounds
    white = 0
    green = 0
    dark = 0
    sampled = 0
    for y in range(max(top, 0), min(bottom, height), WHITE_BUBBLE_SAMPLE_STEP):
        for x in range(max(left, 0), min(right, width), WHITE_BUBBLE_SAMPLE_STEP):
            pixel = _pixel_at(pixels, width, height, x, y)
            sampled += 1
            if _is_near_white_pixel(pixel):
                white += 1
            if is_wechat_outgoing_green(pixel):
                green += 1
            if _is_dark_text_pixel(pixel):
                dark += 1
    if sampled <= 0:
        return 0.0, 0.0, 0
    return white / sampled, green / sampled, dark


def detect_left_white_text_bubbles(
    image: Any,
    *,
    media_regions: Sequence[MediaRegion] = (),
) -> list[tuple[int, int, int, int]]:
    sample_source = _image_sample_source(image)
    if sample_source is None:
        return []
    pixels, width, height = sample_source
    view = chat_viewport_bounds(width, height)
    scan_x = min(max(round(width * WHITE_BUBBLE_SCAN_X_RATIO), 0), width - 1)
    min_height = max(round(width * WHITE_BUBBLE_MIN_HEIGHT_RATIO), 1)
    left_limit = max(view[0], avatar_strip_right(width))
    right_limit = min(view[2] - 1, width - 1)
    regions: list[tuple[int, int, int, int]] = []
    y = view[1]
    view_bottom = min(view[3], height)
    while y < view_bottom:
        if not _is_near_white_pixel(_pixel_at(pixels, width, height, scan_x, y)):
            y += 1
            continue
        top = y
        y += 1
        while y < view_bottom and _is_near_white_pixel(_pixel_at(pixels, width, height, scan_x, y)):
            y += 1
        bottom = y
        if bottom - top < min_height:
            continue
        left = scan_x
        right = scan_x
        for row in _white_run_padding_rows(top, bottom):
            left = min(
                left,
                _trace_white_edge(
                    pixels,
                    width=width,
                    height=height,
                    start_x=scan_x,
                    y=row,
                    step=-1,
                    limit=left_limit,
                ),
            )
            right = max(
                right,
                _trace_white_edge(
                    pixels,
                    width=width,
                    height=height,
                    start_x=scan_x,
                    y=row,
                    step=1,
                    limit=right_limit,
                ),
            )
        bounds = (left, top, right + 1, bottom)
        if bounds[2] - bounds[0] < min_height or bounds[3] - bounds[1] < min_height:
            continue
        white_fraction, green_fraction, dark_pixels = _region_white_stats(
            pixels,
            width=width,
            height=height,
            bounds=bounds,
        )
        if white_fraction < WHITE_BUBBLE_WHITE_FRACTION:
            continue
        if green_fraction >= WHITE_BUBBLE_GREEN_FRACTION:
            continue
        if dark_pixels < WHITE_BUBBLE_MIN_DARK_PIXELS:
            continue
        if any(
            _overlap_ratio(bounds, (region.left, region.top, region.right, region.bottom)) > 0.15
            for region in media_regions
        ):
            continue
        regions.append(bounds)
    regions.sort(key=lambda item: (item[1], item[0]))
    return regions


def _crop_white_bubble_image(image: Any, bounds: tuple[int, int, int, int]) -> Any | None:
    try:
        from PIL import Image
    except ImportError:
        LOGGER.warning("Pillow is required for visual WeChat chat parsing")
        return None
    left, top, right, bottom = bounds
    cropped = image.crop((left, top, right, bottom))
    if cropped.width <= 0 or cropped.height <= 0:
        return None
    border = WHITE_BUBBLE_OCR_BORDER
    padded = Image.new(
        "RGB",
        (cropped.width + border * 2, cropped.height + border * 2),
        (255, 255, 255),
    )
    padded.paste(cropped, (border, border))
    return padded


def _white_bubble_cache_key(cropped: Any) -> str:
    return hashlib.sha256(cropped.tobytes()).hexdigest()


def _cache_white_bubble_ocr(key: str, text: str) -> None:
    _WHITE_BUBBLE_OCR_CACHE[key] = text
    _WHITE_BUBBLE_OCR_CACHE.move_to_end(key)
    while len(_WHITE_BUBBLE_OCR_CACHE) > WHITE_BUBBLE_OCR_CACHE_SIZE:
        _WHITE_BUBBLE_OCR_CACHE.popitem(last=False)


def _cached_white_bubble_ocr(key: str) -> str | None:
    if key not in _WHITE_BUBBLE_OCR_CACHE:
        return None
    _WHITE_BUBBLE_OCR_CACHE.move_to_end(key)
    return _WHITE_BUBBLE_OCR_CACHE[key]


def _extract_white_bubble_text_from_tsv(tsv: str) -> str:
    lines = [
        item
        for item in parse_tesseract_tsv(tsv)
        if item.text.strip() and not is_suspicious_ascii_ocr_box(item)
    ]
    text = " ".join(item.text.strip() for item in lines).strip()
    seconds = voice_duration_seconds_from_ocr(text)
    if seconds is not None and (
        is_garbled_ocr_text(text) or is_voice_duration(text) or len(compact_ocr_text(text)) <= 8
    ):
        return f'{seconds}"'
    if not text or text in SKIP_TEXTS or is_garbled_ocr_text(text) or is_time_divider(text):
        return ""
    return text


def _ocr_padded_white_bubble(
    cropped: Any,
    *,
    runner: Callable[..., subprocess.CompletedProcess[str]],
) -> str:
    with tempfile.TemporaryDirectory() as tmp:
        image_path = Path(tmp) / "bubble.png"
        _prepare_ocr_image(cropped).save(image_path)
        tsv = run_tesseract_tsv(image_path, runner=runner, psm="6")
        text = _extract_white_bubble_text_from_tsv(tsv)
        if text:
            return text
        zh_tsv = run_tesseract_tsv(image_path, runner=runner, psm="7", lang="chi_sim")
        return _extract_white_bubble_text_from_tsv(zh_tsv)


def _bubble_overlaps_bounds(bubble: ChatBubble, bounds: tuple[int, int, int, int]) -> bool:
    return (
        _overlap_ratio((bubble.left, bubble.top, bubble.right, bubble.bottom), bounds)
        > WHITE_BUBBLE_OVERLAP_RATIO
        or _overlap_ratio(bounds, (bubble.left, bubble.top, bubble.right, bubble.bottom))
        > WHITE_BUBBLE_OVERLAP_RATIO
    )


def _is_suspicious_chat_bubble(bubble: ChatBubble) -> bool:
    return is_garbled_ocr_text(bubble.text) or is_suspicious_ascii_ocr_box(
        OcrBox(
            text=bubble.text,
            left=bubble.left,
            top=bubble.top,
            right=bubble.right,
            bottom=bubble.bottom,
        )
    )


def _has_usable_left_text_bubble(
    bubbles: Sequence[ChatBubble],
    bounds: tuple[int, int, int, int],
) -> bool:
    return any(
        bubble.side == "left"
        and bubble.message_type in {"text", "voice"}
        and bubble.text.strip()
        and not _is_suspicious_chat_bubble(bubble)
        and _bubble_overlaps_bounds(bubble, bounds)
        for bubble in bubbles
    )


def apply_incoming_white_bubble_fallback(
    bubbles: Sequence[ChatBubble],
    image: Any,
    *,
    media_regions: Sequence[MediaRegion] = (),
    runner: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
    max_ocr_bubbles: int = WHITE_BUBBLE_FALLBACK_MAX,
) -> list[ChatBubble]:
    detected = detect_left_white_text_bubbles(image, media_regions=media_regions)
    missing = [bounds for bounds in detected if not _has_usable_left_text_bubble(bubbles, bounds)]
    missing.sort(key=lambda item: item[3], reverse=True)
    recovered: list[ChatBubble] = []
    remaining_ocr = max(max_ocr_bubbles, 0)
    for bounds in missing:
        cropped = _crop_white_bubble_image(image, bounds)
        if cropped is None:
            continue
        cache_key = _white_bubble_cache_key(cropped)
        cached = _cached_white_bubble_ocr(cache_key)
        if cached is None:
            if remaining_ocr <= 0:
                continue
            cached = _ocr_padded_white_bubble(cropped, runner=runner)
            _cache_white_bubble_ocr(cache_key, cached)
            remaining_ocr -= 1
        if not cached:
            continue
        classified = classify_visual_text(cached)
        recovered.append(
            ChatBubble(
                text=voice_event_text(cached) if classified == "voice" else cached,
                left=bounds[0],
                top=bounds[1],
                right=bounds[2],
                bottom=bounds[3],
                side="left",
                message_type="voice" if classified == "voice" else "text",
            )
        )
    kept = list(bubbles)
    if recovered:
        kept = [
            bubble
            for bubble in bubbles
            if not (
                bubble.side == "left"
                and bubble.message_type == "text"
                and _is_suspicious_chat_bubble(bubble)
                and any(_bubble_overlaps_bounds(bubble, bounds) for bounds in missing)
            )
        ]
        kept.extend(recovered)
    kept = recover_visual_voice_bubbles(
        kept,
        image=image,
        screen_width=int(getattr(image, "size", (0, 0))[0] or 0),
    )
    kept.sort(key=lambda item: (item.top, item.left))
    return kept


def _ocr_media_duration_badge(
    image: Any,
    bounds: tuple[int, int, int, int],
    *,
    runner: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
) -> str | None:
    left, top, right, bottom = bounds
    bw = right - left
    bh = bottom - top
    if bw < 60 or bh < 40:
        return None
    crop_box = (
        max(left + int(bw * 0.45), 0),
        max(top + int(bh * 0.70), 0),
        min(right, image.width),
        min(bottom, image.height),
    )
    if crop_box[2] - crop_box[0] < 16 or crop_box[3] - crop_box[1] < 10:
        return None
    try:
        from PIL import Image
    except ImportError:
        return None
    cropped = image.crop(crop_box).convert("L")
    sample_pixels = list(cropped.getdata())
    if not sample_pixels:
        return None
    bright_ratio = sum(1 for value in sample_pixels if value >= 175) / len(sample_pixels)
    if bright_ratio < 0.004 or bright_ratio > 0.55:
        return None
    upscaled = cropped.resize(
        (max(cropped.width * 3, 1), max(cropped.height * 3, 1)),
        Image.Resampling.LANCZOS,
    )
    binary = upscaled.point(lambda p: 0 if p >= 175 else 255)
    buffer = io.BytesIO()
    binary.save(buffer, format="PNG")
    try:
        result = runner(
            [
                "tesseract",
                "stdin",
                "stdout",
                "--oem",
                VISUAL_OCR_OEM,
                "--psm",
                "7",
                "-c",
                "tessedit_char_whitelist=0123456789:",
            ],
            input=buffer.getvalue(),
            capture_output=True,
            timeout=min(VISUAL_OCR_TIMEOUT_SECONDS, 5),
            env={**os.environ, "OMP_THREAD_LIMIT": VISUAL_OCR_OMP_THREAD_LIMIT},
            check=False,
        )
    except Exception:
        return None
    if getattr(result, "returncode", 1) != 0:
        return None
    raw = result.stdout
    text = raw.decode("utf-8", errors="ignore") if isinstance(raw, bytes) else str(raw or "")
    for token in re.findall(r"\d{1,2}:\d{2}", text):
        if is_duration_badge(token) and video_duration_seconds_from_text(token) is not None:
            return token
    return None


def _upgrade_media_bubbles_with_duration_badge(
    bubbles: Sequence[ChatBubble],
    image: Any,
    *,
    runner: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
) -> list[ChatBubble]:
    updated: list[ChatBubble] = []
    for bubble in bubbles:
        if bubble.side == "left" and (
            bubble.message_type == "image"
            or (bubble.message_type == "video" and bubble.text == "[视频]")
        ):
            badge = _ocr_media_duration_badge(
                image,
                (bubble.left, bubble.top, bubble.right, bubble.bottom),
                runner=runner,
            )
            if badge is not None:
                updated.append(
                    ChatBubble(
                        text=badge,
                        left=bubble.left,
                        top=bubble.top,
                        right=bubble.right,
                        bottom=bubble.bottom,
                        side=bubble.side,
                        message_type="video",
                        role=bubble.role,
                        is_downloading=bubble.is_downloading,
                    )
                )
                continue
        updated.append(bubble)
    return updated


def parse_visual_chat_bubbles(
    png: bytes,
    *,
    tsv: str | None = None,
    media_regions: Sequence[MediaRegion] | None = None,
    runner: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
    enable_bubble_fallback: bool = True,
) -> tuple[list[ChatBubble], tuple[int, int]]:
    image = _load_rgb_image(png)
    if image is None:
        return [], (0, 0)
    width, height = image.size
    regions = list(media_regions) if media_regions is not None else media_regions_from_png(png)
    explicit_tsv = tsv is not None
    if tsv is None:
        tsv, bounds, _size = ocr_image_tsv(
            png,
            crop_bounds=chat_text_ocr_bounds(width, height),
            runner=runner,
        )
        lines = parse_tesseract_tsv(tsv, origin_x=bounds[0], origin_y=bounds[1])
    else:
        lines = parse_tesseract_tsv(tsv)
    bubbles = cluster_ocr_bubbles(
        lines,
        screen_width=width,
        media_regions=regions,
        image=image,
    )
    if enable_bubble_fallback and not explicit_tsv:
        bubbles = _upgrade_media_bubbles_with_duration_badge(
            bubbles,
            image,
            runner=runner,
        )
        bubbles = apply_incoming_white_bubble_fallback(
            bubbles,
            image,
            media_regions=regions,
            runner=runner,
        )
        voice_hints = [line for line in lines if line.text.strip() in VOICE_UI_LABELS]
        if voice_hints:
            bubbles = _attach_voice_bubbles_from_hints(
                bubbles,
                voice_hints,
                screen_width=width,
            )
        sample_source = _image_sample_source(image)
        bubbles = _mark_sender_label_bubbles(
            bubbles,
            pixels=sample_source[0] if sample_source is not None else None,
            screen_width=width,
            screen_height=height,
        )
    return bubbles, (width, height)


class VideoBubbleAmbiguityError(RuntimeError):
    """Raised when the target inbound video cannot be uniquely identified."""


class VideoDownloadingError(RuntimeError):
    """Raised when the target inbound video is still downloading in WeChat."""


def inbound_video_bubbles(
    bubbles: Iterable[ChatBubble],
    *,
    screen_width: int = 0,
) -> list[ChatBubble]:
    videos = []
    for item in bubbles:
        if item.side != "left" or item.message_type != "video":
            continue
        if screen_width > 0 and not is_plausible_inbound_video_bounds(
            item.left,
            item.top,
            item.right,
            item.bottom,
            screen_width=screen_width,
            require_min_size=not is_duration_badge(item.text) and item.text != "[视频]",
        ):
            continue
        if screen_width > 0 and item.left < avatar_strip_right(screen_width):
            continue
        if screen_width > 0 and is_outgoing_video_bounds(
            item.left,
            item.top,
            item.right,
            item.bottom,
            screen_width=screen_width,
        ):
            continue
        videos.append(item)
    return videos


def latest_inbound_video_bubble(
    bubbles: Iterable[ChatBubble],
    *,
    screen_width: int = 0,
) -> ChatBubble | None:
    videos = inbound_video_bubbles(bubbles, screen_width=screen_width)
    if not videos:
        return None
    return max(videos, key=lambda item: item.bottom)


def video_duration_seconds_from_text(text: str) -> int | None:
    stripped = (text or "").strip()
    if not is_duration_badge(stripped):
        return None
    minutes, seconds = stripped.split(":")
    return int(minutes) * 60 + int(seconds)


def _bounds_iou(
    left_a: int,
    top_a: int,
    right_a: int,
    bottom_a: int,
    left_b: int,
    top_b: int,
    right_b: int,
    bottom_b: int,
) -> float:
    inter_left = max(left_a, left_b)
    inter_top = max(top_a, top_b)
    inter_right = min(right_a, right_b)
    inter_bottom = min(bottom_a, bottom_b)
    inter_w = max(inter_right - inter_left, 0)
    inter_h = max(inter_bottom - inter_top, 0)
    intersection = inter_w * inter_h
    if intersection <= 0:
        return 0.0
    area_a = max(right_a - left_a, 1) * max(bottom_a - top_a, 1)
    area_b = max(right_b - left_b, 1) * max(bottom_b - top_b, 1)
    return intersection / float(area_a + area_b - intersection)


def _has_target_bounds(left: int, top: int, right: int, bottom: int) -> bool:
    return right > left and bottom > top


def match_inbound_video_bubble(
    bubbles: Iterable[ChatBubble],
    *,
    screen_width: int = 0,
    sender: str = "",
    is_group: bool = False,
    left: int = 0,
    top: int = 0,
    right: int = 0,
    bottom: int = 0,
    duration_seconds: int | None = None,
    attributed_senders: dict[tuple[int, int, int, int], str] | None = None,
) -> ChatBubble:
    """Pick the inbound video bubble that belongs to one recorded event.

    Group chats match a left-side bubble attributed to ``sender`` and, when
    available, stored bounds or duration. Private chats match by bounds,
    duration, then vertical rank. Multiple remaining candidates raise
    ``VideoBubbleAmbiguityError`` instead of exporting the wrong video.
    """
    candidates = inbound_video_bubbles(bubbles, screen_width=screen_width)
    if not candidates:
        raise VideoBubbleAmbiguityError("inbound video bubble was not found")
    sender_map = attributed_senders or {}
    target_sender = (sender or "").strip()
    if is_group and target_sender and target_sender.casefold() != "unknown":
        attributed = []
        for item in candidates:
            observed = sender_map.get((item.left, item.top, item.right, item.bottom), "")
            if observed.strip().casefold() == target_sender.casefold():
                attributed.append(item)
        if not attributed:
            raise VideoBubbleAmbiguityError(
                "no inbound video bubble matched the target group sender"
            )
        candidates = attributed
    bounds_known = _has_target_bounds(left, top, right, bottom)
    bounds_matched = False
    if bounds_known:
        overlapping = [
            item
            for item in candidates
            if _bounds_iou(left, top, right, bottom, item.left, item.top, item.right, item.bottom)
            >= 0.25
        ]
        if overlapping:
            candidates = overlapping
            bounds_matched = True
        elif len(candidates) > 1:
            raise VideoBubbleAmbiguityError(
                "stored video bounds did not uniquely match a visible bubble"
            )
    duration_matched = False
    if duration_seconds is not None:
        target_duration = int(duration_seconds)
        duration_matches = [
            item
            for item in candidates
            if video_duration_seconds_from_text(item.text) == target_duration
        ]
        if duration_matches:
            candidates = duration_matches
            duration_matched = True
        elif len(candidates) > 1:
            raise VideoBubbleAmbiguityError(
                "stored video duration did not uniquely match a visible bubble"
            )
        else:
            observed_duration = video_duration_seconds_from_text(candidates[0].text)
            if observed_duration is not None and observed_duration != target_duration:
                raise VideoBubbleAmbiguityError(
                    "stored video duration did not match the visible bubble"
                )
            if bounds_known and not bounds_matched:
                raise VideoBubbleAmbiguityError(
                    "stored video bounds and duration did not match any visible bubble"
                )
    if is_group and bounds_known and not bounds_matched and not duration_matched:
        raise VideoBubbleAmbiguityError(
            "stored group video bounds did not match any visible bubble"
        )
    if len(candidates) == 1:
        return candidates[0]
    if not is_group and not bounds_known and duration_seconds is None:
        ranked = sorted(candidates, key=lambda item: item.bottom)
        if len(ranked) == 1:
            return ranked[0]
    raise VideoBubbleAmbiguityError(
        "multiple inbound video bubbles are visible and the target event is ambiguous"
    )


def find_ocr_label(
    lines: Sequence[OcrBox],
    labels: Sequence[str] = SAVE_VIDEO_LABELS,
) -> OcrBox | None:
    for label in labels:
        compact_label = compact_ocr_text(label)
        if not compact_label:
            continue
        for line in lines:
            found = slice_ocr_box_for_label(line, label)
            if found is not None:
                return found
    return None
