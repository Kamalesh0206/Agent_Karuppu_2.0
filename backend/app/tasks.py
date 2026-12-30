# pyright: reportGeneralTypeIssues=false, reportAttributeAccessIssue=false
import time
import os
import logging
from datetime import datetime, timedelta
import json
import redis
import traceback
import sys
from typing import Optional, Dict, List, Set, cast
from .celery_app import celery_app
from .database import SessionLocal
from .models import PublishingQueue, Post, InstagramAccount, PublishingHistory, PublishingLog, AuditLog
from .instagram import InstagramClient, InstagramAPIError, PublishingCancelledError
from .security import decrypt_token
from .config import settings

logger = logging.getLogger("celery_tasks")

CLAIMABLE_STATUSES = [
    "QUEUED",
    "Waiting",
    "Retrying",
    "Pending Queue Slot",
    "PENDING",
]
ACTIVE_STATUSES = [
    "DOWNLOADING",
    "VALIDATING",
    "CREATING_CONTAINER",
    "WAITING_CONTAINER",
    "PUBLISHING",
]
LEGACY_ACTIVE_STATUSES = [
    "Preparing",
    "Uploading",
    "Container Created",
]
CANCELLED_STATUSES = ["Cancelled", "CANCELLED"]
CANCELLABLE_PRE_PUBLISH_STATUSES = [
    *CLAIMABLE_STATUSES,
    "DOWNLOADING",
    "VALIDATING",
    "CREATING_CONTAINER",
    "WAITING_CONTAINER",
    *LEGACY_ACTIVE_STATUSES,
]
IN_FLIGHT_PUBLISH_STATUSES = ["PUBLISHING"]
IN_PROGRESS_STATUSES = [
    *CLAIMABLE_STATUSES,
    *ACTIVE_STATUSES,
    *LEGACY_ACTIVE_STATUSES,
]
SUCCESS_STATUSES = ["SUCCESS", "Completed"]
FAILED_STATUSES = ["FAILED", "Failed", "ERROR", "Error"]
TRANSIENT_HTTP_STATUSES = {429, 500, 502, 503, 504}
MAX_RETRIES = 3

# Initialize Redis client with short timeouts so an unreachable broker cannot stall publishing
redis_client = redis.Redis.from_url(
    settings.REDIS_URL,
    socket_connect_timeout=2,
    socket_timeout=2,
)


def broadcast_status(queue_id: int, payload: dict):
    """Broadcast status updates to the WebSocket channel."""
    logger.info(f"[Socket] Broadcasting updates for Queue ID {queue_id}: {payload}")
    try:
        redis_client.publish("publishing_status_updates", json.dumps({
            "queue_id": queue_id,
            **payload
        }))
    except Exception as e:
        logger.error(f"Failed to publish WebSocket progress update to Redis: {e}")


def _is_cancelled(db, queue_id: int) -> bool:
    """
    Check the committed queue status via a fresh short-lived session so a worker
    already holding a job always observes cancellation requests immediately.
    """
    check_db = SessionLocal()
    try:
        row = check_db.query(PublishingQueue.status).filter(PublishingQueue.id == queue_id).first()
        return bool(row and row[0] in CANCELLED_STATUSES)
    finally:
        check_db.close()


def _transition_if_not_cancelled(
    db,
    queue_id: int,
    status_value: str,
    current_step: str,
    progress_percent: int,
    elapsed_time: int,
) -> bool:
    """
    Atomically advance a job's stage only if it has not been cancelled.
    Returns True if the transition succeeded, False if the job was cancelled or missing.
    """
    updated = db.query(PublishingQueue).filter(
        PublishingQueue.id == queue_id,
        PublishingQueue.status.notin_(CANCELLED_STATUSES),
    ).update(
        {
            PublishingQueue.status: status_value,
            PublishingQueue.current_step: current_step,
            PublishingQueue.progress_percent: progress_percent,
            PublishingQueue.elapsed_time: elapsed_time,
        },
        synchronize_session=False,
    )
    db.commit()
    return updated == 1


