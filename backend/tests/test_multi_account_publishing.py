import os
import sys
import tempfile
import unittest
from unittest.mock import MagicMock, patch

from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

# Ensure backend/ is on sys.path
BACKEND_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if BACKEND_DIR not in sys.path:
    sys.path.insert(0, BACKEND_DIR)

# Point settings to an isolated temporary SQLite database before importing app modules
_TEMP_DB_FILE = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
_TEMP_DB_FILE.close()
os.environ["DATABASE_URL"] = f"sqlite:///{_TEMP_DB_FILE.name}"
os.environ["REDIS_URL"] = "redis://127.0.0.1:1/0"
os.environ["CELERY_TASK_ALWAYS_EAGER"] = "false"

from app import database, main, tasks, worker_service  # noqa: E402
from app.instagram import InstagramAPIError  # noqa: E402
from app.models import (  # noqa: E402
    Base,
    InstagramAccount,
    Post,
    PublishingHistory,
    PublishingLog,
    PublishingQueue,
    User,
)
from app.security import encrypt_token, get_password_hash  # noqa: E402


class FakeResponse:
    def __init__(self, status_code=200, content_type="image/jpeg", content_length="1024"):
        self.status_code = status_code
        self.headers = {
            "Content-Type": content_type,
            "Content-Length": content_length,
        }
        self.closed = False

    def close(self):
        self.closed = True


class MultiAccountPublishingTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.engine = create_engine(
            f"sqlite:///{_TEMP_DB_FILE.name}",
            connect_args={"check_same_thread": False},
        )
        cls.TestingSessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=cls.engine)
        database.engine = cls.engine
        database.SessionLocal = cls.TestingSessionLocal
        tasks.SessionLocal = cls.TestingSessionLocal
        main.SessionLocal = cls.TestingSessionLocal

    def setUp(self):
        Base.metadata.drop_all(bind=self.engine)
        Base.metadata.create_all(bind=self.engine)
        self.db = self.TestingSessionLocal()

        self.user = User(
            full_name="Test Owner",
            email="owner@example.com",
            username="owner",
            password_hash=get_password_hash("testpass123"),
            role="User",
            status="Approved",
            approval_status="Approved",
            is_active=True,
        )
        self.db.add(self.user)
        self.db.commit()
        self.db.refresh(self.user)

        self.accounts = []
        for idx in range(1, 5):
            acc = InstagramAccount(
                user_id=self.user.id,
                owner_id=self.user.id,
                instagram_business_id=f"1784140000000000{idx}",
                instagram_username=f"test_account_{idx}",
                page_access_token=encrypt_token(f"fake_token_{idx}"),
                status="Connected",
                is_deleted=False,
            )
            self.db.add(acc)
            self.accounts.append(acc)
        self.db.commit()
        for acc in self.accounts:
            self.db.refresh(acc)

        def override_get_db():
            session = self.TestingSessionLocal()
            try:
                yield session
            finally:
                session.close()

        def override_current_user():
            session = self.TestingSessionLocal()
            try:
                return session.query(User).filter(User.id == self.user.id).first()
            finally:
                session.close()

        main.app.dependency_overrides[database.get_db] = override_get_db
        main.app.dependency_overrides[main.get_current_user] = override_current_user
        self.client = TestClient(main.app)

    def tearDown(self):
        main.app.dependency_overrides.clear()
        self.db.close()

    def _create_campaign_jobs(self, account_list):
        post = Post(
            user_id=self.user.id,
            caption="Multi-account campaign",
            media_url="https://example.com/image.jpg",
            media_type="IMAGE",
        )
        self.db.add(post)
        self.db.commit()
        self.db.refresh(post)

        jobs = []
        for acc in account_list:
            q = PublishingQueue(
                post_id=post.id,
                account_id=acc.id,
                status="QUEUED",
                progress_percent=0,
                current_step="Pending Queue Slot",
            )
            self.db.add(q)
            jobs.append(q)
        self.db.commit()
        for q in jobs:
            self.db.refresh(q)
        return post, jobs

    def test_four_accounts_all_publish_without_celery_worker(self):
        """
        Regression test for the reported bug:
        Previously, process_queue_task only claimed 1 job and relied on apply_async(countdown=1),
        leaving the other 3 accounts stuck in QUEUED / Pending Queue Slot.
        """
        published_for = []

        def fake_create_container(instagram_business_id, **kwargs):
            return f"container_{instagram_business_id}"

        def fake_publish_container(instagram_business_id, creation_id, **kwargs):
            published_for.append(instagram_business_id)
            return f"media_{instagram_business_id}"

        with patch.object(worker_service.WorkerService, "get_status", return_value={"worker_running": False}), \
             patch.object(tasks, "broadcast_status"), \
             patch("requests.get", return_value=FakeResponse()), \
             patch.object(tasks.InstagramClient, "create_media_container", side_effect=fake_create_container), \
             patch.object(tasks.InstagramClient, "wait_for_container_processing", return_value=None), \
             patch.object(tasks.InstagramClient, "publish_media_container", side_effect=fake_publish_container), \
             patch.object(tasks.InstagramClient, "verify_published_post", return_value=True), \
             patch.object(tasks.process_queue_task, "apply_async", side_effect=AssertionError("Must not chain via apply_async")):
            resp = self.client.post(
                "/publish",
                json={
                    "caption": "Launch campaign",
                    "account_ids": [a.id for a in self.accounts],
                    "media_url": "https://example.com/campaign.jpg",
                    "media_type": "IMAGE",
                },
            )

        self.assertEqual(resp.status_code, 200, resp.text)
        data = resp.json()
        self.assertEqual(data["queued_count"], 4)
        self.assertEqual(data["worker_mode"], "background")

        # BackgroundTasks ran synchronously inside TestClient and must have drained all 4 jobs
        self.db.expire_all()
        rows = self.db.query(PublishingQueue).order_by(PublishingQueue.id.asc()).all()
        self.assertEqual(len(rows), 4)
        self.assertEqual([r.status for r in rows], ["SUCCESS", "SUCCESS", "SUCCESS", "SUCCESS"])
        self.assertEqual([r.current_step for r in rows], ["Completed"] * 4)
        self.assertEqual(len(published_for), 4)
        self.assertEqual(self.db.query(PublishingHistory).count(), 4)

    def test_failure_on_one_account_does_not_block_other_accounts(self):
        """One account failing with an expired token must not stop the remaining 3 accounts."""
        _, jobs = self._create_campaign_jobs(self.accounts)
        failing_ig_id = self.accounts[1].instagram_business_id

        def fake_create_container(instagram_business_id, **kwargs):
            if instagram_business_id == failing_ig_id:
                raise InstagramAPIError(
                    "Error validating access token: Session has expired.",
                    status_code=400,
                    fb_error_code=190,
                )
            return f"container_{instagram_business_id}"

        def fake_publish_container(instagram_business_id, creation_id, **kwargs):
            return f"media_{instagram_business_id}"

        with patch.object(tasks, "broadcast_status"), \
             patch("requests.get", return_value=FakeResponse()), \
             patch.object(tasks.InstagramClient, "create_media_container", side_effect=fake_create_container), \
             patch.object(tasks.InstagramClient, "wait_for_container_processing", return_value=None), \
             patch.object(tasks.InstagramClient, "publish_media_container", side_effect=fake_publish_container), \
             patch.object(tasks.InstagramClient, "verify_published_post", return_value=True):
            result = tasks.process_queue_task.run()

        self.assertEqual(len(result["succeeded"]), 3)
        self.assertEqual(result["failed"], [jobs[1].id])

        self.db.expire_all()
        refreshed = self.db.query(PublishingQueue).order_by(PublishingQueue.id.asc()).all()
        self.assertEqual([r.status for r in refreshed], ["SUCCESS", "FAILED", "SUCCESS", "SUCCESS"])
        self.assertIn("Session has expired", refreshed[1].current_step)

        logs = self.db.query(PublishingLog).filter(PublishingLog.queue_id == jobs[1].id).all()
        self.assertEqual(len(logs), 1)
        self.assertEqual(logs[0].meta_error_code, "190")

    def test_transient_error_retries_in_process_after_other_accounts(self):
        """A transient 503 on account 1 defers behind accounts 2-4 and retries in-process until success."""
        _, jobs = self._create_campaign_jobs(self.accounts)
        attempts = {}

        def fake_create_container(instagram_business_id, **kwargs):
            attempts[instagram_business_id] = attempts.get(instagram_business_id, 0) + 1
            if instagram_business_id == self.accounts[0].instagram_business_id and attempts[instagram_business_id] == 1:
                raise InstagramAPIError("Temporary Meta outage", status_code=503)
            return f"container_{instagram_business_id}"

        with patch.object(tasks, "broadcast_status"), \
             patch("app.tasks.time.sleep", return_value=None), \
             patch("requests.get", return_value=FakeResponse()), \
             patch.object(tasks.InstagramClient, "create_media_container", side_effect=fake_create_container), \
             patch.object(tasks.InstagramClient, "wait_for_container_processing", return_value=None), \
             patch.object(tasks.InstagramClient, "publish_media_container", side_effect=lambda instagram_business_id, **kw: f"m_{instagram_business_id}"), \
             patch.object(tasks.InstagramClient, "verify_published_post", return_value=True):
            result = tasks.process_queue_task.run()

        self.assertEqual(len(result["succeeded"]), 4)
        self.assertEqual(attempts[self.accounts[0].instagram_business_id], 2)
        self.db.expire_all()
        refreshed = self.db.query(PublishingQueue).order_by(PublishingQueue.id.asc()).all()
        self.assertEqual([r.status for r in refreshed], ["SUCCESS", "SUCCESS", "SUCCESS", "SUCCESS"])
        self.assertEqual(refreshed[0].retry_count, 1)

    def test_active_celery_worker_dispatches_one_task_per_account(self):
        """When a Celery worker is active, each selected account gets its own independent task."""
        mock_apply = MagicMock()
        with patch.object(worker_service.WorkerService, "get_status", return_value={"worker_running": True}), \
             patch.object(tasks.process_queue_task, "apply_async", mock_apply):
            resp = self.client.post(
                "/publish",
                json={
                    "caption": "Parallel Celery dispatch",
                    "account_ids": [a.id for a in self.accounts],
                    "media_url": "https://example.com/campaign.jpg",
                    "media_type": "IMAGE",
                },
            )

        self.assertEqual(resp.status_code, 200, resp.text)
        data = resp.json()
        self.assertEqual(data["worker_mode"], "celery")
        self.assertEqual(mock_apply.call_count, 4)
        dispatched_ids = [call.kwargs["kwargs"]["queue_id"] for call in mock_apply.call_args_list]
        self.assertEqual(dispatched_ids, data["queue_ids"])

    def test_deduplicates_accounts_and_skips_deleted_accounts(self):
        """Duplicate account IDs create only 1 job, and soft-deleted accounts are skipped."""
        self.accounts[3].is_deleted = True
        self.db.commit()

        with patch.object(worker_service.WorkerService, "get_status", return_value={"worker_running": True}), \
             patch.object(tasks.process_queue_task, "apply_async"):
            resp = self.client.post(
                "/publish",
                json={
                    "caption": "Dedup test",
                    "account_ids": [self.accounts[0].id, self.accounts[0].id, self.accounts[1].id, self.accounts[3].id],
                    "media_url": "https://example.com/campaign.jpg",
                    "media_type": "IMAGE",
                },
            )

        self.assertEqual(resp.status_code, 200, resp.text)
        data = resp.json()
        self.assertEqual(data["queued_count"], 2)
        self.assertEqual(len(data["skipped_accounts"]), 1)
        self.assertEqual(data["skipped_accounts"][0]["account_id"], self.accounts[3].id)

    def test_atomic_claim_and_idempotency_prevent_duplicate_posts(self):
        """Concurrent claims cannot pick the same job, and already-published jobs are never re-published."""
        post, jobs = self._create_campaign_jobs([self.accounts[0]])
        job = jobs[0]

        db1 = self.TestingSessionLocal()
        db2 = self.TestingSessionLocal()
        try:
            first_claim = tasks._claim_next_queue_item(db1, target_queue_id=job.id)
            second_claim = tasks._claim_next_queue_item(db2, target_queue_id=job.id)
        finally:
            db1.close()
            db2.close()

        self.assertIsNotNone(first_claim)
        self.assertIsNone(second_claim)

        # Simulate existing PublishingHistory for (post_id, account_id)
        self.db.add(
            PublishingHistory(
                post_id=post.id,
                account_id=self.accounts[0].id,
                media_id="already_live_123",
                username=self.accounts[0].instagram_username,
            )
        )
        self.db.commit()

        with patch.object(tasks, "broadcast_status"), \
             patch.object(tasks.InstagramClient, "create_media_container") as mock_create, \
             patch.object(tasks.InstagramClient, "publish_media_container") as mock_publish:
            outcome = tasks._process_single_queue_item(job.id)

        self.assertEqual(outcome["outcome"], "success")
        self.assertTrue(outcome.get("already_published"))
        mock_create.assert_not_called()
        mock_publish.assert_not_called()

        # Retry endpoint must refuse already-published jobs with 409
        resp = self.client.post(f"/publish/{job.id}/retry")
        self.assertEqual(resp.status_code, 409)

    def test_stuck_queued_job_can_be_retried_without_celery_worker(self):
        """Retrying a stuck QUEUED / Pending Queue Slot job executes immediately via background fallback."""
        _, jobs = self._create_campaign_jobs([self.accounts[0]])
        stuck = jobs[0]

        with patch.object(worker_service.WorkerService, "get_status", return_value={"worker_running": False}), \
             patch.object(tasks, "broadcast_status"), \
             patch("requests.get", return_value=FakeResponse()), \
             patch.object(tasks.InstagramClient, "create_media_container", return_value="c_retry"), \
             patch.object(tasks.InstagramClient, "wait_for_container_processing", return_value=None), \
             patch.object(tasks.InstagramClient, "publish_media_container", return_value="m_retry"), \
             patch.object(tasks.InstagramClient, "verify_published_post", return_value=True):
            resp = self.client.post(f"/publish/{stuck.id}/retry")

        self.assertEqual(resp.status_code, 200, resp.text)
        self.assertEqual(resp.json()["worker_mode"], "background")

        self.db.expire_all()
        updated = self.db.query(PublishingQueue).filter(PublishingQueue.id == stuck.id).first()
        self.assertEqual(updated.status, "SUCCESS")
        self.assertEqual(self.db.query(PublishingHistory).count(), 1)

    def test_post_publish_verification_error_does_not_mark_job_failed(self):
        """Once publish_media_container succeeds, a verification failure must not invite duplicate retry."""
        _, jobs = self._create_campaign_jobs([self.accounts[0]])
        job = jobs[0]

        with patch.object(tasks, "broadcast_status"), \
             patch("requests.get", return_value=FakeResponse()), \
             patch.object(tasks.InstagramClient, "create_media_container", return_value="c_1"), \
             patch.object(tasks.InstagramClient, "wait_for_container_processing", return_value=None), \
             patch.object(tasks.InstagramClient, "publish_media_container", return_value="m_live_1"), \
             patch.object(tasks.InstagramClient, "verify_published_post", side_effect=InstagramAPIError("Temp verify error", status_code=500)):
            result = tasks.process_queue_task.run(queue_id=job.id)

        self.assertEqual(result["succeeded"], [job.id])
        self.db.expire_all()
        updated = self.db.query(PublishingQueue).filter(PublishingQueue.id == job.id).first()
        self.assertEqual(updated.status, "SUCCESS")
        self.assertIn("verification warning", updated.current_step)
        self.assertEqual(self.db.query(PublishingHistory).count(), 1)

    def test_manual_retry_on_waiting_retrying_manual_trigger_job(self):
        """
        Reproduces the observed job state: Waiting, 0%, 'Retrying Manual Trigger', retry_count=0, empty logs.
        Verifies manual retry picks up the job immediately when no Celery worker is running and records audit info.
        """
        from app.models import AuditLog

        _, jobs = self._create_campaign_jobs([self.accounts[1]])
        job = jobs[0]
        job.status = "Waiting"
        job.progress_percent = 0
        job.current_step = "Retrying Manual Trigger"
        job.retry_count = 0
        self.db.commit()

        with patch.object(worker_service.WorkerService, "get_status", return_value={"worker_running": False}), \
             patch.object(tasks, "broadcast_status"), \
             patch("requests.get", return_value=FakeResponse()), \
             patch.object(tasks.InstagramClient, "create_media_container", return_value="c_wait_retry"), \
             patch.object(tasks.InstagramClient, "wait_for_container_processing", return_value=None), \
             patch.object(tasks.InstagramClient, "publish_media_container", return_value="m_wait_retry"), \
             patch.object(tasks.InstagramClient, "verify_published_post", return_value=True), \
             patch.object(tasks.process_queue_task, "apply_async", side_effect=AssertionError("Must not send to unconsumed Redis")):
            resp = self.client.post(f"/publish/{job.id}/retry")

        self.assertEqual(resp.status_code, 200, resp.text)
        self.assertEqual(resp.json()["worker_mode"], "background")

        self.db.expire_all()
        updated = self.db.query(PublishingQueue).filter(PublishingQueue.id == job.id).first()
        self.assertEqual(updated.status, "SUCCESS")
        self.assertEqual(updated.current_step, "Completed")
        self.assertEqual(self.db.query(PublishingHistory).count(), 1)

        retry_audits = self.db.query(AuditLog).filter(AuditLog.description.like(f"%Queue ID {job.id}%")).all()
        self.assertEqual(len(retry_audits), 1)
        self.assertIn("mode=background", retry_audits[0].description)

    def test_manual_retry_when_celery_apply_async_fails_falls_back_in_process(self):
        """If Celery dispatch raises an error on retry, the job must still run in-process."""
        _, jobs = self._create_campaign_jobs([self.accounts[1]])
        job = jobs[0]
        job.status = "Waiting"
        job.current_step = "Retrying Manual Trigger"
        self.db.commit()

        with patch.object(worker_service.WorkerService, "get_status", return_value={"worker_running": True}), \
             patch.object(tasks.process_queue_task, "apply_async", side_effect=RuntimeError("broker down")), \
             patch.object(tasks, "broadcast_status"), \
             patch("requests.get", return_value=FakeResponse()), \
             patch.object(tasks.InstagramClient, "create_media_container", return_value="c_fb"), \
             patch.object(tasks.InstagramClient, "wait_for_container_processing", return_value=None), \
             patch.object(tasks.InstagramClient, "publish_media_container", return_value="m_fb"), \
             patch.object(tasks.InstagramClient, "verify_published_post", return_value=True):
            resp = self.client.post(f"/publish/{job.id}/retry")

        self.assertEqual(resp.status_code, 200, resp.text)
        self.assertEqual(resp.json()["worker_mode"], "background")

        self.db.expire_all()
        updated = self.db.query(PublishingQueue).filter(PublishingQueue.id == job.id).first()
        self.assertEqual(updated.status, "SUCCESS")

    def test_manual_retry_surfaces_invalid_token_decrypt_error(self):
        """Exceptions with empty str() like Fernet InvalidToken must still write clear FAILED state and log."""
        from cryptography.fernet import InvalidToken

        _, jobs = self._create_campaign_jobs([self.accounts[1]])
        job = jobs[0]
        job.status = "Waiting"
        job.current_step = "Retrying Manual Trigger"
        self.db.commit()

        with patch.object(worker_service.WorkerService, "get_status", return_value={"worker_running": False}), \
             patch.object(tasks, "broadcast_status"), \
             patch.object(tasks, "decrypt_token", side_effect=InvalidToken()):
            resp = self.client.post(f"/publish/{job.id}/retry")

        self.assertEqual(resp.status_code, 200, resp.text)
        self.db.expire_all()
        updated = self.db.query(PublishingQueue).filter(PublishingQueue.id == job.id).first()
        self.assertEqual(updated.status, "FAILED")
        self.assertIn("InvalidToken", updated.current_step)

        logs = self.db.query(PublishingLog).filter(PublishingLog.queue_id == job.id).all()
        self.assertEqual(len(logs), 1)
        self.assertEqual(logs[0].message, "InvalidToken")

    def test_container_error_queries_status_field_not_error_message(self):
        """wait_for_container_processing must query status,status_code rather than nonexistent error_message."""
        captured_params = []

        class MockGetResponse:
            status_code = 200

            def json(self):
                return {"status_code": "ERROR", "status": "Error: Invalid image aspect ratio"}

        def fake_session_get(url, params=None, timeout=None):
            captured_params.append(params)
            return MockGetResponse()

        mock_session = MagicMock()
        mock_session.get.side_effect = fake_session_get

        with patch.object(tasks.InstagramClient, "check_container_status", return_value={"status_code": "ERROR"}), \
             patch.object(tasks.InstagramClient, "_requests_retry_session", return_value=mock_session):
            with self.assertRaises(InstagramAPIError) as ctx:
                tasks.InstagramClient.wait_for_container_processing(
                    container_id="c_err_1",
                    access_token="real_secret_token_value",
                    timeout=5,
                    interval=1,
                )

        self.assertEqual(captured_params[0]["fields"], "status,status_code")
        self.assertIn("Invalid image aspect ratio", str(ctx.exception))
        self.assertNotIn("real_secret_token_value", str(ctx.exception))

    @classmethod
    def tearDownClass(cls):
        cls.engine.dispose()
        try:
            os.remove(_TEMP_DB_FILE.name)
        except OSError:
            pass


if __name__ == "__main__":
    unittest.main()
