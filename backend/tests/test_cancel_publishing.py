import os
import sys
import tempfile
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

BACKEND_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if BACKEND_DIR not in sys.path:
    sys.path.insert(0, BACKEND_DIR)

_TEMP_DB_FILE = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
_TEMP_DB_FILE.close()
os.environ["DATABASE_URL"] = f"sqlite:///{_TEMP_DB_FILE.name}"
os.environ["REDIS_URL"] = "redis://127.0.0.1:1/0"

from app import database, main, tasks  # noqa: E402
from app.models import (  # noqa: E402
    AuditLog,
    Base,
    InstagramAccount,
    Post,
    PublishingHistory,
    PublishingQueue,
    User,
)
from app.security import encrypt_token, get_password_hash  # noqa: E402


class FakeResponse:
    status_code = 200
    headers = {"Content-Type": "image/jpeg", "Content-Length": "1024"}

    def close(self):
        pass


class CancelPublishingTests(unittest.TestCase):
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

        self.owner = User(
            full_name="Campaign Owner",
            email="owner@example.com",
            username="owner",
            password_hash=get_password_hash("pass123"),
            role="User",
            status="Approved",
            approval_status="Approved",
            is_active=True,
        )
        self.other_user = User(
            full_name="Other User",
            email="other@example.com",
            username="other",
            password_hash=get_password_hash("pass123"),
            role="User",
            status="Approved",
            approval_status="Approved",
            is_active=True,
        )
        self.admin = User(
            full_name="Admin User",
            email="admin@example.com",
            username="admin",
            password_hash=get_password_hash("pass123"),
            role="Super Admin",
            status="Approved",
            approval_status="Approved",
            is_active=True,
        )
        self.db.add_all([self.owner, self.other_user, self.admin])
        self.db.commit()
        for u in (self.owner, self.other_user, self.admin):
            self.db.refresh(u)

        self.accounts = []
        for idx in range(1, 5):
            acc = InstagramAccount(
                user_id=self.owner.id,
                owner_id=self.owner.id,
                instagram_business_id=f"biz_{idx}",
                instagram_username=f"brand_{idx}",
                business_name=f"Brand {idx} Official",
                page_access_token=encrypt_token(f"secret_token_{idx}"),
                status="Connected",
                is_deleted=False,
            )
            self.db.add(acc)
            self.accounts.append(acc)
        self.db.commit()
        for acc in self.accounts:
            self.db.refresh(acc)

        def override_get_db():
            s = self.TestingSessionLocal()
            try:
                yield s
            finally:
                s.close()

        main.app.dependency_overrides[database.get_db] = override_get_db
        self.client = TestClient(main.app)
        self._as_user(self.owner)

    def _as_user(self, user):
        uid = user.id

        def override_user():
            s = self.TestingSessionLocal()
            try:
                return s.query(User).filter(User.id == uid).first()
            finally:
                s.close()

        main.app.dependency_overrides[main.get_current_user] = override_user

    def _create_campaign(self, owner, accounts, statuses=None):
        post = Post(
            user_id=owner.id,
            caption="Spring Launch Campaign",
            media_url="https://example.com/spring.jpg",
            media_type="IMAGE",
            filename="spring.jpg",
        )
        self.db.add(post)
        self.db.commit()
        self.db.refresh(post)

        jobs = []
        for idx, acc in enumerate(accounts):
            st = statuses[idx] if statuses else "QUEUED"
            q = PublishingQueue(
                post_id=post.id,
                account_id=acc.id,
                status=st,
                progress_percent=90 if st == "PUBLISHING" else 100 if st == "SUCCESS" else 0,
                current_step="Publishing" if st == "PUBLISHING" else "Pending Queue Slot",
            )
            self.db.add(q)
            jobs.append(q)
        self.db.commit()
        for q in jobs:
            self.db.refresh(q)
        return post, jobs

    def tearDown(self):
        main.app.dependency_overrides.clear()
        self.db.close()

    def test_cancel_single_account_does_not_affect_other_accounts(self):
        """Cancelling one account stops only that job while remaining accounts publish."""
        _, jobs = self._create_campaign(self.owner, self.accounts[:3])

        with patch.object(tasks, "broadcast_status"):
            resp = self.client.post(f"/publish/{jobs[1].id}/cancel")
        self.assertEqual(resp.status_code, 200, resp.text)
        self.assertEqual(resp.json()["outcome"], "cancelled")

        published = []
        with patch.object(tasks, "broadcast_status"), \
             patch("requests.get", return_value=FakeResponse()), \
             patch.object(tasks.InstagramClient, "create_media_container", side_effect=lambda instagram_business_id, **kw: f"c_{instagram_business_id}"), \
             patch.object(tasks.InstagramClient, "wait_for_container_processing", return_value=None), \
             patch.object(tasks.InstagramClient, "publish_media_container", side_effect=lambda instagram_business_id, **kw: (published.append(instagram_business_id), f"m_{instagram_business_id}")[1]), \
             patch.object(tasks.InstagramClient, "verify_published_post", return_value=True):
            result = tasks.process_queue_task.run()

        self.assertEqual(published, ["biz_1", "biz_3"])
        self.assertEqual(len(result["succeeded"]), 2)
        self.db.expire_all()
        rows = self.db.query(PublishingQueue).order_by(PublishingQueue.id.asc()).all()
        self.assertEqual([r.status for r in rows], ["SUCCESS", "Cancelled", "SUCCESS"])

    def test_cancel_all_cancels_only_owners_cancellable_jobs(self):
        """Cancel all cancels queued/waiting jobs, leaves PUBLISHING/SUCCESS intact, and ignores other users."""
        _, owner_jobs = self._create_campaign(
            self.owner,
            self.accounts,
            statuses=["QUEUED", "Waiting", "PUBLISHING", "SUCCESS"],
        )
        _, other_jobs = self._create_campaign(self.other_user, [self.accounts[0]], statuses=["QUEUED"])

        with patch.object(tasks, "broadcast_status"):
            resp = self.client.post("/publish/cancel-all")

        self.assertEqual(resp.status_code, 200, resp.text)
        data = resp.json()
        self.assertEqual(data["cancelled_ids"], [owner_jobs[0].id, owner_jobs[1].id])
        self.assertEqual(len(data["unable_to_cancel"]), 1)
        self.assertEqual(data["unable_to_cancel"][0]["queue_id"], owner_jobs[2].id)

        self.db.expire_all()
        self.assertEqual(self.db.query(PublishingQueue).get(owner_jobs[0].id).status, "Cancelled")
        self.assertEqual(self.db.query(PublishingQueue).get(owner_jobs[1].id).status, "Cancelled")
        self.assertEqual(self.db.query(PublishingQueue).get(owner_jobs[2].id).status, "PUBLISHING")
        self.assertEqual(self.db.query(PublishingQueue).get(owner_jobs[3].id).status, "SUCCESS")
        # Other user's job must remain untouched
        self.assertEqual(self.db.query(PublishingQueue).get(other_jobs[0].id).status, "QUEUED")

    def test_in_flight_publishing_and_already_published_cannot_be_cancelled(self):
        """PUBLISHING and already-published jobs return 409 instead of being marked Cancelled."""
        post, jobs = self._create_campaign(self.owner, self.accounts[:2], statuses=["PUBLISHING", "QUEUED"])
        self.db.add(
            PublishingHistory(
                post_id=post.id,
                account_id=self.accounts[1].id,
                media_id="live_999",
                username=self.accounts[1].instagram_username,
            )
        )
        self.db.commit()

        with patch.object(tasks, "broadcast_status"):
            r1 = self.client.post(f"/publish/{jobs[0].id}/cancel")
            r2 = self.client.post(f"/publish/{jobs[1].id}/cancel")

        self.assertEqual(r1.status_code, 409)
        self.assertIn("currently being published", r1.json()["detail"])
        self.assertEqual(r2.status_code, 409)
        self.assertIn("already been published", r2.json()["detail"])

        self.db.expire_all()
        self.assertEqual(self.db.query(PublishingQueue).get(jobs[0].id).status, "PUBLISHING")
        self.assertEqual(self.db.query(PublishingQueue).get(jobs[1].id).status, "SUCCESS")

    def test_worker_aborts_before_media_publish_if_cancelled_mid_pipeline(self):
        """If cancelled during container processing, worker skips publish_media_container and preserves Cancelled."""
        _, jobs = self._create_campaign(self.owner, [self.accounts[0]])
        job = jobs[0]

        def cancel_during_wait(**kwargs):
            s = self.TestingSessionLocal()
            try:
                tasks.cancel_queue_item(s, job.id, self.owner.id, self.owner.username)
            finally:
                s.close()

        with patch.object(tasks, "broadcast_status"), \
             patch("requests.get", return_value=FakeResponse()), \
             patch.object(tasks.InstagramClient, "create_media_container", return_value="c_mid"), \
             patch.object(tasks.InstagramClient, "wait_for_container_processing", side_effect=cancel_during_wait), \
             patch.object(tasks.InstagramClient, "publish_media_container") as mock_publish:
            result = tasks.process_queue_task.run(queue_id=job.id)

        mock_publish.assert_not_called()
        self.assertEqual(result["cancelled"], [job.id])
        self.db.expire_all()
        self.assertEqual(self.db.query(PublishingQueue).get(job.id).status, "Cancelled")
        self.assertEqual(self.db.query(PublishingHistory).count(), 0)

    def test_permissions_and_idempotency_and_safe_audit_log(self):
        """Unauthorized user gets 403; repeated cancel is idempotent; audit log omits tokens/secrets."""
        _, jobs = self._create_campaign(self.owner, [self.accounts[0]])
        job = jobs[0]

        # Unauthorized user blocked
        self._as_user(self.other_user)
        r_unauth = self.client.post(f"/publish/{job.id}/cancel")
        self.assertEqual(r_unauth.status_code, 403)
        self.db.expire_all()
        self.assertEqual(self.db.query(PublishingQueue).get(job.id).status, "QUEUED")

        # Owner cancels twice (second is idempotent with no extra audit log)
        self._as_user(self.owner)
        with patch.object(tasks, "broadcast_status"):
            r1 = self.client.post(f"/publish/{job.id}/cancel")
            r2 = self.client.post(f"/publish/{job.id}/cancel")

        self.assertEqual(r1.status_code, 200)
        self.assertEqual(r1.json()["outcome"], "cancelled")
        self.assertEqual(r2.status_code, 200)
        self.assertEqual(r2.json()["outcome"], "already_cancelled")

        audits = self.db.query(AuditLog).filter(AuditLog.action == "Publishing Cancelled").all()
        self.assertEqual(len(audits), 1)
        self.assertIn(f"Queue ID {job.id}", audits[0].description)
        self.assertNotIn("secret_token_1", audits[0].description)

        # Admin is authorized on another user's job
        _, jobs2 = self._create_campaign(self.owner, [self.accounts[1]])
        self._as_user(self.admin)
        with patch.object(tasks, "broadcast_status"):
            r_admin = self.client.post(f"/publish/{jobs2[0].id}/cancel")
        self.assertEqual(r_admin.status_code, 200)
        self.assertEqual(r_admin.json()["outcome"], "cancelled")

    def test_worker_already_holding_job_aborts_immediately_during_container_polling(self):
        """A worker already polling Meta inside wait_for_container_processing stops on the next poll when cancelled."""
        from app.models import PublishingLog

        _, jobs = self._create_campaign(self.owner, [self.accounts[0]])
        job = jobs[0]
        poll_count = 0

        def fake_check_status(container_id, access_token, **kwargs):
            nonlocal poll_count
            poll_count += 1
            if poll_count == 1:
                # Simulate user confirming cancel while worker is holding the job
                s = self.TestingSessionLocal()
                try:
                    tasks.cancel_queue_item(s, job.id, self.owner.id, self.owner.username)
                finally:
                    s.close()
            return {"status_code": "IN_PROGRESS"}

        with patch.object(tasks, "broadcast_status"), \
             patch("requests.get", return_value=FakeResponse()), \
             patch.object(tasks.InstagramClient, "create_media_container", return_value="c_hold"), \
             patch.object(tasks.InstagramClient, "check_container_status", side_effect=fake_check_status), \
             patch.object(tasks.InstagramClient, "publish_media_container") as mock_publish, \
             patch("app.instagram.time.sleep") as mock_sleep:
            result = tasks.process_queue_task.run(queue_id=job.id)

        self.assertEqual(poll_count, 1)
        mock_sleep.assert_called_once()  # Not doubled
        mock_publish.assert_not_called()
        self.assertEqual(result["cancelled"], [job.id])
        self.db.expire_all()
        self.assertEqual(self.db.query(PublishingQueue).get(job.id).status, "Cancelled")
        self.assertEqual(self.db.query(PublishingLog).filter(PublishingLog.queue_id == job.id).count(), 0)
        self.assertEqual(self.db.query(PublishingHistory).count(), 0)

    def test_cancel_during_media_download_failure_does_not_mark_failed(self):
        """If media download errors after the user cancelled, job stays Cancelled with no bogus failure log."""
        from app.models import PublishingLog

        _, jobs = self._create_campaign(self.owner, [self.accounts[0]])
        job = jobs[0]

        def cancel_then_timeout(*args, **kwargs):
            s = self.TestingSessionLocal()
            try:
                tasks.cancel_queue_item(s, job.id, self.owner.id, self.owner.username)
            finally:
                s.close()
            raise TimeoutError("media download timed out")

        with patch.object(tasks, "broadcast_status"), \
             patch("requests.get", side_effect=cancel_then_timeout), \
             patch.object(tasks.InstagramClient, "create_media_container") as mock_create, \
             patch.object(tasks.InstagramClient, "publish_media_container") as mock_publish:
            result = tasks.process_queue_task.run(queue_id=job.id)

        mock_create.assert_not_called()
        mock_publish.assert_not_called()
        self.assertEqual(result["cancelled"], [job.id])
        self.db.expire_all()
        self.assertEqual(self.db.query(PublishingQueue).get(job.id).status, "Cancelled")
        self.assertEqual(self.db.query(PublishingLog).filter(PublishingLog.queue_id == job.id).count(), 0)

    def test_cancel_routes_and_api_aliases_are_registered_and_distinguish_missing_job(self):
        """
        Verifies the exact routes that returned 404 on the outdated live deployment exist in the app
        and are reachable with both /publish/... and /api/publish/... prefixes.
        """
        paths = main.app.openapi()["paths"]
        for expected in (
            "/publish/cancel-all",
            "/api/publish/cancel-all",
            "/publish/{id}/cancel",
            "/api/publish/{id}/cancel",
        ):
            self.assertIn(expected, paths)
            self.assertIn("post", paths[expected])

        # Missing queue ID returns explicit domain message, never generic router 'Not Found'
        r_missing = self.client.post("/publish/99999/cancel")
        self.assertEqual(r_missing.status_code, 404)
        self.assertEqual(r_missing.json()["detail"], "Queue item not found.")

        # Alias /api/publish/{id}/cancel and /api/publish/cancel-all work identically
        _, jobs = self._create_campaign(self.owner, self.accounts[:3], statuses=["Waiting", "Waiting", "Waiting"])
        with patch.object(tasks, "broadcast_status"):
            r_single = self.client.post(f"/api/publish/{jobs[0].id}/cancel")
            r_all = self.client.post("/api/publish/cancel-all")

        self.assertEqual(r_single.status_code, 200)
        self.assertEqual(r_single.json()["outcome"], "cancelled")
        self.assertEqual(r_all.status_code, 200)
        self.assertEqual(r_all.json()["cancelled_ids"], [jobs[1].id, jobs[2].id])

    def test_cancel_all_requires_auth_and_is_idempotent(self):
        """Unauthenticated calls return 401 (never 404); repeating cancel-all is idempotent."""
        _, jobs = self._create_campaign(
            self.owner,
            self.accounts,
            statuses=["QUEUED", "WAITING_CONTAINER", "PUBLISHING", "SUCCESS"],
        )

        # Unauthenticated request must return 401 Unauthorized, confirming route exists
        saved_override = main.app.dependency_overrides.pop(main.get_current_user, None)
        try:
            r_unauth_all = self.client.post("/publish/cancel-all")
            r_unauth_single = self.client.post(f"/publish/{jobs[0].id}/cancel")
        finally:
            if saved_override is not None:
                main.app.dependency_overrides[main.get_current_user] = saved_override

        self.assertEqual(r_unauth_all.status_code, 401)
        self.assertEqual(r_unauth_single.status_code, 401)

        with patch.object(tasks, "broadcast_status"):
            r_first = self.client.post("/publish/cancel-all")
            r_second = self.client.post("/publish/cancel-all")

        self.assertEqual(r_first.status_code, 200)
        self.assertEqual(r_first.json()["cancelled_ids"], [jobs[0].id, jobs[1].id])
        self.assertEqual(len(r_first.json()["unable_to_cancel"]), 1)
        self.assertEqual(r_first.json()["unable_to_cancel"][0]["queue_id"], jobs[2].id)

        # Second call cancels nothing new and does not emit an extra cancel-all audit entry
        self.assertEqual(r_second.status_code, 200)
        self.assertEqual(r_second.json()["cancelled_ids"], [])
        self.assertEqual(len(r_second.json()["unable_to_cancel"]), 1)

        summary_audits = self.db.query(AuditLog).filter(
            AuditLog.description.like("%ran cancel-all%")
        ).all()
        self.assertEqual(len(summary_audits), 1)

    @classmethod
    def tearDownClass(cls):
        cls.engine.dispose()
        try:
            os.remove(_TEMP_DB_FILE.name)
        except OSError:
            pass


if __name__ == "__main__":
    unittest.main()