def cancel_queue_item(db, queue_id: int, actor_user_id: int, actor_username: str) -> dict:
    """
    Safely and idempotently cancel a single PublishingQueue item.
    - Already cancelled -> idempotent already_cancelled (no duplicate audit log).
    - Already published / in PublishingHistory -> completed (never marks published post as cancelled).
    - Actively in PUBLISHING -> unable_to_cancel (prevents misreporting an in-flight Meta publish).
    - Queued / pre-publish -> atomically updated to Cancelled + audit logged (no tokens/secrets).
    """
    item = db.query(PublishingQueue).filter(PublishingQueue.id == queue_id).first()
    if not item:
        return {"outcome": "not_found", "queue_id": queue_id, "message": "Queue item not found."}

    post_id = int(item.post_id)
    account_id = int(item.account_id)
    account = item.account
    username = (account.instagram_username if account else None) or f"account_{account_id}"

    if item.status in CANCELLED_STATUSES:
        return {
            "outcome": "already_cancelled",
            "queue_id": queue_id,
            "status": "Cancelled",
            "message": f"Publishing for @{username} is already cancelled.",
        }

    existing_history = db.query(PublishingHistory).filter(
        PublishingHistory.post_id == post_id,
        PublishingHistory.account_id == account_id,
    ).first()
    if item.status in SUCCESS_STATUSES or existing_history:
        if existing_history and item.status not in SUCCESS_STATUSES:
            item.status = "SUCCESS"
            item.current_step = "Completed (already published)"
            item.progress_percent = 100
            db.commit()
        return {
            "outcome": "completed",
            "queue_id": queue_id,
            "status": "SUCCESS",
            "message": f"Unable to cancel: @{username} has already been published on Instagram.",
        }

    if item.status in FAILED_STATUSES:
        return {
            "outcome": "unable_to_cancel",
            "queue_id": queue_id,
            "status": item.status,
            "message": f"Unable to cancel: job for @{username} already ended with status {item.status}.",
        }

    if item.status in IN_FLIGHT_PUBLISH_STATUSES:
        return {
            "outcome": "unable_to_cancel",
            "queue_id": queue_id,
            "status": item.status,
            "message": f"Unable to cancel: post for @{username} is currently being published to Instagram.",
        }

    updated = db.query(PublishingQueue).filter(
        PublishingQueue.id == queue_id,
        PublishingQueue.status.in_(CANCELLABLE_PRE_PUBLISH_STATUSES),
    ).update(
        {
            PublishingQueue.status: "Cancelled",
            PublishingQueue.current_step: "Cancelled by user",
        },
        synchronize_session=False,
    )
    db.commit()

    if updated == 1:
        broadcast_status(queue_id, {
            "status": "Cancelled",
            "current_step": "Cancelled by user",
        })
        db.add(AuditLog(
            user_id=actor_user_id,
            action="Publishing Cancelled",
            description=(
                f"User '{actor_username}' cancelled publishing Queue ID {queue_id} "
                f"(Post ID {post_id}, @{username})."
            ),
        ))
        db.commit()
        return {
            "outcome": "cancelled",
            "queue_id": queue_id,
            "status": "Cancelled",
            "message": f"Cancelled publishing for @{username}.",
        }

    # Lost a race with the worker — inspect the authoritative state
    db.expire_all()
    latest = db.query(PublishingQueue).filter(PublishingQueue.id == queue_id).first()
    latest_status = latest.status if latest else "Unknown"
    if latest_status in CANCELLED_STATUSES:
        return {
            "outcome": "already_cancelled",
            "queue_id": queue_id,
            "status": "Cancelled",
            "message": f"Publishing for @{username} is already cancelled.",
        }
    if latest_status in SUCCESS_STATUSES:
        return {
            "outcome": "completed",
            "queue_id": queue_id,
            "status": "SUCCESS",
            "message": f"Unable to cancel: @{username} has already been published on Instagram.",
        }
    return {
        "outcome": "unable_to_cancel",
        "queue_id": queue_id,
        "status": latest_status,
        "message": f"Unable to cancel: job for @{username} transitioned to {latest_status}.",
    }


