"""Local fast/slow split: unambiguous single-operation ffmpeg edits on the Pi.

Only four strictly unambiguous instructions are handled locally (exact
time-range trim, mute, compress, explicit speed change). Everything semantic,
creative, ambiguous, multi-step, or failing locally returns ``None`` / a
failure result so the caller transparently falls back to the normal Drive
upload and Astra worker queue. The module is topic agnostic.
"""

from __future__ import annotations

import logging
import os
import re
import shutil
import subprocess
import threading
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from pathlib import Path

LOGGER = logging.getLogger(__name__)

FAST_PATH_DIRNAME = "fast_path"
FAST_PATH_SUFFIX = ".mp4"
FAST_PATH_PARTIAL_SUFFIX = ".part.mp4"
DEFAULT_TIMEOUT_SECONDS = 120.0
DEFAULT_MIN_FREE_BYTES = 512 * 1024 * 1024
NICE_LEVEL = 10
MIN_TRIM_SECONDS = 0.5
MIN_SPEED = 0.25
MAX_SPEED = 4.0
PROBE_TIMEOUT_SECONDS = 20.0

_SAFE_STEM = re.compile(r"[^A-Za-z0-9_.-]+")

WhichFunc = Callable[[str], str | None]
RunnerFunc = Callable[..., "subprocess.CompletedProcess[bytes]"]
DiskUsageFunc = Callable[[Path], "shutil._ntuple_diskusage"]


@dataclass(frozen=True)
class LocalFastPathConfig:
    enabled: bool = True
    timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS
    min_free_bytes: int = DEFAULT_MIN_FREE_BYTES


@dataclass(frozen=True)
class LocalFastPathPlan:
    operation: str  # trim | mute | compress | speed
    start_seconds: float | None = None
    end_seconds: float | None = None
    speed: float | None = None

    @property
    def caption(self) -> str:
        if self.operation == "trim":
            start = format_timestamp(self.start_seconds or 0.0)
            end = format_timestamp(self.end_seconds or 0.0)
            return f"已帮你完成本地剪辑处理（截取 {start}–{end}），请查收。"
        if self.operation == "mute":
            return "已帮你去掉视频原声，请查收。"
        if self.operation == "compress":
            return "已帮你压缩视频，请查收。"
        speed = self.speed or 1.0
        return f"已帮你调整为 {format_speed(speed)}x 倍速，请查收。"


@dataclass
class LocalFastPathResult:
    success: bool
    reason: str
    output_path: Path | None = None
    output_bytes: int = 0
    duration_ms: int = 0


def format_timestamp(seconds: float) -> str:
    seconds = max(float(seconds), 0.0)
    whole = int(seconds)
    fraction = seconds - whole
    hours, rest = divmod(whole, 3600)
    minutes, secs = divmod(rest, 60)
    frac = f"{fraction:.3f}".rstrip("0").rstrip(".")[1:] if fraction else ""
    if hours:
        return f"{hours}:{minutes:02d}:{secs:02d}{frac}"
    return f"{minutes}:{secs:02d}{frac}"


def format_speed(speed: float) -> str:
    text = f"{float(speed):.3f}".rstrip("0").rstrip(".")
    return text or "1"


# --------------------------------------------------------------------------- intent

_LEADING_MENTION = re.compile(r"^(?:@\s*zacks[\s\u2005\u00a0\u200b:：,，]*)+", re.IGNORECASE)

_BLOCKLIST = (
    "高光",
    "精彩",
    "集锦",
    "朋友圈",
    "大片",
    "风格",
    "滤镜",
    "调色",
    "字幕",
    "配音",
    "解说",
    "旁白",
    "bgm",
    "配乐",
    "背景音乐",
    "音乐",
    "转场",
    "特效",
    "卡点",
    "封面",
    "标题",
    "分析",
    "点评",
    "动作",
    "技术",
    "姿势",
    "教学",
    "纠错",
    "建议",
    "评价",
    "看看",
    "帮我看",
    "精剪",
    "混剪",
    "拼接",
    "合并",
    "加文字",
    "文字",
    "去水印",
    "水印",
    "抠图",
    "美颜",
    "画质修复",
    "超分",
    "ai",
    "自动",
    "然后",
    "并且",
    "同时",
    "再加",
    "之后",
    "接着",
)

