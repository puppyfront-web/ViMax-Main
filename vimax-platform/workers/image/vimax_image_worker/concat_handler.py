"""Concat job handler — merges multiple video clips using ffmpeg."""

from __future__ import annotations

import asyncio
import logging
import os
import re
import shutil
import subprocess
import tempfile
from pathlib import Path
from typing import Any

from pydantic import BaseModel, Field

from vimax_image_worker.asset_downloader import download_objects
from vimax_image_worker.asset_uploader import upload_file
from vimax_image_worker.reporter import JobReporter
from vimax_image_worker.worker_retry import retry_backoff_seconds, run_with_deadline, should_retry

logger = logging.getLogger(__name__)

# ffprobe 只读元数据；ffmpeg 的字幕烧录要整片重编码，给足余量。
FFPROBE_TIMEOUT_SEC = 30
FFMPEG_TIMEOUT_SEC = 600

# botocore 的 5xx/容量类错误（如 S3 SlowDown）只以文本出现在 ClientError
# 消息里，无法按类型识别。
_TRANSIENT_ERROR = re.compile(r"timeout|temporarily|connection reset|slowdown|50[234]", re.IGNORECASE)


def _is_retryable(exc: Exception) -> bool:
    # boto3 网络类异常（endpoint/read 错误）继承内置 ConnectionError，ffmpeg
    # 超时抛 TimeoutExpired；其余失败（ffmpeg 退出码、片段不足）是确定性的，
    # 重试无意义。
    return (
        isinstance(exc, (TimeoutError, subprocess.TimeoutExpired, ConnectionError))
        or bool(_TRANSIENT_ERROR.search(str(exc)))
    )


class ConcatJobInput(BaseModel):
    storage_keys: list[str]
    # Per-clip subtitle text aligned with storage_keys (null = skip that clip).
    # Present only when the concat node opts into burning subtitles.
    subtitles: list[str | None] | None = None
    # Per-clip voiceover audio storage key aligned with storage_keys (null =
    # that clip has no voiceover). Mixed at each clip's start offset.
    voiceover_storage_keys: list[str | None] | None = None


class ConcatJobCallback(BaseModel):
    event_channel: str
    upload_bucket: str
    upload_prefix: str


class ConcatJobPayload(BaseModel):
    job_id: str
    job_type: str
    input: ConcatJobInput
    callback: ConcatJobCallback
    cache_key: str
    timeout_ms: int = Field(default=120_000)
    attempt: int = 0


def _check_ffmpeg() -> bool:
    """Check if ffmpeg is available on the system."""
    return shutil.which("ffmpeg") is not None


def _probe_duration(path: Path) -> float:
    """Return the clip's real duration in seconds via ffprobe."""
    result = subprocess.run(
        [
            "ffprobe", "-v", "error",
            "-show_entries", "format=duration",
            "-of", "default=noprint_wrappers=1:nokey=1",
            str(path),
        ],
        capture_output=True, text=True, timeout=FFPROBE_TIMEOUT_SEC,
    )
    if result.returncode != 0:
        raise RuntimeError(f"ffprobe failed on {path.name}: {result.stderr}")
    return float(result.stdout.strip())


def _has_audio_stream(path: Path) -> bool:
    result = subprocess.run(
        [
            "ffprobe", "-v", "error",
            "-select_streams", "a",
            "-show_entries", "stream=index",
            "-of", "csv=p=0",
            str(path),
        ],
        capture_output=True, text=True, timeout=FFPROBE_TIMEOUT_SEC,
    )
    return result.returncode == 0 and bool(result.stdout.strip())


def _format_srt_time(total_sec: float) -> str:
    ms = max(0, int(round(total_sec * 1000)))
    hours, rest = divmod(ms, 3_600_000)
    minutes, rest = divmod(rest, 60_000)
    seconds, millis = divmod(rest, 1000)
    return f"{hours:02d}:{minutes:02d}:{seconds:02d},{millis:03d}"


def _build_srt(subtitles: list[str | None], durations: list[float]) -> str:
    """Cue per clip: [clip start, clip start + min(clip duration, 8s)] so the
    text stays readable without spilling across shots."""
    lines: list[str] = []
    cursor = 0.0
    index = 1
    for text, duration in zip(subtitles, durations):
        if text and text.strip():
            end = cursor + min(duration, 8.0)
            lines.append(
                f"{index}\n{_format_srt_time(cursor)} --> {_format_srt_time(end)}\n{text.strip()}"
            )
            index += 1
        cursor += duration
    return "\n\n".join(lines) + "\n"