def _claim_next_queue_item(
    db,
    target_queue_id: Optional[int] = None,
    excluded_ids: Optional[Set[int]] = None,
) -> Optional[PublishingQueue]:
    """
    Atomically claim the next claimable PublishingQueue row so concurrent workers
    cannot double-process or double-publish the same job.
    """
    excluded = excluded_ids or set()
    while True:
        query = db.query(PublishingQueue).filter(
            PublishingQueue.status.in_(CLAIMABLE_STATUSES)
        )
        if target_queue_id is not None:
            query = query.filter(PublishingQueue.id == target_queue_id)
        elif excluded:
            query = query.filter(~PublishingQueue.id.in_(excluded))

        candidate = query.order_by(PublishingQueue.id.asc()).first()
        if not candidate:
            return None

        candidate_id = int(candidate.id)
        updated = db.query(PublishingQueue).filter(
            PublishingQueue.id == candidate_id,
            PublishingQueue.status.in_(CLAIMABLE_STATUSES),
        ).update(
            {
                PublishingQueue.status: "DOWNLOADING",
                PublishingQueue.current_step: "Downloading",
                PublishingQueue.progress_percent: 15,
            },
            synchronize_session=False,
        )
        db.commit()

        if updated == 1:
            db.expire_all()
            return db.query(PublishingQueue).filter(PublishingQueue.id == candidate_id).first()

        # Lost the race to another worker
        if target_queue_id is not None:
            return None
        excluded.add(candidate_id)


