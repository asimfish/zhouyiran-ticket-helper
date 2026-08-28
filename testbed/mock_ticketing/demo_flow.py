"""Thread-safe idempotent submission state for the local demo."""

import hashlib
import hmac
import math
import secrets
import threading
import time
import uuid

from mock_ticketing.demo_profile import ATTENDEES, TIERS


class DemoFlowError(Exception):
    def __init__(self, status, code, message):
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message


class DemoSubmissionStore:
    def __init__(self, ttl_seconds=120, retention_seconds=300):
        self.ttl_seconds = float(ttl_seconds)
        if not math.isfinite(self.ttl_seconds) or self.ttl_seconds <= 0:
            raise ValueError("ttl_seconds 必须是有限正数")
        self.retention_seconds = float(retention_seconds)
        if (
            not math.isfinite(self.retention_seconds)
            or self.retention_seconds <= 0
        ):
            raise ValueError("retention_seconds 必须是有限正数")
        self._lock = threading.Lock()
        self._records = {}

    @staticmethod
    def _public(record):
        result = {
            key: value
            for key, value in record.items()
            if not key.startswith("_")
        }
        return dict(result)

    def prepare(
        self,
        *,
        run_id,
        session_id,
        tier,
        attendee_id,
        quantity,
        terms_accepted,
    ):
        if not isinstance(tier, str) or tier not in TIERS:
            raise DemoFlowError(400, "invalid_tier", "未知票档")
        if not isinstance(attendee_id, str) or attendee_id not in ATTENDEES:
            raise DemoFlowError(400, "invalid_attendee", "未知演示观演人")
        if isinstance(quantity, bool) or not isinstance(quantity, int) or quantity != 1:
            raise DemoFlowError(400, "invalid_quantity", "演示固定购买 1 张")
        if terms_accepted is not True:
            raise DemoFlowError(400, "terms_required", "必须同意本地演示条款")
        if (
            not isinstance(run_id, str)
            or not run_id
            or not isinstance(session_id, str)
            or not session_id
        ):
            raise DemoFlowError(400, "invalid_binding", "缺少 run 或 session")

        now = time.time()
        now_mono = time.monotonic()
        token = secrets.token_urlsafe(32)
        token_hash = hashlib.sha256(token.encode("utf-8")).digest()
        submission_id = uuid.uuid4().hex
        record = {
            "submission_id": submission_id,
            "token_digest": token_hash.hex()[:16],
            "state": "prepared",
            "run_id": str(run_id),
            "session_id": str(session_id),
            "tier": tier,
            "attendee_id": attendee_id,
            "quantity": 1,
            "terms_accepted": True,
            "created_at": now,
            "order_id": None,
            "latency": None,
            "reason": None,
            "error_code": None,
            "_token_hash": token_hash,
            "_expires_mono": now_mono + self.ttl_seconds,
            "_finished_mono": None,
            "_condition": threading.Condition(),
        }
        with self._lock:
            self._purge_locked(now_mono)
            self._records[submission_id] = record
        response = self._public(record)
        response["token"] = token
        return response

    def _get_record(self, submission_id):
        if not isinstance(submission_id, str) or not submission_id:
            raise DemoFlowError(
                400,
                "invalid_submission_id",
                "submission_id 必须是非空字符串",
            )
        with self._lock:
            record = self._records.get(submission_id)
        if record is None:
            raise DemoFlowError(404, "not_found", "submission 不存在")
        return record

    @staticmethod
    def _validate_binding(record, run_id, session_id, token):
        fields_match = (
            str(run_id) == record["run_id"]
            and str(session_id) == record["session_id"]
        )
        supplied_hash = hashlib.sha256(str(token).encode("utf-8")).digest()
        token_matches = hmac.compare_digest(
            supplied_hash,
            record["_token_hash"],
        )
        if not fields_match or not token_matches:
            raise DemoFlowError(409, "binding_conflict", "submission 绑定不一致")

    @staticmethod
    def _refresh_expiry(record, now_mono=None):
        now_mono = time.monotonic() if now_mono is None else now_mono
        if (
            record["state"] == "prepared"
            and now_mono > record["_expires_mono"]
        ):
            record["state"] = "expired"
            record["reason"] = "demo token 已过期"
            record["error_code"] = "expired"
            record["_finished_mono"] = record["_expires_mono"]

    def _purge_locked(self, now_mono):
        stale_ids = []
        for submission_id, record in self._records.items():
            with record["_condition"]:
                self._refresh_expiry(record, now_mono)
                finished = record["_finished_mono"]
                if (
                    finished is not None
                    and now_mono - finished >= self.retention_seconds
                ):
                    stale_ids.append(submission_id)
        for submission_id in stale_ids:
            del self._records[submission_id]

    def submit(
        self,
        *,
        run_id,
        session_id,
        submission_id,
        token,
        reserve,
    ):
        record = self._get_record(submission_id)
        condition = record["_condition"]
        with condition:
            self._validate_binding(record, run_id, session_id, token)
            self._refresh_expiry(record)
            while record["state"] == "submitting":
                condition.wait()
            if record["state"] in {"succeeded", "failed"}:
                return self._public(record), False
            if record["state"] == "expired":
                raise DemoFlowError(410, "expired", record["reason"])
            record["state"] = "submitting"

        try:
            ok, result, latency = reserve(
                record["tier"],
                record["session_id"],
            )
            error_code = None if ok else "reserve_rejected"
            reason = None if ok else str(result)
        except Exception:
            ok = False
            result = None
            latency = None
            error_code = "reserve_error"
            reason = "内部提交失败"

        with condition:
            record["latency"] = latency
            if ok:
                record["state"] = "succeeded"
                record["order_id"] = result
            else:
                record["state"] = "failed"
                record["reason"] = reason
                record["error_code"] = error_code
            record["_finished_mono"] = time.monotonic()
            condition.notify_all()
            return self._public(record), True

    def get(self, submission_id):
        record = self._get_record(submission_id)
        with record["_condition"]:
            self._refresh_expiry(record)
            return self._public(record)