def _concat_videos(input_paths: list[Path], output_path: Path) -> None:
    """Concatenate videos using ffmpeg concat demuxer."""
    # Write concat file list
    concat_list = output_path.parent / "concat_list.txt"
    with open(concat_list, "w") as f:
        for p in input_paths:
            f.write(f"file '{Path(p).as_posix()}'\n")

    cmd = [
        "ffmpeg",
        "-y",
        "-f", "concat",
        "-safe", "0",
        "-i", str(concat_list),
        "-c", "copy",
        str(output_path),
    ]
    logger.info("Running: %s", " ".join(cmd))
    result = subprocess.run(cmd, capture_output=True, text=True, timeout=FFMPEG_TIMEOUT_SEC)
    if result.returncode != 0:
        raise RuntimeError(f"ffmpeg concat failed: {result.stderr}")


def _burn_subtitles(input_path: Path, srt_path: Path, output_path: Path) -> None:
    """Re-encode once with the subtitles filter (libass). CJK rendering needs
    a CJK font in the image — fonts-noto-cjk is installed in the Dockerfile,
    or point SUBTITLE_FONT at a font family fontconfig knows."""
    font = os.environ.get("SUBTITLE_FONT", "Noto Sans CJK SC")
    style = f"FontName={font},FontSize=16,Outline=1,MarginV=28,Alignment=2"
    filter_arg = f"subtitles={srt_path.as_posix()}:force_style='{style}'"
    cmd = [
        "ffmpeg", "-y",
        "-i", str(input_path),
        "-vf", filter_arg,
        "-c:v", "libx264", "-preset", "veryfast", "-crf", "20",
        "-c:a", "copy", "-movflags", "+faststart",
        str(output_path),
    ]
    logger.info("Burning subtitles: %s", " ".join(cmd))
    result = subprocess.run(cmd, capture_output=True, text=True, timeout=FFMPEG_TIMEOUT_SEC)
    if result.returncode != 0:
        raise RuntimeError(f"ffmpeg subtitle burn failed: {result.stderr}")


def _build_mix_filter(
    delays_ms: list[int],
    has_base_audio: bool,
    total_duration: float,
) -> str:
    """filter_complex graph: delay each voiceover to its clip offset, amix
    (with the video's own audio when present) without level normalization,
    then pad and trim to the video duration so a short voiceover never
    truncates the output."""
    filters: list[str] = []
    mix_inputs = ["[0:a]"] if has_base_audio else []
    for index, delay_ms in enumerate(delays_ms, start=1):
        filters.append(f"[{index}:a]adelay={delay_ms}:all=1[d{index}]")
        mix_inputs.append(f"[d{index}]")
    filters.append(
        "".join(mix_inputs)
        + f"amix=inputs={len(mix_inputs)}:normalize=0"
        + f",apad,atrim=0:{total_duration:.3f}[aout]"
    )
    return ";".join(filters)


def _voiceover_offsets(
    durations: list[float], slots: list[tuple[int, str]]
) -> list[float]:
    """Start time of each voiced clip on the concatenated timeline: the sum
    of every preceding clip's duration (voiced or not)."""
    offsets: list[float] = []
    cursor = 0.0
    voiced = {index for index, _ in slots}
    for index, duration in enumerate(durations):
        if index in voiced:
            offsets.append(cursor)
        cursor += duration
    return offsets


def _mix_voiceovers(
    video_path: Path,
    voiceovers: list[tuple[Path, float]],
    output_path: Path,
) -> None:
    """Mix per-clip voiceovers into the video at each clip's start offset."""
    total_duration = _probe_duration(video_path)
    cmd = ["ffmpeg", "-y", "-i", str(video_path)]
    for audio_path, _ in voiceovers:
        cmd += ["-i", str(audio_path)]

    delays_ms = [int(round(start_sec * 1000)) for _, start_sec in voiceovers]
    filter_complex = _build_mix_filter(
        delays_ms, _has_audio_stream(video_path), total_duration
    )
    cmd += [
        "-filter_complex", filter_complex,
        "-map", "0:v", "-map", "[aout]",
        "-c:v", "copy", "-c:a", "aac", "-b:a", "192k",
        "-movflags", "+faststart",
        str(output_path),
    ]
    logger.info("Mixing voiceovers: %s", " ".join(cmd))
    result = subprocess.run(cmd, capture_output=True, text=True, timeout=FFMPEG_TIMEOUT_SEC)
    if result.returncode != 0:
        raise RuntimeError(f"ffmpeg voiceover mix failed: {result.stderr}")