def _process_single_queue_item(queue_id: int) -> dict:
    """
    Execute the publishing pipeline for a single already-claimed PublishingQueue row.
    Returns a dict with outcome: "success" | "failed" | "retry" | "skipped", and optional "retry_delay".
    """
    db = SessionLocal()
    start_time = time.time()

    # Snapshot metadata before any rollback so error handlers never rely on expired ORM state
    post_id: Optional[int] = None
    user_id: Optional[int] = None
    account_id: Optional[int] = None
    ig_business_id: Optional[str] = None
    username: str = "unknown"
    caption: str = ""
    media_url: str = ""
    media_type: str = "IMAGE"
    current_retry_count: int = 0
    last_request_url: Optional[str] = None

    try:
        queue_item = db.query(PublishingQueue).filter(PublishingQueue.id == queue_id).first()
        if not queue_item:
            return {"outcome": "skipped", "queue_id": queue_id}

        current_retry_count = int(queue_item.retry_count or 0)
        post = queue_item.post
        account = queue_item.account

        if not post:
            raise ValueError(f"Post record for queue job #{queue_id} was not found.")
        post_id = int(post.id)
        user_id = int(post.user_id)
        caption = post.caption or ""
        media_url = post.media_url or ""
        media_type = post.media_type or "IMAGE"

        if not account:
            raise ValueError(f"Instagram account for queue job #{queue_id} was not found.")
        account_id = int(account.id)
        ig_business_id = account.instagram_business_id
        username = account.instagram_username or f"account_{account_id}"
        last_request_url = (
            f"https://graph.facebook.com/v25.0/{ig_business_id}/media"
            if ig_business_id else None
        )

        # Idempotency guard: never double-publish if history already exists for (post_id, account_id)
        existing_history = db.query(PublishingHistory).filter(
            PublishingHistory.post_id == post_id,
            PublishingHistory.account_id == account_id,
        ).first()
        if existing_history:
            logger.info(
                f"[Worker] Queue ID {queue_id} skipped: post {post_id} already published to @{username} "
                f"(Media ID: {existing_history.media_id})"
            )
            queue_item.status = "SUCCESS"
            queue_item.current_step = "Completed (already published)"
            queue_item.progress_percent = 100
            queue_item.elapsed_time = int(time.time() - start_time)
            db.commit()
            broadcast_status(queue_id, {
                "status": "SUCCESS",
                "current_step": queue_item.current_step,
                "progress_percent": 100,
                "elapsed_time": queue_item.elapsed_time,
                "media_id": existing_history.media_id,
            })
            return {"outcome": "success", "queue_id": queue_id, "already_published": True}

        if _is_cancelled(db, queue_id):
            logger.info(f"[Worker] Queue ID {queue_id} cancelled before media download; aborting.")
            return {"outcome": "cancelled", "queue_id": queue_id}

        broadcast_status(queue_id, {
            "status": "DOWNLOADING",
            "current_step": "Downloading",
            "progress_percent": 15,
            "elapsed_time": 0,
        })

        # Verify account state
        if getattr(account, "is_deleted", False):
            raise InstagramAPIError(
                f"Account @{username} has been deleted.",
                status_code=400,
            )
        if account.status == "Locked":
            raise InstagramAPIError("Account is locked. Verification failed.", status_code=403)
        if not ig_business_id:
            raise InstagramAPIError(
                f"Account @{username} is missing its Instagram Business ID.",
                status_code=400,
            )

        # Decrypt credentials
        decrypted_token = decrypt_token(account.page_access_token)
        if not decrypted_token:
            raise InstagramAPIError(
                f"Missing or unreadable access token for @{username}. Please reconnect the account.",
                status_code=401,
            )

        # 3. Validate media URL reachability and MIME type (DOWNLOADING -> VALIDATING)
        logger.info(f"[Media] Download started for URL: {media_url}")
        import requests as req_module
        try:
            res = req_module.get(media_url, stream=True, timeout=15)
            try:
                if res.status_code != 200:
                    raise ValueError(f"URL is not publicly accessible. HTTP Status: {res.status_code}")

                headers = res.headers
                content_type = headers.get("Content-Type", "").split(";")[0].strip().lower()
                content_length = headers.get("Content-Length", "0")

                logger.info(f"[Media] MIME type: {content_type} | File size: {content_length} bytes")

                is_reels = media_type == "REELS"
                if is_reels and content_type not in ["video/mp4", "video/quicktime"]:
                    raise ValueError(
                        f"Content-Type '{content_type}' is not supported for Reels. Must be video/mp4 or video/quicktime."
                    )
            finally:
                close_fn = getattr(res, "close", None)
                if callable(close_fn):
                    close_fn()
        except Exception as e:
            raise ValueError(f"Media validation failed: {str(e)}")

        logger.info(f"[Media] Download successful for URL: {media_url}")

        # Transition state to VALIDATING (abort if cancelled)
        elapsed_val = int(time.time() - start_time)
        if not _transition_if_not_cancelled(db, queue_id, "VALIDATING", "Validating", 30, elapsed_val):
            logger.info(f"[Worker] Queue ID {queue_id} cancelled before VALIDATING; aborting.")
            return {"outcome": "cancelled", "queue_id": queue_id}

        broadcast_status(queue_id, {
            "status": "VALIDATING",
            "current_step": "Validating",
            "progress_percent": 30,
            "elapsed_time": elapsed_val,
        })

        is_reels = media_type == "REELS"

        # 4. Transition state to CREATING_CONTAINER (abort if cancelled)
        elapsed_cc = int(time.time() - start_time)
        if not _transition_if_not_cancelled(db, queue_id, "CREATING_CONTAINER", "Creating Container", 50, elapsed_cc):
            logger.info(f"[Worker] Queue ID {queue_id} cancelled before CREATING_CONTAINER; aborting.")
            return {"outcome": "cancelled", "queue_id": queue_id}

        broadcast_status(queue_id, {
            "status": "CREATING_CONTAINER",
            "current_step": "Creating Container",
            "progress_percent": 50,
            "elapsed_time": elapsed_cc,
        })

        logger.info(f"[Instagram] Creating media container for @{username}")
        creation_id = InstagramClient.create_media_container(
            instagram_business_id=ig_business_id,
            media_url=media_url,
            caption=caption,
            access_token=decrypted_token,
            is_video=is_reels,
            username=username,
            queue_id=queue_id,
            retry_count=current_retry_count,
        )
        logger.info(f"[Instagram] Container ID received for @{username}: {creation_id}")

        # 5. Transition state to WAITING_CONTAINER (abort if cancelled)
        elapsed_wc = int(time.time() - start_time)
        if not _transition_if_not_cancelled(db, queue_id, "WAITING_CONTAINER", "Waiting Container", 70, elapsed_wc):
            logger.info(f"[Worker] Queue ID {queue_id} cancelled before WAITING_CONTAINER; aborting publish.")
            return {"outcome": "cancelled", "queue_id": queue_id}

        broadcast_status(queue_id, {
            "status": "WAITING_CONTAINER",
            "current_step": "Waiting Container",
            "progress_percent": 70,
            "elapsed_time": elapsed_wc,
        })

        logger.info(f"[Instagram] Waiting for processing for @{username}")
        InstagramClient.wait_for_container_processing(
            container_id=creation_id,
            access_token=decrypted_token,
            username=username,
            queue_id=queue_id,
            retry_count=current_retry_count,
            should_cancel=lambda: _is_cancelled(db, queue_id),
        )

        # 6. Atomically transition to PUBLISHING; abort if cancelled right before media_publish
        elapsed_pub = int(time.time() - start_time)
        if not _transition_if_not_cancelled(db, queue_id, "PUBLISHING", "Publishing", 90, elapsed_pub):
            logger.info(f"[Worker] Queue ID {queue_id} cancelled before PUBLISHING; media_publish skipped.")
            return {"outcome": "cancelled", "queue_id": queue_id}

        broadcast_status(queue_id, {
            "status": "PUBLISHING",
            "current_step": "Publishing",
            "progress_percent": 90,
            "elapsed_time": elapsed_pub,
        })

        db.expire_all()
        queue_item = db.query(PublishingQueue).filter(PublishingQueue.id == queue_id).first()

        logger.info(f"[Instagram] Publishing media for @{username}")
        published_media_id = InstagramClient.publish_media_container(
            instagram_business_id=ig_business_id,
            creation_id=creation_id,
            access_token=decrypted_token,
            username=username,
            queue_id=queue_id,
            retry_count=current_retry_count,
        )
        logger.info(f"[Instagram] Media published successfully for @{username}: Media ID {published_media_id}")

        # Persist history immediately after publish succeeds so a verification error cannot cause duplicate posts
        logger.info("[Database] Saving history")
        history = PublishingHistory(
            post_id=post_id,
            account_id=account_id,
            media_id=published_media_id,
            published_time=datetime.utcnow(),
            caption=caption,
            media_url=media_url,
            username=username,
        )
        db.add(history)
        db.commit()

        # 7. Verification step (non-fatal if publish already succeeded and is recorded)
        try:
            InstagramClient.verify_published_post(
                media_id=published_media_id,
                access_token=decrypted_token,
                username=username,
                queue_id=queue_id,
                retry_count=current_retry_count,
            )
            completed_step = "Completed"
        except Exception as verify_err:
            logger.warning(
                f"[Instagram] Post published (Media ID {published_media_id}) for @{username}, "
                f"but post-publish verification returned an error: {verify_err}"
            )
            completed_step = f"Completed (verification warning: {str(verify_err)})"

        # Transition state to SUCCESS / Completed
        queue_item.status = "SUCCESS"
        queue_item.current_step = completed_step
        queue_item.progress_percent = 100
        queue_item.elapsed_time = int(time.time() - start_time)
        db.commit()

        logger.info(f"[Status] Updating progress: Queue ID {queue_id} -> SUCCESS")

        broadcast_status(queue_id, {
            "status": "SUCCESS",
            "current_step": completed_step,
            "progress_percent": 100,
            "elapsed_time": queue_item.elapsed_time,
            "media_id": published_media_id,
        })

        db.add(AuditLog(
            user_id=user_id,
            action="Publishing",
            description=f"Successfully published post ID {post_id} to @{username} (Media ID: {published_media_id})",
        ))
        db.commit()
        logger.info(f"[Completed] Queue ID {queue_id} (@{username})")
        return {"outcome": "success", "queue_id": queue_id, "media_id": published_media_id}

    except PublishingCancelledError:
        db.rollback()
        logger.info(f"[Worker] Queue ID {queue_id} (@{username}) cancelled during processing; aborting cleanly.")
        return {"outcome": "cancelled", "queue_id": queue_id}

    except InstagramAPIError as e:
        db.rollback()
        if _is_cancelled(db, queue_id):
            logger.info(f"[Worker] Queue ID {queue_id} (@{username}) was cancelled during Meta call; skipping error/retry.")
            return {"outcome": "cancelled", "queue_id": queue_id}
        tb = traceback.format_exc()
        logger.error(f"[Worker] Instagram Graph API exception for queue #{queue_id} (@{username}): {str(e)}\n{tb}")

        payload_body = {
            "caption": caption,
            "media_url": media_url,
            "media_type": media_type,
        }
        db.add(PublishingLog(
            queue_id=queue_id,
            http_status=e.status_code,
            meta_error_code=str(e.fb_error_code) if e.fb_error_code else None,
            subcode=str(e.error_subcode) if e.error_subcode else None,
            message=str(e),
            fbtrace_id=e.fbtrace_id,
            request_url=last_request_url,
            request_body=json.dumps(payload_body),
            response=json.dumps(e.raw_response) if e.raw_response else tb,
            retry_count=current_retry_count,
        ))
        db.commit()

        elapsed = int(time.time() - start_time)
        queue_item = db.query(PublishingQueue).filter(PublishingQueue.id == queue_id).first()
        if not queue_item:
            return {"outcome": "failed", "queue_id": queue_id}
        if queue_item.status in CANCELLED_STATUSES:
            return {"outcome": "cancelled", "queue_id": queue_id}

        queue_item.elapsed_time = elapsed
        is_transient = e.status_code in TRANSIENT_HTTP_STATUSES or e.status_code is None

        if is_transient and current_retry_count < MAX_RETRIES:
            new_retry = current_retry_count + 1
            delay = 2 ** new_retry
            queue_item.retry_count = new_retry
            queue_item.status = "Retrying"
            queue_item.current_step = f"Retrying attempt {new_retry}/{MAX_RETRIES} due to transient error: {str(e)}"
            db.commit()

            broadcast_status(queue_id, {
                "status": "Retrying",
                "current_step": queue_item.current_step,
                "progress_percent": queue_item.progress_percent,
                "elapsed_time": elapsed,
                "retry_count": new_retry,
            })
            return {"outcome": "retry", "queue_id": queue_id, "retry_delay": delay}

        queue_item.status = "FAILED"
        queue_item.current_step = f"Failed: {str(e)}"
        db.commit()

        broadcast_status(queue_id, {
            "status": "FAILED",
            "current_step": queue_item.current_step,
            "progress_percent": queue_item.progress_percent,
            "elapsed_time": elapsed,
            "error_message": str(e),
        })

        db.add(AuditLog(
            user_id=user_id,
            action="Failures",
            description=f"Publishing failed for @{username}: {str(e)}",
        ))
        db.commit()
        return {"outcome": "failed", "queue_id": queue_id, "error": str(e)}

    except Exception as general_err:
        db.rollback()
        if _is_cancelled(db, queue_id):
            logger.info(f"[Worker] Queue ID {queue_id} (@{username}) was cancelled during execution; skipping failure log.")
            return {"outcome": "cancelled", "queue_id": queue_id}
        err_detail = str(general_err) or type(general_err).__name__
        tb = traceback.format_exc()
        logger.error(f"[Worker] General exception for queue #{queue_id} (@{username}): {err_detail}\n{tb}")

        db.add(PublishingLog(
            queue_id=queue_id,
            http_status=500,
            message=err_detail,
            response=tb,
            retry_count=current_retry_count,
        ))
        db.commit()

        elapsed = int(time.time() - start_time)
        queue_item = db.query(PublishingQueue).filter(PublishingQueue.id == queue_id).first()
        if queue_item and queue_item.status in CANCELLED_STATUSES:
            return {"outcome": "cancelled", "queue_id": queue_id}
        if queue_item:
            queue_item.status = "FAILED"
            queue_item.current_step = f"Failed: {err_detail}"
            queue_item.elapsed_time = elapsed
            db.commit()

            broadcast_status(queue_id, {
                "status": "FAILED",
                "current_step": queue_item.current_step,
                "progress_percent": queue_item.progress_percent,
                "elapsed_time": elapsed,
                "error_message": err_detail,
            })

        db.add(AuditLog(
            user_id=user_id,
            action="Failures",
            description=f"Publishing runtime failure for @{username}: {err_detail}",
        ))
        db.commit()
        return {"outcome": "failed", "queue_id": queue_id, "error": err_detail}

    finally:
        db.close()