_FILLERS = (
    "麻烦你",
    "麻烦",
    "帮我把",
    "帮我",
    "帮忙",
    "请你",
    "请",
    "把这个视频",
    "把这段视频",
    "把视频",
    "这个视频",
    "这段视频",
    "该视频",
    "视频",
    "给我",
    "一下",
    "吧",
    "谢谢",
    "please",
    "this video",
    "thisvideo",
    "thevideo",
    "the video",
    "video",
)

_PUNCT = re.compile(r"[\s\u2005\u00a0\u200b，,。!！?？、]+")

_NUM = r"\d+(?:\.\d+)?"
_TS = (
    rf"(?:\d{{1,2}}:\d{{1,2}}:\d{{1,2}}(?:\.\d+)?"
    rf"|\d{{1,3}}:\d{{1,2}}(?:\.\d+)?"
    rf"|(?:\d+分)?(?:{_NUM})秒"
    rf"|{_NUM}s)"
)
_TRIM_VERBS = r"(?:截取|裁剪|裁切|剪切|剪辑|剪下|剪出|剪|保留|留下|trim|cut|clip)"
_RANGE_SEP = r"(?:到|至|~|-|–|—|－|～|to)"
_TRIM_RE = re.compile(
    rf"^(?:从|自)?{_TRIM_VERBS}?(?:从|自)?(?P<start>{_TS}){_RANGE_SEP}"
    rf"(?P<end>{_TS})(?:之间的部分|之间|的部分|部分|这段|的片段|片段)?$",
    re.IGNORECASE,
)
_TRIM_VERB_RE = re.compile(_TRIM_VERBS, re.IGNORECASE)

_MUTE_PHRASES = frozenset(
    {
        "去掉原声",
        "去除原声",
        "删除原声",
        "去原声",
        "去掉声音",
        "去除声音",
        "删除声音",
        "去掉音频",
        "去除音频",
        "删除音频",
        "静音",
        "消音",
        "无声",
        "removeaudio",
        "removetheaudio",
        "stripaudio",
        "mute",
    }
)

_COMPRESS_PHRASES = frozenset(
    {
        "压缩",
        "压小一点",
        "压小点",
        "压小",
        "减小体积",
        "缩小体积",
        "变小一点",
        "变小点",
        "compress",
    }
)

_SPEED_PATTERNS = (
    re.compile(
        rf"^(?:调整为|调成|改成|变成|设置为)?(?P<speed>{_NUM})(?:倍速|倍|x)$", re.IGNORECASE
    ),
    re.compile(rf"^speed(?:up)?(?:to)?(?P<speed>{_NUM})x?$", re.IGNORECASE),
    re.compile(rf"^(?P<speed>{_NUM})xspeed$", re.IGNORECASE),
    re.compile(rf"^加速(?P<speed>{_NUM})(?:倍|x)$", re.IGNORECASE),
    re.compile(rf"^慢放(?P<speed>{_NUM})(?:倍|x)$", re.IGNORECASE),
)


def _normalize(instruction: str) -> str:
    text = (instruction or "").strip()
    text = _LEADING_MENTION.sub("", text).strip()
    return text


def _strip_fillers(text: str) -> str:
    compact = _PUNCT.sub("", text).lower()
    changed = True
    while changed and compact:
        changed = False
        for filler in _FILLERS:
            if compact.startswith(filler):
                compact = compact[len(filler) :]
                changed = True
            if compact.endswith(filler) and compact != filler:
                compact = compact[: -len(filler)]
                changed = True
    return compact


def _parse_timestamp(token: str) -> float | None:
    token = token.strip().lower()
    try:
        if ":" in token:
            parts = token.split(":")
            if len(parts) == 3:
                hours, minutes, seconds = int(parts[0]), int(parts[1]), float(parts[2])
                if minutes >= 60 or seconds >= 60:
                    return None
                return hours * 3600 + minutes * 60 + seconds
            if len(parts) == 2:
                minutes, seconds = int(parts[0]), float(parts[1])
                if seconds >= 60:
                    return None
                return minutes * 60 + seconds
            return None
        if token.endswith("s"):
            return float(token[:-1])
        if "分" in token:
            minutes_text, _, rest = token.partition("分")
            minutes = float(minutes_text)
            seconds = float(rest[:-1]) if rest.endswith("秒") and rest[:-1] else 0.0
            if seconds >= 60:
                return None
            return minutes * 60 + seconds
        if token.endswith("秒"):
            return float(token[:-1])
    except ValueError:
        return None
    return None