async def _run_concat(payload: ConcatJobPayload, redis_client) -> None:
    reporter = JobReporter(redis_client, payload.callback.event_channel, payload.job_id)
    await reporter.started()

    if not _check_ffmpeg():
        raise RuntimeError("ffmpeg not found on system PATH")

    workdir = Path(tempfile.mkdtemp(prefix=f"vimax-concat-{payload.job_id}-"))
    try:
        storage_keys = payload.input.storage_keys
        if len(storage_keys) < 2:
            raise ValueError("Need at least 2 video clips to concatenate")

        await reporter.progress(10, f"Downloading {len(storage_keys)} video clips")

        # Download all videos
        local_paths = download_objects(
            storage_keys,
            workdir,
            bucket=payload.callback.upload_bucket,
        )

        subtitles = payload.input.subtitles
        voiceover_keys = payload.input.voiceover_storage_keys or []
        voiceover_slots = [
            (index, key) for index, key in enumerate(voiceover_keys) if key
        ]
        need_durations = bool(subtitles and any(t and t.strip() for t in subtitles)) or bool(
            voiceover_slots
        )

        durations: list[float] | None = None
        output_path = workdir / f"{payload.job_id}_merged.mp4"
        if need_durations:
            durations = [await asyncio.to_thread(_probe_duration, p) for p in local_paths]

        if subtitles and any(text and text.strip() for text in subtitles):
            await reporter.progress(30, "Building subtitle track")
            srt_path = workdir / "subtitles.srt"
            srt_path.write_text(
                _build_srt(subtitles, durations or [0.0] * len(local_paths)),
                encoding="utf-8",
            )
            await reporter.progress(40, "Concatenating + burning subtitles")
            burned_path = workdir / f"{payload.job_id}_subtitled.mp4"
            await asyncio.to_thread(_concat_videos, local_paths, output_path)
            await asyncio.to_thread(_burn_subtitles, output_path, srt_path, burned_path)
            output_path = burned_path
        else:
            await reporter.progress(40, "Concatenating videos with ffmpeg")
            await asyncio.to_thread(_concat_videos, local_paths, output_path)

        if voiceover_slots and durations:
            await reporter.progress(60, "Mixing voiceover audio")
            slots = [slot for slot in voiceover_slots if slot[0] < len(durations)]
            audio_dir = workdir / "audio"
            audio_dir.mkdir(exist_ok=True)
            audio_paths = download_objects(
                [key for _, key in slots],
                audio_dir,
                bucket=payload.callback.upload_bucket,
            )
            offsets = _voiceover_offsets(durations, slots)
            mixed_path = workdir / f"{payload.job_id}_voiced.mp4"
            await asyncio.to_thread(
                _mix_voiceovers,
                output_path,
                list(zip((Path(p) for p in audio_paths), offsets)),
                mixed_path,
            )
            output_path = mixed_path

        await reporter.progress(80, "Uploading merged video")

        meta = upload_file(
            output_path,
            bucket=payload.callback.upload_bucket,
            prefix=payload.callback.upload_prefix,
        )

        await reporter.completed(
            {
                "storage_key": meta["storage_key"],
                "width": meta["width"],
                "height": meta["height"],
                "sha256": meta["sha256"],
                "mime_type": meta["mime_type"],
                "size_bytes": meta["size_bytes"],
            }
        )
    except Exception as exc:
        logger.exception("Concat job %s failed", payload.job_id)
        retryable = _is_retryable(exc)
        if should_retry(payload.attempt, retryable):
            delay = retry_backoff_seconds(payload.attempt)
            await asyncio.sleep(delay)
            retry_payload = payload.model_copy(update={"attempt": payload.attempt + 1})
            reporter.requeue("vimax:queue:q.concat.std", retry_payload.model_dump(mode="json"))
            return
        await reporter.failed(
            error_code="concat.failed",
            error_message=str(exc),
            retryable=retryable,
        )
    finally:
        shutil.rmtree(workdir, ignore_errors=True)


def handle_concat_job(raw: dict[str, Any], redis_client) -> None:
    payload = ConcatJobPayload.model_validate(raw)
    run_with_deadline(
        _run_concat(payload, redis_client),
        JobReporter(redis_client, payload.callback.event_channel, payload.job_id),
    )
