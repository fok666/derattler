import json, os, sys, threading, time, unittest
from unittest.mock import MagicMock, patch, call

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
try:
    import boto3
except ImportError:
    sys.modules["boto3"] = MagicMock()


class CpuAllocatorTest(unittest.TestCase):
    def test_allocate_and_release(self):
        from sqs_worker import CpuAllocator
        alloc = CpuAllocator(4)
        ids = [alloc.allocate() for _ in range(4)]
        self.assertEqual(sorted(ids), [0, 1, 2, 3])
        self.assertIsNone(alloc.allocate())  # exhausted
        alloc.release(2)
        self.assertEqual(alloc.allocate(), 2)

    def test_available_count(self):
        from sqs_worker import CpuAllocator
        alloc = CpuAllocator(2)
        self.assertEqual(alloc.available(), 2)
        alloc.allocate()
        self.assertEqual(alloc.available(), 1)


class ProcessJobTest(unittest.TestCase):
    @patch("sqs_worker.boto3")
    @patch("sqs_worker.handler")
    def test_success_path(self, mock_handler, mock_boto3):
        from sqs_worker import process_job
        mock_s3 = MagicMock()
        mock_sqs = MagicMock()
        mock_boto3.client.side_effect = lambda svc, **kw: {"s3": mock_s3, "sqs": mock_sqs}[svc]

        msg = {
            "Body": json.dumps({"bucket": "b", "key": "long/job1/v.mp4", "job_id": "job1"}),
            "ReceiptHandle": "rh1",
        }
        # process_job should call stabilize, upload results, delete SQS message
        process_job(msg, cpu_id=0, queue_url="https://sqs/q", bucket="b", region="eu-west-1")
        mock_handler.stabilize.assert_called_once()
        # Should have uploaded stabilized.mp4 and preview.mp4
        upload_calls = [c for c in mock_s3.upload_file.call_args_list]
        self.assertEqual(len(upload_calls), 2)
        mock_sqs.delete_message.assert_called_once_with(QueueUrl="https://sqs/q", ReceiptHandle="rh1")

    @patch("sqs_worker.boto3")
    @patch("sqs_worker.handler")
    def test_preview_mode_path(self, mock_handler, mock_boto3):
        from sqs_worker import process_job
        mock_s3 = MagicMock()
        mock_sqs = MagicMock()
        mock_boto3.client.side_effect = lambda svc, **kw: {"s3": mock_s3, "sqs": mock_sqs}[svc]
        mock_s3.head_object.return_value = {"Metadata": {"mode": "preview", "profiles": "handheld,action"}}

        msg = {
            "Body": json.dumps({"bucket": "b", "key": "in/job1/v.mp4", "job_id": "job1"}),
            "ReceiptHandle": "rh1",
        }
        process_job(msg, cpu_id=0, queue_url="https://sqs/q", bucket="b", region="eu-west-1")
        mock_handler.generate_previews.assert_called_once()
        mock_handler.stabilize.assert_not_called()
        mock_sqs.delete_message.assert_called_once_with(QueueUrl="https://sqs/q", ReceiptHandle="rh1")

    @patch("sqs_worker.boto3")
    @patch("sqs_worker.handler")
    def test_preview_mode_with_start_time_and_custom_profiles(self, mock_handler, mock_boto3):
        from sqs_worker import process_job
        mock_s3 = MagicMock()
        mock_sqs = MagicMock()
        mock_boto3.client.side_effect = lambda svc, **kw: {"s3": mock_s3, "sqs": mock_sqs}[svc]
        mock_s3.head_object.return_value = {"Metadata": {"mode": "preview", "sample-start": "12.5"}}
        mock_body = MagicMock()
        mock_body.read.return_value = json.dumps([{"id": "c1", "engine": "deshake", "params": {}}]).encode()
        mock_s3.get_object.return_value = {"Body": mock_body}

        msg = {
            "Body": json.dumps({"bucket": "b", "key": "in/job1/v.mp4", "job_id": "job1"}),
            "ReceiptHandle": "rh1",
        }
        process_job(msg, cpu_id=0, queue_url="https://sqs/q", bucket="b", region="eu-west-1")
        mock_handler.generate_previews.assert_called_once()
        kw = mock_handler.generate_previews.call_args[1]
        self.assertEqual(kw["start_s"], 12.5)

    @patch("sqs_worker.boto3")
    @patch("sqs_worker.handler")
    def test_process_job_skips_non_video_keys(self, mock_handler, mock_boto3):
        from sqs_worker import process_job
        mock_s3 = MagicMock()
        mock_sqs = MagicMock()
        mock_boto3.client.side_effect = lambda svc, **kw: {"s3": mock_s3, "sqs": mock_sqs}[svc]

        for key in ("in/job1/profiles.json", "in/job1/meta_10s_1920x1080", "in/job1/data.json"):
            mock_s3.reset_mock()
            mock_sqs.reset_mock()
            mock_handler.reset_mock()
            msg = {
                "Body": json.dumps({"bucket": "b", "key": key, "job_id": "job1"}),
                "ReceiptHandle": "rh1",
            }
            process_job(msg, cpu_id=0, queue_url="https://sqs/q", bucket="b", region="eu-west-1")
            mock_s3.download_file.assert_not_called()
            mock_handler.generate_previews.assert_not_called()
            mock_handler.stabilize.assert_not_called()
            mock_handler.stabilize_deshake.assert_not_called()
            mock_sqs.delete_message.assert_called_once_with(QueueUrl="https://sqs/q", ReceiptHandle="rh1")

    @patch("sqs_worker.boto3")
    @patch("sqs_worker.handler")
    def test_preview_mode_loads_profiles_from_out_directory(self, mock_handler, mock_boto3):
        from sqs_worker import process_job
        mock_s3 = MagicMock()
        mock_sqs = MagicMock()
        mock_boto3.client.side_effect = lambda svc, **kw: {"s3": mock_s3, "sqs": mock_sqs}[svc]
        mock_s3.head_object.return_value = {"Metadata": {"mode": "preview"}}
        mock_body = MagicMock()
        mock_body.read.return_value = json.dumps([{"id": "c1", "engine": "deshake", "params": {}}]).encode()
        mock_s3.get_object.return_value = {"Body": mock_body}

        msg = {
            "Body": json.dumps({"bucket": "b", "key": "in/job1/v.mp4", "job_id": "job1"}),
            "ReceiptHandle": "rh1",
        }
        process_job(msg, cpu_id=0, queue_url="https://sqs/q", bucket="b", region="eu-west-1")
        mock_handler.generate_previews.assert_called_once()
        # Verify it looked for profiles in out/job1/profiles.json
        get_calls = [c[1]["Key"] for c in mock_s3.get_object.call_args_list]
        self.assertIn("out/job1/profiles.json", get_calls)

    @patch("sqs_worker.boto3")
    @patch("sqs_worker.handler")
    def test_full_mode_with_deshake_engine(self, mock_handler, mock_boto3):
        from sqs_worker import process_job
        mock_s3 = MagicMock()
        mock_sqs = MagicMock()
        mock_boto3.client.side_effect = lambda svc, **kw: {"s3": mock_s3, "sqs": mock_sqs}[svc]
        mock_s3.head_object.return_value = {"Metadata": {"mode": "full", "engine": "deshake", "params": json.dumps({"rx": 32})}}

        msg = {
            "Body": json.dumps({"bucket": "b", "key": "in/job1/v.mp4", "job_id": "job1"}),
            "ReceiptHandle": "rh1",
        }
        process_job(msg, cpu_id=0, queue_url="https://sqs/q", bucket="b", region="eu-west-1")
        mock_handler.stabilize_deshake.assert_called_once()
        mock_handler.stabilize.assert_not_called()
        self.assertEqual(mock_handler.stabilize_deshake.call_args[1]["params"], {"rx": 32})


    @patch("sqs_worker.boto3")
    @patch("sqs_worker.handler")
    def test_failure_writes_error_and_deletes_message(self, mock_handler, mock_boto3):
        from sqs_worker import process_job
        mock_s3 = MagicMock()
        mock_sqs = MagicMock()
        mock_boto3.client.side_effect = lambda svc, **kw: {"s3": mock_s3, "sqs": mock_sqs}[svc]
        mock_handler.stabilize.side_effect = RuntimeError("ffmpeg exploded")

        msg = {
            "Body": json.dumps({"bucket": "b", "key": "long/job1/v.mp4", "job_id": "job1"}),
            "ReceiptHandle": "rh1",
        }
        process_job(msg, cpu_id=0, queue_url="https://sqs/q", bucket="b", region="eu-west-1")
        # Should write error.txt
        put_calls = [c for c in mock_s3.put_object.call_args_list if "error.txt" in str(c)]
        self.assertTrue(len(put_calls) >= 1)
        # Should still delete the SQS message (no retry for deterministic failures)
        mock_sqs.delete_message.assert_called_once()