def parse_local_fast_path_intent(instruction: str) -> LocalFastPathPlan | None:
    """Return a local plan only for strictly unambiguous single operations."""
    text = _normalize(instruction)
    if not text:
        return None
    lowered = text.lower()
    if any(keyword in lowered for keyword in _BLOCKLIST):
        return None
    core = _strip_fillers(text)
    if not core:
        return None

    matches: list[LocalFastPathPlan] = []

    trim_match = _TRIM_RE.match(core)
    if trim_match is not None:
        start = _parse_timestamp(trim_match.group("start"))
        end = _parse_timestamp(trim_match.group("end"))
        if start is None or end is None:
            return None
        if not (start >= 0 and start < end and (end - start) >= MIN_TRIM_SECONDS):
            return None
        matches.append(LocalFastPathPlan("trim", start_seconds=start, end_seconds=end))
    elif _TRIM_VERB_RE.search(core) and re.search(r"\d", core):
        # Looks like a trim request but is not an exact, clean range.
        return None

    if core in _MUTE_PHRASES:
        matches.append(LocalFastPathPlan("mute"))
    if core in _COMPRESS_PHRASES:
        matches.append(LocalFastPathPlan("compress"))

    for pattern in _SPEED_PATTERNS:
        speed_match = pattern.match(core)
        if speed_match is None:
            continue
        try:
            speed = float(speed_match.group("speed"))
        except ValueError:
            return None
        if core.startswith("慢放") and speed > 1.0:
            # "慢放2倍" is ambiguous (half speed vs 2x); let Astra decide.
            return None
        if not (MIN_SPEED <= speed <= MAX_SPEED) or abs(speed - 1.0) < 1e-9:
            return None
        matches.append(LocalFastPathPlan("speed", speed=speed))
        break

    if len(matches) != 1:
        return None
    return matches[0]


# --------------------------------------------------------------------------- executor


def fast_path_dir(media_dir: Path) -> Path:
    return Path(media_dir) / FAST_PATH_DIRNAME


def _resolve(path: Path) -> Path:
    try:
        return path.resolve()
    except OSError:
        return path


def _unlink_quietly(path: Path) -> None:
    try:
        path.unlink(missing_ok=True)
    except OSError:
        LOGGER.warning("local fast path temp cleanup failed name=%s", path.name)


def _fmt(value: float) -> str:
    return f"{float(value):.3f}".rstrip("0").rstrip(".")


def atempo_chain(speed: float) -> str:
    """Build an ``atempo`` chain; each filter only accepts [0.5, 2.0]."""
    remaining = float(speed)
    parts: list[float] = []
    while remaining > 2.0 + 1e-9:
        parts.append(2.0)
        remaining /= 2.0
    while remaining < 0.5 - 1e-9:
        parts.append(0.5)
        remaining /= 0.5
    parts.append(remaining)
    return ",".join(f"atempo={_fmt(part)}" for part in parts)


_ENCODE_VIDEO = [
    "-c:v",
    "libx264",
    "-preset",
    "ultrafast",
    "-crf",
    "24",
    "-threads",
    "2",
    "-pix_fmt",
    "yuv420p",
]
_ENCODE_AUDIO = ["-c:a", "aac", "-b:a", "96k"]


def _prefix(ffmpeg: str, nice: str | None) -> list[str]:
    command: list[str] = []
    if nice:
        command.extend([nice, "-n", str(NICE_LEVEL)])
    command.extend([ffmpeg, "-nostdin", "-hide_banner", "-loglevel", "error", "-y"])
    return command


def build_trim_command(
    ffmpeg: str,
    source: Path,
    dest: Path,
    start: float,
    end: float,
    *,
    nice: str | None = None,
) -> list[str]:
    return [
        *_prefix(ffmpeg, nice),
        "-ss",
        _fmt(start),
        "-to",
        _fmt(end),
        "-i",
        str(source),
        *_ENCODE_VIDEO,
        "-movflags",
        "+faststart",
        "-map",
        "0:v:0",
        "-map",
        "0:a:0?",
        *_ENCODE_AUDIO,
        "-f",
        "mp4",
        str(dest),
    ]


