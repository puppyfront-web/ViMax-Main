import asyncio
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from vimax_image_worker import worker_retry
from vimax_image_worker.concat_handler import (
    _burn_subtitles,
    _concat_videos,
    _has_audio_stream,
    _is_retryable,
    _mix_voiceovers,
    _probe_duration,
)
from vimax_image_worker.worker_retry import run_with_deadline


class _FakeReporter:
    def __init__(self):
        self.failures = []
        self.job_id = "job-test"

    async def failed(self, *, error_code, error_message, retryable):
        self.failures.append((error_code, retryable))


class RunWithDeadlineTest(unittest.TestCase):
    def test_a_job_that_exceeds_the_cap_is_reported_as_a_non_retryable_timeout(self):
        reporter = _FakeReporter()

        with mock.patch.object(worker_retry, "JOB_MAX_SECONDS", 0.05):
            run_with_deadline(asyncio.sleep(10), reporter)

        self.assertEqual(reporter.failures, [("worker.timeout", False)])

    def test_a_business_timeout_is_not_misreported_as_the_wall_clock_cap(self):
        # 业务自身的 TimeoutError 与墙钟到期同型：必须原样上抛，不能变成终态
        # worker.timeout（否则会覆写 Redis 里已落盘的结果）。
        reporter = _FakeReporter()

        async def business_timeout():
            raise TimeoutError("vendor poll timed out")

        with self.assertRaises(TimeoutError):
            run_with_deadline(business_timeout(), reporter)

        self.assertEqual(reporter.failures, [])

    def test_a_job_that_finishes_in_time_is_not_reported_as_failed(self):
        reporter = _FakeReporter()

        run_with_deadline(asyncio.sleep(0), reporter)

        self.assertEqual(reporter.failures, [])

    def test_the_cap_covers_the_longest_legit_video_job(self):
        # 编排器等待视频任务的上限是 30 分钟，worker 不能比它更早放弃。
        self.assertEqual(worker_retry.JOB_MAX_SECONDS, 30 * 60)


class FfmpegTimeoutTest(unittest.TestCase):
    def test_an_ffmpeg_timeout_counts_as_a_retryable_failure(self):
        self.assertTrue(_is_retryable(subprocess.TimeoutExpired(["ffmpeg"], 600)))

    def test_every_ffmpeg_invocation_carries_a_timeout(self):
        completed = mock.Mock(returncode=0, stdout="1.5\n", stderr="")

        with tempfile.TemporaryDirectory() as workdir, mock.patch(
            "vimax_image_worker.concat_handler.subprocess.run", return_value=completed
        ) as run:
            clip = Path(workdir) / "clip.mp4"
            _probe_duration(clip)
            _has_audio_stream(clip)
            _concat_videos([clip], Path(workdir) / "merged.mp4")
            _burn_subtitles(clip, Path(workdir) / "subs.srt", Path(workdir) / "subtitled.mp4")
            _mix_voiceovers(clip, [(Path(workdir) / "vo.mp3", 0.0)], Path(workdir) / "voiced.mp4")

        self.assertGreaterEqual(run.call_count, 7)
        for call in run.call_args_list:
            # timeout=None 会让 subprocess 永久等待，这里必须是有界正数。
            self.assertGreater(call.kwargs["timeout"], 0)


if __name__ == "__main__":
    unittest.main()
