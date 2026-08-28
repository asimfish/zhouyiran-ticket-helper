"""Shared configuration and security primitives for the local demo."""

import hashlib
import hmac
from urllib.parse import urlparse


UI_VERSION = "damai-like-local-v1"
CAPABILITY_ENV = "ZHOUYIRAN_DEMO_CAPABILITY"
SIGNING_KEY_ENV = "ZHOUYIRAN_DEMO_SIGNING_KEY"
CONTROL_CAPABILITY_COOKIE = "zy_demo_control_cap"

VIEWPORT = {
    "width": 390,
    "height": 844,
    "device_scale_factor": 1,
}

EVENT = {
    "title": "周翊然 2026 生日会「向光而行」",
    "subtitle": "本地教学仿真",
    "date": "2026.11.22 周日 19:30",
    "city": "上海",
    "venue": "星海艺术中心（仿真场馆）",
    "sale_label": "11月10日 20:00",
}

TIERS = {
    "vip": {"name": "VIP 内场", "price": 1280},
    "front": {"name": "前排看台", "price": 780},
    "back": {"name": "后排看台", "price": 380},
}

ATTENDEES = {
    "demo-attendee-001": {
        "name": "李同学",
        "masked_id": "31***********214",
    },
}

COORDS = {
    "detail": {
        "buy": (192, 782, 374, 828),
    },
    "select": {
        "date": (16, 188, 250, 232),
        "tiers": {
            "vip": (16, 285, 185, 345),
            "front": (205, 285, 374, 345),
            "back": (16, 358, 185, 418),
        },
        "confirm": (16, 782, 374, 828),
    },
    "confirm": {
        "attendee": (16, 252, 374, 335),
        "terms": (16, 695, 374, 735),
        "submit": (224, 782, 374, 828),
    },
}


def validate_mock_origin(base):
    parsed = urlparse(base)
    try:
        port = parsed.port
    except ValueError as exc:
        raise ValueError("端口无效") from exc
    if parsed.scheme != "http":
        raise ValueError("演示地址必须使用 http")
    if parsed.hostname != "127.0.0.1":
        raise ValueError("演示地址必须使用精确 IPv4 loopback")
    if parsed.username or parsed.password:
        raise ValueError("演示地址不能包含凭据")
    if port is None or not 1 <= port <= 65535:
        raise ValueError("演示地址必须包含有效端口")
    if parsed.path not in ("", "/") or parsed.query or parsed.fragment:
        raise ValueError("演示 base 不能包含路径、查询或 fragment")
    return f"http://127.0.0.1:{port}"


def _canonical_fields(*fields):
    chunks = []
    for field in fields:
        encoded = str(field).encode("utf-8")
        chunks.append(len(encoded).to_bytes(4, "big"))
        chunks.append(encoded)
    return b"".join(chunks)


def sign_page(capability, run_id, ui_version, path, session_id):
    if not capability:
        raise ValueError("capability 不能为空")
    message = _canonical_fields(run_id, ui_version, path, session_id)
    return hmac.new(
        capability.encode("utf-8"),
        message,
        hashlib.sha256,
    ).hexdigest()


def verify_page_signature(
    signature,
    capability,
    run_id,
    ui_version,
    path,
    session_id,
):
    expected = sign_page(
        capability,
        run_id,
        ui_version,
        path,
        session_id,
    )
    return hmac.compare_digest(str(signature), expected)


def rect_center(rect):
    x1, y1, x2, y2 = rect
    return ((x1 + x2) / 2.0, (y1 + y2) / 2.0)
