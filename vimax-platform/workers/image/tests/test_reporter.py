import asyncio
import json
import unittest

from vimax_image_worker.reporter import RESULT_TTL_SECONDS, JobReporter, result_key

OUTPUT = {
    "storage_key": "generated/x.png",
    "width": 1024,
    "height": 1024,
    "sha256": "abc",
    "mime_type": "image/png",
    "size_bytes": 1234,
}


class _FakeRedis:
    def __init__(self):
        self.calls = []
        self.stored = {}
        self.published = []

    def set(self, key, value, ex=None):
        self.calls.append("set")
        self.stored[key] = (value, ex)

    def publish(self, channel, message):
        self.calls.append("publish")
        self.published.append((channel, message))


class JobReporterTest(unittest.TestCase):
    def setUp(self):
        self.redis = _FakeRedis()
        self.reporter = JobReporter(self.redis, "events:job:job-1", "job-1")

    def test_completed_is_persisted_before_it_is_published(self):
        asyncio.run(self.reporter.completed(OUTPUT))

        self.assertEqual(self.redis.calls, ["set", "publish"])
        value, ttl = self.redis.stored[result_key("job-1")]
        self.assertEqual(json.loads(value)["output"], OUTPUT)
        self.assertEqual(ttl, RESULT_TTL_SECONDS)
        channel, message = self.redis.published[0]
        self.assertEqual(channel, "events:job:job-1")
        self.assertEqual(json.loads(message), json.loads(value))

    def test_failed_is_persisted_before_it_is_published(self):
        asyncio.run(
            self.reporter.failed(error_code="worker.timeout", error_message="timed out", retryable=False)
        )

        self.assertEqual(self.redis.calls, ["set", "publish"])
        value, _ = self.redis.stored[result_key("job-1")]
        event = json.loads(value)
        self.assertEqual(event["type"], "failed")
        self.assertEqual(event["error_code"], "worker.timeout")

    def test_non_terminal_events_are_not_persisted(self):
        asyncio.run(self.reporter.started())
        asyncio.run(self.reporter.progress(40, "working"))

        self.assertEqual(self.redis.calls, ["publish", "publish"])
        self.assertEqual(self.redis.stored, {})


if __name__ == "__main__":
    unittest.main()