def build_mute_command(
    ffmpeg: str,
    source: Path,
    dest: Path,
    *,
    nice: str | None = None,
    reencode: bool = False,
) -> list[str]:
    video = list(_ENCODE_VIDEO) if reencode else ["-c:v", "copy"]
    return [
        *_prefix(ffmpeg, nice),
        "-i",
        str(source),
        "-map",
        "0:v:0",
        "-an",
        *video,
        "-movflags",
        "+faststart",
        "-f",
        "mp4",
        str(dest),
    ]


def build_compress_command(
    ffmpeg: str, source: Path, dest: Path, *, nice: str | None = None
) -> list[str]:
    return [
        *_prefix(ffmpeg, nice),
        "-i",
        str(source),
        "-vf",
        "scale='min(1280,iw)':'min(720,ih)':force_original_aspect_ratio=decrease:"
        "force_divisible_by=2",
        "-r",
        "30",
        "-c:v",
        "libx264",
        "-preset",
        "ultrafast",
        "-crf",
        "28",
        "-threads",
        "2",
        "-pix_fmt",
        "yuv420p",
        "-movflags",
        "+faststart",
        "-map",
        "0:v:0",
        "-map",
        "0:a:0?",
        *_ENCODE_AUDIO,
        "-f",
        "mp4",
        str(dest),
    ]


def build_speed_command(
    ffmpeg: str,
    source: Path,
    dest: Path,
    speed: float,
    *,
    nice: str | None = None,
    with_audio: bool = True,
) -> list[str]:
    video_filter = f"setpts={_fmt(1.0 / float(speed))}*PTS"
    command = [*_prefix(ffmpeg, nice), "-i", str(source)]
    if with_audio:
        command.extend(
            [
                "-filter_complex",
                f"[0:v:0]{video_filter}[v];[0:a:0]{atempo_chain(speed)}[a]",
                "-map",
                "[v]",
                "-map",
                "[a]",
            ]
        )
    else:
        command.extend(["-vf", video_filter, "-map", "0:v:0", "-an"])
    command.extend([*_ENCODE_VIDEO, "-movflags", "+faststart"])
    if with_audio:
        command.extend(_ENCODE_AUDIO)
    command.extend(["-f", "mp4", str(dest)])
    return command


class _StepFailure(Exception):
    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