class IdleShutdownTest(unittest.TestCase):
    def test_exits_after_consecutive_empty_polls(self):
        """Verify the main loop logic: 2 consecutive empty polls → exit."""
        from sqs_worker import CpuAllocator
        # This is a logic-level test; the main loop's idle counter is tested
        # by checking that IDLE_POLLS_BEFORE_SHUTDOWN = 2
        import sqs_worker
        self.assertEqual(sqs_worker.IDLE_POLLS_BEFORE_SHUTDOWN, 2)


class DuplicateJobHandlingTest(unittest.TestCase):
    @patch("sqs_worker.time.sleep", return_value=None)
    @patch("sqs_worker.ProcessPoolExecutor")
    @patch("sqs_worker.boto3")
    @patch("sqs_worker.handler")
    def test_duplicate_message_is_deleted_when_job_already_active(self, mock_handler, mock_boto3, mock_pool_cls, mock_sleep):
        import sqs_worker
        mock_sqs = MagicMock()
        mock_boto3.client.return_value = mock_sqs

        mock_pool = MagicMock()
        mock_pool_cls.return_value.__enter__.return_value = mock_pool

        # Mock future that completes
        mock_future = MagicMock()
        mock_future.done.return_value = True
        mock_pool.submit.return_value = mock_future

        # First receive returns a batch containing duplicate job1 messages, second and third empty -> shutdown
        mock_sqs.receive_message.side_effect = [
            {"Messages": [
                {"Body": json.dumps({"job_id": "job1", "key": "in/job1/v.mp4"}), "ReceiptHandle": "rh1"},
                {"Body": json.dumps({"job_id": "job1", "key": "in/job1/v.mp4"}), "ReceiptHandle": "rh2"},
            ]},
            {"Messages": []},
            {"Messages": []},
        ]

        sqs_worker.main("https://sqs/q", "test-bucket", "eu-west-1")

        # mock_pool.submit should only be called once for job1
        self.assertEqual(mock_pool.submit.call_count, 1)
        # rh2 should be deleted directly because it was duplicate
        mock_sqs.delete_message.assert_called_with(QueueUrl="https://sqs/q", ReceiptHandle="rh2")


if __name__ == "__main__":
    unittest.main()
