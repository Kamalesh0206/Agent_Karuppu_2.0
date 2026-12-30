import os
import sys
import tempfile
import unittest
from datetime import datetime, timedelta
from unittest.mock import MagicMock, patch

from fastapi.testclient import TestClient
from sqlalchemy import create_engine, text
from sqlalchemy.orm import sessionmaker

BACKEND_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if BACKEND_DIR not in sys.path:
    sys.path.insert(0, BACKEND_DIR)

_TEMP_DB_FILE = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
_TEMP_DB_FILE.close()
os.environ["DATABASE_URL"] = f"sqlite:///{_TEMP_DB_FILE.name}"
os.environ["REDIS_URL"] = "redis://127.0.0.1:1/0"

from app import database, main  # noqa: E402
from app.models import Base, InstagramAccount, User  # noqa: E402
from app.security import encrypt_token, get_password_hash  # noqa: E402


class AccountPersistenceTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.engine = create_engine(
            f"sqlite:///{_TEMP_DB_FILE.name}",
            connect_args={"check_same_thread": False},
        )
        cls.TestingSessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=cls.engine)
        database.engine = cls.engine
        database.SessionLocal = cls.TestingSessionLocal
        main.engine = cls.engine
        main.SessionLocal = cls.TestingSessionLocal

    def setUp(self):
        Base.metadata.drop_all(bind=self.engine)
        self.client = TestClient(main.app)

        def override_get_db():
            session = self.TestingSessionLocal()
            try:
                yield session
            finally:
                session.close()

        main.app.dependency_overrides[database.get_db] = override_get_db

    def tearDown(self):
        main.app.dependency_overrides.clear()

    def test_legacy_schema_migration_preserves_accounts_and_admin(self):
        """
        Simulates pre-soft-delete schema (matching backend/ig_publisher.db):
        - users lacks is_deleted/deleted_at/deleted_by/deletion_reason and has admin with legacy email
        - instagram_accounts lacks is_deleted/deleted_at/deleted_by/deletion_reason and has 3 expired accounts
        """
        with self.engine.begin() as conn:
            conn.execute(text("""
                CREATE TABLE users (
                    id INTEGER PRIMARY KEY,
                    full_name VARCHAR NOT NULL,
                    email VARCHAR UNIQUE,
                    mobile_number VARCHAR UNIQUE,
                    username VARCHAR UNIQUE NOT NULL,
                    password_hash VARCHAR NOT NULL,
                    role VARCHAR NOT NULL DEFAULT 'User',
                    status VARCHAR NOT NULL DEFAULT 'Approved',
                    email_verified BOOLEAN NOT NULL DEFAULT 1,
                    mobile_verified BOOLEAN NOT NULL DEFAULT 1,
                    publishing_permission BOOLEAN NOT NULL DEFAULT 1,
                    created_at TIMESTAMP,
                    updated_at TIMESTAMP
                )
            """))
            conn.execute(text("""
                CREATE TABLE instagram_accounts (
                    id INTEGER PRIMARY KEY,
                    user_id INTEGER NOT NULL,
                    facebook_user_id VARCHAR,
                    facebook_page_id VARCHAR,
                    facebook_page_name VARCHAR,
                    page_access_token TEXT NOT NULL,
                    instagram_business_id VARCHAR UNIQUE,
                    instagram_username VARCHAR,
                    profile_picture TEXT,
                    business_name VARCHAR,
                    followers_count INTEGER NOT NULL DEFAULT 0,
                    token_expiry TIMESTAMP,
                    status VARCHAR NOT NULL DEFAULT 'Connected',
                    created_at TIMESTAMP,
                    updated_at TIMESTAMP
                )
            """))
            conn.execute(
                text("""
                    INSERT INTO users (id, full_name, email, username, password_hash, role, status)
                    VALUES (1, 'Legacy Admin', 'agentkaruppuadmin@gmail.com', 'admin', :pw, 'Super Admin', 'Approved')
                """),
                {"pw": get_password_hash("legacy123")},
            )
            expired_ts = (datetime.utcnow() - timedelta(days=30)).strftime("%Y-%m-%d %H:%M:%S")
            for idx in range(1, 4):
                conn.execute(
                    text("""
                        INSERT INTO instagram_accounts (
                            id, user_id, instagram_business_id, instagram_username,
                            page_access_token, followers_count, token_expiry, status
                        ) VALUES (:id, 1, :biz, :uname, :tok, :followers, :exp, 'Connected')
                    """),
                    {
                        "id": idx,
                        "biz": f"178414000000000{idx}",
                        "uname": f"legacy_profile_{idx}",
                        "tok": encrypt_token(f"old_token_{idx}"),
                        "followers": idx * 100,
                        "exp": expired_ts,
                    },
                )

        # Run startup migration (must not crash on legacy admin email or lose rows)
        main.run_startup_schema_migrations(self.engine, self.TestingSessionLocal)

        db = self.TestingSessionLocal()
        try:
            users = db.query(User).all()
            self.assertEqual(len(users), 1)
            self.assertEqual(users[0].email, "agentkaruppuadmin@gmail.com")
            self.assertFalse(bool(users[0].is_deleted))
            self.assertTrue(bool(users[0].is_active))

            # Authenticate as the migrated legacy admin and fetch /accounts
            main.app.dependency_overrides[main.get_current_user] = lambda: users[0]
            resp = self.client.get("/accounts")
            self.assertEqual(resp.status_code, 200, resp.text)
            data = resp.json()
            self.assertEqual(len(data), 3)
            self.assertEqual(
                {item["instagram_username"] for item in data},
                {"legacy_profile_1", "legacy_profile_2", "legacy_profile_3"},
            )
            # Expired tokens must mark status 'Token Expired' and never delete records
            self.assertTrue(all(item["status"] == "Token Expired" for item in data))
            self.assertTrue(all(item["is_deleted"] is False for item in data))
        finally:
            db.close()

    def test_get_accounts_includes_null_is_deleted_but_hides_soft_deleted(self):
        """NULL is_deleted rows must remain visible while explicitly soft-deleted rows are filtered unless requested."""
        with self.engine.begin() as conn:
            conn.execute(text("""
                CREATE TABLE users (
                    id INTEGER PRIMARY KEY,
                    full_name VARCHAR NOT NULL,
                    email VARCHAR UNIQUE,
                    mobile_number VARCHAR UNIQUE,
                    username VARCHAR UNIQUE NOT NULL,
                    password_hash VARCHAR NOT NULL,
                    role VARCHAR NOT NULL DEFAULT 'User',
                    status VARCHAR NOT NULL DEFAULT 'Approved',
                    approval_status VARCHAR DEFAULT 'Approved',
                    approved_by INTEGER,
                    approved_at TIMESTAMP,
                    rejected_by INTEGER,
                    rejected_at TIMESTAMP,
                    rejection_reason VARCHAR,
                    disabled_at TIMESTAMP,
                    suspended_at TIMESTAMP,
                    last_login TIMESTAMP,
                    is_active BOOLEAN DEFAULT 1,
                    email_verified BOOLEAN NOT NULL DEFAULT 1,
                    mobile_verified BOOLEAN NOT NULL DEFAULT 1,
                    publishing_permission BOOLEAN NOT NULL DEFAULT 1,
                    is_deleted BOOLEAN DEFAULT 0,
                    deleted_at TIMESTAMP,
                    deleted_by INTEGER,
                    deletion_reason VARCHAR,
                    created_at TIMESTAMP,
                    updated_at TIMESTAMP
                )
            """))
            conn.execute(text("""
                CREATE TABLE groups (
                    id INTEGER PRIMARY KEY,
                    user_id INTEGER NOT NULL,
                    name VARCHAR NOT NULL,
                    created_at TIMESTAMP,
                    updated_at TIMESTAMP
                )
            """))
            conn.execute(text("""
                CREATE TABLE instagram_accounts (
                    id INTEGER PRIMARY KEY,
                    user_id INTEGER NOT NULL,
                    facebook_user_id VARCHAR,
                    facebook_page_id VARCHAR,
                    facebook_page_name VARCHAR,
                    page_access_token TEXT NOT NULL,
                    instagram_business_id VARCHAR UNIQUE,
                    instagram_username VARCHAR,
                    profile_picture TEXT,
                    business_name VARCHAR,
                    followers_count INTEGER NOT NULL DEFAULT 0,
                    token_expiry TIMESTAMP,
                    status VARCHAR NOT NULL DEFAULT 'Connected',
                    group_name VARCHAR DEFAULT 'Default',
                    group_id INTEGER,
                    owner_id INTEGER,
                    owner_name VARCHAR,
                    linked_by VARCHAR,
                    linked_at TIMESTAMP,
                    created_by VARCHAR,
                    updated_by VARCHAR,
                    last_modified_by VARCHAR,
                    last_modified_at TIMESTAMP,
                    is_deleted BOOLEAN,
                    deleted_at TIMESTAMP,
                    deleted_by INTEGER,
                    deletion_reason VARCHAR,
                    created_at TIMESTAMP,
                    updated_at TIMESTAMP
                )
            """))

        db = self.TestingSessionLocal()
        try:
            admin = User(
                full_name="Admin",
                email="admin@thenexrevo.com",
                username="admin",
                password_hash=get_password_hash("pass123"),
                role="Super Admin",
                status="Approved",
                approval_status="Approved",
                is_active=True,
                is_deleted=False,
            )
            db.add(admin)
            db.commit()
            db.refresh(admin)

            active_acc = InstagramAccount(
                user_id=admin.id,
                owner_id=admin.id,
                instagram_business_id="biz_active",
                instagram_username="active_acc",
                page_access_token=encrypt_token("tok_active"),
                status="Connected",
                is_deleted=False,
            )
            deleted_acc = InstagramAccount(
                user_id=admin.id,
                owner_id=admin.id,
                instagram_business_id="biz_deleted",
                instagram_username="deleted_acc",
                page_access_token=encrypt_token("tok_deleted"),
                status="Disconnected",
                is_deleted=True,
            )
            db.add_all([active_acc, deleted_acc])
            db.commit()

            # Insert a raw NULL is_deleted row simulating a partial/manual migration
            with self.engine.begin() as conn:
                conn.execute(text("""
                    INSERT INTO instagram_accounts (
                        user_id, instagram_business_id, instagram_username,
                        page_access_token, followers_count, status, is_deleted
                    ) VALUES (:uid, 'biz_null', 'null_flag_acc', :tok, 42, 'Connected', NULL)
                """), {"uid": admin.id, "tok": encrypt_token("tok_null")})

            main.app.dependency_overrides[main.get_current_user] = lambda: admin

            resp = self.client.get("/accounts")
            self.assertEqual(resp.status_code, 200, resp.text)
            names = {row["instagram_username"] for row in resp.json()}
            self.assertEqual(names, {"active_acc", "null_flag_acc"})

            resp_all = self.client.get("/accounts?include_deleted=true")
            self.assertEqual(resp_all.status_code, 200, resp_all.text)
            all_names = {row["instagram_username"] for row in resp_all.json()}
            self.assertEqual(all_names, {"active_acc", "null_flag_acc", "deleted_acc"})
        finally:
            db.close()

    def test_postgres_migration_uses_boolean_literals(self):
        """PostgreSQL rejects BOOLEAN DEFAULT 0/1; verify migration emits FALSE/TRUE."""
        executed_sql = []

        class FakeSession:
            def execute(self, stmt):
                executed_sql.append(str(stmt))

            def commit(self):
                pass

            def rollback(self):
                pass

            def query(self, *args, **kwargs):
                q = MagicMock()
                q.filter.return_value.first.return_value = MagicMock()
                return q

            def close(self):
                pass

        fake_engine = MagicMock()
        fake_engine.dialect.name = "postgresql"

        with patch.object(Base.metadata, "create_all"):
            main.run_startup_schema_migrations(fake_engine, FakeSession)

        sql_blob = "\n".join(executed_sql)
        self.assertIn("BOOLEAN DEFAULT FALSE", sql_blob)
        self.assertIn("BOOLEAN DEFAULT TRUE", sql_blob)
        self.assertNotIn("BOOLEAN DEFAULT 0", sql_blob)
        self.assertNotIn("BOOLEAN DEFAULT 1", sql_blob)

    def test_reconnect_restores_expired_account_while_preserving_profile(self):
        """Reconnecting an expired account updates token/expiry and restores status without creating a duplicate."""
        Base.metadata.create_all(bind=self.engine)
        db = self.TestingSessionLocal()
        try:
            admin = User(
                full_name="Admin",
                email="admin@thenexrevo.com",
                username="admin",
                password_hash=get_password_hash("pass123"),
                role="Super Admin",
                status="Approved",
                approval_status="Approved",
                is_active=True,
                is_deleted=False,
            )
            db.add(admin)
            db.commit()
            db.refresh(admin)

            acc = InstagramAccount(
                user_id=admin.id,
                owner_id=admin.id,
                instagram_business_id="biz_exp_1",
                instagram_username="expired_profile",
                page_access_token=encrypt_token("old_expired_token"),
                followers_count=250,
                token_expiry=datetime.utcnow() - timedelta(days=10),
                status="Token Expired",
                is_deleted=False,
            )
            db.add(acc)
            db.commit()
            db.refresh(acc)
            original_id = acc.id

            main.app.dependency_overrides[main.get_current_user] = lambda: admin
            future_expiry = datetime.utcnow() + timedelta(days=60)
            with patch.object(
                main.InstagramClient,
                "verify_and_resolve_account",
                return_value={
                    "status": "verified",
                    "instagram_account_id": "biz_exp_1",
                    "username": "expired_profile",
                    "followers_count": 275,
                    "token_expiry_time": future_expiry,
                },
            ):
                resp = self.client.post(
                    f"/accounts/{original_id}/reconnect",
                    json={"access_token": "fresh_long_lived_token"},
                )

            self.assertEqual(resp.status_code, 200, resp.text)
            payload = resp.json()
            self.assertEqual(payload["id"], original_id)
            self.assertEqual(payload["status"], "Connected")
            self.assertEqual(payload["followers_count"], 275)
            self.assertEqual(db.query(InstagramAccount).count(), 1)
        finally:
            db.close()

    @classmethod
    def tearDownClass(cls):
        cls.engine.dispose()
        try:
            os.remove(_TEMP_DB_FILE.name)
        except OSError:
            pass


if __name__ == "__main__":
    unittest.main()