class LocalFastPathProcessor:
    """Runs one local ffmpeg plan with the same safety discipline as pre-compression."""

    def __init__(
        self,
        media_dir: Path,
        config: LocalFastPathConfig | None = None,
        *,
        which: WhichFunc = shutil.which,
        runner: RunnerFunc = subprocess.run,
        disk_usage: DiskUsageFunc = shutil.disk_usage,
    ):
        self.media_dir = Path(media_dir)
        self.config = config or LocalFastPathConfig()
        self._which = which
        self._runner = runner
        self._disk_usage = disk_usage
        self._active: set[Path] = set()
        self._active_lock = threading.Lock()

    @property
    def temp_dir(self) -> Path:
        return fast_path_dir(self.media_dir)

    def active_paths(self) -> set[Path]:
        with self._active_lock:
            return set(self._active)

    def protect(self, path: Path) -> None:
        with self._active_lock:
            self._active.add(_resolve(Path(path)))

    def release(self, path: Path) -> None:
        with self._active_lock:
            self._active.discard(_resolve(Path(path)))

    def cleanup_stale(self) -> list[Path]:
        return cleanup_stale_fast_path_files(self.media_dir, protected_paths=self.active_paths())

    def _run(self, command: list[str], timeout: float) -> subprocess.CompletedProcess[bytes]:
        try:
            return self._runner(
                command,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                timeout=max(float(timeout), 1.0),
                check=False,
            )
        except subprocess.TimeoutExpired as exc:
            raise _StepFailure("ffmpeg_timeout") from exc
        except (OSError, subprocess.SubprocessError) as exc:
            raise _StepFailure(f"ffmpeg_error:{type(exc).__name__}") from exc

    def _probe(self, source: Path, entries: list[str], *, select: str | None = None) -> str | None:
        ffprobe = self._which("ffprobe")
        if not ffprobe:
            return None
        command = [ffprobe, "-v", "error"]
        if select:
            command.extend(["-select_streams", select])
        command.extend([*entries, "-of", "csv=p=0", str(source)])
        try:
            completed = self._runner(
                command,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                timeout=PROBE_TIMEOUT_SECONDS,
                check=False,
            )
        except (OSError, subprocess.SubprocessError):
            return None
        if getattr(completed, "returncode", 1) != 0:
            return None
        out = getattr(completed, "stdout", b"") or b""
        return out.decode("utf-8", "replace") if isinstance(out, bytes) else str(out)

    def probe_duration(self, source: Path) -> float | None:
        text = self._probe(source, ["-show_entries", "format=duration"])
        if text is None:
            return None
        try:
            return float(text.strip().splitlines()[0])
        except (ValueError, IndexError):
            return None

    def probe_has_audio(self, source: Path) -> bool | None:
        text = self._probe(source, ["-show_entries", "stream=index"], select="a")
        if text is None:
            return None
        return bool(text.strip())

    def _encode(self, command: list[str], partial: Path, timeout: float) -> bool:
        _unlink_quietly(partial)
        completed = self._run(command, timeout)
        if getattr(completed, "returncode", 1) != 0:
            stderr = getattr(completed, "stderr", b"") or b""
            stderr_text = (
                stderr.decode("utf-8", "replace") if isinstance(stderr, bytes) else str(stderr)
            )
            LOGGER.warning(
                "local fast path ffmpeg exit=%s detail=%s",
                getattr(completed, "returncode", None),
                stderr_text.strip()[-300:],
            )
            return False
        try:
            return partial.is_file() and partial.stat().st_size > 0
        except OSError:
            return False

    def execute(
        self, source: Path, plan: LocalFastPathPlan, *, event_id: str = ""
    ) -> LocalFastPathResult:
        source = Path(source)
        started = time.monotonic()
        final: Path | None = None
        partial: Path | None = None
        succeeded = False

        def result(success: bool, reason: str, **kwargs: object) -> LocalFastPathResult:
            outcome = LocalFastPathResult(
                success=success,
                reason=reason,
                duration_ms=max(int((time.monotonic() - started) * 1000), 0),
                **kwargs,  # type: ignore[arg-type]
            )
            log = LOGGER.info if success else LOGGER.warning
            log(
                "local fast path event_id=%s op=%s success=%s reason=%s duration_ms=%s",
                event_id[:12],
                plan.operation,
                success,
                reason,
                outcome.duration_ms,
            )
            return outcome

        try:
            if not self.config.enabled:
                return result(False, "disabled")
            try:
                src_size = source.stat().st_size if source.is_file() else 0
            except OSError:
                src_size = 0
            if src_size <= 0:
                return result(False, "source_missing_or_empty")
            ffmpeg = self._which("ffmpeg")
            if not ffmpeg:
                return result(False, "ffmpeg_unavailable")
            nice = self._which("nice")
            try:
                self.temp_dir.mkdir(parents=True, exist_ok=True)
            except OSError:
                return result(False, "temp_dir_unavailable")
            try:
                free_bytes = self._disk_usage(self.temp_dir).free
            except OSError:
                return result(False, "disk_usage_unavailable")
            required_free = max(int(self.config.min_free_bytes), src_size * 2)
            if free_bytes < required_free:
                LOGGER.warning(
                    "local fast path skipped: low disk space event_id=%s free_bytes=%s "
                    "required_free_bytes=%s",
                    event_id[:12],
                    free_bytes,
                    required_free,
                )
                return result(False, "disk_space_low")

            stem = _SAFE_STEM.sub("_", event_id or source.stem) or "video"
            final = self.temp_dir / f"{stem}{FAST_PATH_SUFFIX}"
            partial = self.temp_dir / f"{stem}{FAST_PATH_PARTIAL_SUFFIX}"
            self.protect(final)
            self.protect(partial)
            _unlink_quietly(final)
            _unlink_quietly(partial)
            timeout = float(self.config.timeout_seconds)

            if plan.operation == "trim":
                start = float(plan.start_seconds or 0.0)
                end = float(plan.end_seconds or 0.0)
                if not (start >= 0 and start < end and (end - start) >= MIN_TRIM_SECONDS):
                    return result(False, "invalid_trim_range")
                duration = self.probe_duration(source)
                if duration is not None and start >= duration:
                    return result(False, "trim_start_beyond_duration")
                ok = self._encode(
                    build_trim_command(ffmpeg, source, partial, start, end, nice=nice),
                    partial,
                    timeout,
                )
                if not ok:
                    return result(False, "ffmpeg_failed")
            elif plan.operation == "mute":
                ok = self._encode(
                    build_mute_command(ffmpeg, source, partial, nice=nice), partial, timeout
                )
                if not ok:
                    ok = self._encode(
                        build_mute_command(ffmpeg, source, partial, nice=nice, reencode=True),
                        partial,
                        timeout,
                    )
                if not ok:
                    return result(False, "ffmpeg_failed")
            elif plan.operation == "compress":
                ok = self._encode(
                    build_compress_command(ffmpeg, source, partial, nice=nice), partial, timeout
                )
                if not ok:
                    return result(False, "ffmpeg_failed")
                if partial.stat().st_size >= src_size:
                    return result(False, "compress_not_smaller")
            elif plan.operation == "speed":
                speed = float(plan.speed or 0.0)
                if not (MIN_SPEED <= speed <= MAX_SPEED) or abs(speed - 1.0) < 1e-9:
                    return result(False, "invalid_speed")
                has_audio = self.probe_has_audio(source)
                if has_audio is False:
                    ok = self._encode(
                        build_speed_command(
                            ffmpeg, source, partial, speed, nice=nice, with_audio=False
                        ),
                        partial,
                        timeout,
                    )
                else:
                    ok = self._encode(
                        build_speed_command(ffmpeg, source, partial, speed, nice=nice),
                        partial,
                        timeout,
                    )
                    if not ok and has_audio is None:
                        ok = self._encode(
                            build_speed_command(
                                ffmpeg, source, partial, speed, nice=nice, with_audio=False
                            ),
                            partial,
                            timeout,
                        )
                if not ok:
                    return result(False, "ffmpeg_failed")
            else:
                return result(False, "unknown_operation")

            try:
                output_bytes = partial.stat().st_size if partial.is_file() else 0
            except OSError:
                output_bytes = 0
            if output_bytes <= 0:
                return result(False, "output_missing_or_empty")
            try:
                os.replace(partial, final)
            except OSError:
                return result(False, "output_rename_failed")
            succeeded = True
            return result(True, "ok", output_path=final, output_bytes=output_bytes)
        except _StepFailure as exc:
            return result(False, exc.reason)
        except Exception as exc:  # never let the fast path break the normal pipeline
            LOGGER.warning("local fast path unexpected error=%s", type(exc).__name__)
            return result(False, f"unexpected_error:{type(exc).__name__}")
        finally:
            if partial is not None:
                _unlink_quietly(partial)
                self.release(partial)
            if final is not None and not succeeded:
                _unlink_quietly(final)
                self.release(final)


def execute_local_fast_path(
    source: Path,
    plan: LocalFastPathPlan,
    *,
    media_dir: Path,
    event_id: str = "",
    config: LocalFastPathConfig | None = None,
    processor: LocalFastPathProcessor | None = None,
) -> LocalFastPathResult:
    runner = processor or LocalFastPathProcessor(media_dir, config)
    return runner.execute(source, plan, event_id=event_id)


def cleanup_stale_fast_path_files(
    media_dir: Path,
    *,
    protected_paths: Iterable[Path] = (),
) -> list[Path]:
    """Remove fast-path temp/output files that no in-flight task owns."""
    protected = {_resolve(Path(path)) for path in protected_paths}
    directory = fast_path_dir(Path(media_dir))
    if not directory.is_dir():
        return []
    deleted: list[Path] = []
    for path in directory.iterdir():
        if not path.is_file() or _resolve(path) in protected:
            continue
        try:
            path.unlink()
        except OSError:
            LOGGER.warning("stale fast path cleanup failed name=%s", path.name)
            continue
        deleted.append(path)
    if deleted:
        LOGGER.info("stale fast path cleanup deleted=%s", len(deleted))
    return deleted