@celery_app.task(name="app.tasks.process_queue_task", bind=True)
def process_queue_task(self, queue_id: Optional[int] = None):
    """
    Process queued Instagram publishing jobs.

    - When ``queue_id`` is provided, atomically claims and processes only that job
      so each account in a multi-account campaign runs independently.
    - When ``queue_id`` is omitted, atomically claims and drains all claimable
      jobs in FIFO order without relying on chained ``apply_async`` calls that
      can be orphaned when no standalone Celery worker is consuming from Redis.
    """
    request = getattr(self, "request", None)
    is_celery_worker = bool(
        request is not None
        and getattr(request, "id", None)
        and not getattr(request, "called_directly", True)
        and not getattr(request, "is_eager", False)
    )

    logger.info(
        f"Executing queue worker (queue_id={queue_id}, celery_worker={is_celery_worker})."
    )

    processed: List[int] = []
    succeeded: List[int] = []
    failed: List[int] = []
    retrying: List[int] = []
    cancelled: List[int] = []
    # Map of queue_id -> ready_at monotonic timestamp for in-process transient retries
    deferred_retries: Dict[int, float] = {}

    # Single-job mode (dispatched per account by active Celery worker or targeted retry)
    if queue_id is not None:
        db = SessionLocal()
        try:
            claimed = _claim_next_queue_item(db, target_queue_id=queue_id)
        finally:
            db.close()

        if not claimed:
            return {"status": "idle", "message": f"Queue item {queue_id} is not claimable."}

        result = _process_single_queue_item(int(claimed.id))
        outcome = result.get("outcome")
        if outcome == "success":
            succeeded.append(int(claimed.id))
        elif outcome == "failed":
            failed.append(int(claimed.id))
        elif outcome == "cancelled":
            cancelled.append(int(claimed.id))
        elif outcome == "retry":
            retrying.append(int(claimed.id))
            delay = int(result.get("retry_delay", 2))
            if is_celery_worker:
                try:
                    process_queue_task.apply_async(
                        kwargs={"queue_id": int(claimed.id)},
                        countdown=delay,
                    )
                except Exception as err:
                    logger.warning(f"[Celery Worker] Retry reschedule failed for #{claimed.id}: {err}")
                    time.sleep(min(delay, 5))
                    return process_queue_task.run(queue_id=int(claimed.id))
            else:
                # In-process fallback: retry immediately after a capped backoff so the job is never stranded
                time.sleep(min(delay, 5))
                return process_queue_task.run(queue_id=int(claimed.id))

        return {
            "status": "completed",
            "processed": [int(claimed.id)],
            "succeeded": succeeded,
            "failed": failed,
            "retrying": retrying,
            "cancelled": cancelled,
        }

    # Drain mode: process every claimable job in FIFO order so no account is left stuck in QUEUED
    while True:
        now = time.monotonic()
        not_ready = {qid for qid, ready_at in deferred_retries.items() if ready_at > now}

        db = SessionLocal()
        try:
            claimed = _claim_next_queue_item(db, excluded_ids=not_ready)
        finally:
            db.close()

        if not claimed:
            # If any transient retries are waiting in-process, wait until the next one is due
            if deferred_retries and not is_celery_worker:
                next_qid, next_ready_at = min(deferred_retries.items(), key=lambda kv: kv[1])
                sleep_for = max(0.0, min(next_ready_at - time.monotonic(), 5.0))
                if sleep_for > 0:
                    time.sleep(sleep_for)
                deferred_retries.pop(next_qid, None)
                continue
            break

        claimed_id = int(claimed.id)
        deferred_retries.pop(claimed_id, None)
        logger.info(f"[Worker] Job picked: Queue ID {claimed_id}")
        processed.append(claimed_id)

        result = _process_single_queue_item(claimed_id)
        outcome = result.get("outcome")
        if outcome == "success":
            succeeded.append(claimed_id)
        elif outcome == "failed":
            failed.append(claimed_id)
        elif outcome == "cancelled":
            cancelled.append(claimed_id)
        elif outcome == "retry":
            retrying.append(claimed_id)
            delay = int(result.get("retry_delay", 2))
            if is_celery_worker:
                try:
                    process_queue_task.apply_async(
                        kwargs={"queue_id": claimed_id},
                        countdown=delay,
                    )
                except Exception as err:
                    logger.warning(f"[Celery Worker] Retry reschedule failed for #{claimed_id}: {err}")
                    deferred_retries[claimed_id] = time.monotonic() + min(delay, 5)
            else:
                # Defer behind other ready accounts, then retry in-process after capped backoff
                deferred_retries[claimed_id] = time.monotonic() + min(delay, 5)

    if not processed:
        return {"status": "idle", "message": "No queued posts to publish."}

    return {
        "status": "completed",
        "processed": processed,
        "succeeded": succeeded,
        "failed": failed,
        "retrying": retrying,
        "cancelled": cancelled,
    }
