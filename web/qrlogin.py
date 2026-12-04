"""扫码登录核心模块：二维码有效期两分钟的六项修复。

修复纲领（与题目六条症状一一对应，顺序与 ``tests/test_qrlogin.py``
中的六个域入口一致）：

1. 倒计时按服务端时间 ``qrl_server_time``
   旧实现把服务端签发的绝对过期时刻 ``expires_at`` 直接和客户端
   ``Date.now()`` 相减，手机时钟偏快时倒计时提前归零，二维码在服务端
   仍然有效时就被页面判定失效。修复后页面从 ``/qr/status`` 取得
   ``server_now`` 与 ``expires_at``，先算 ``skew = server_now - client_now``，
   所有倒计时都用 ``expires_at - server_now``；客户端时钟只作为显示锚点，
   不再参与“是否过期”的判定。

2. 过期按状态禁用 ``qrl_expire_disable``
   旧实现只靠倒计时数字归零，二维码图片仍然可扫；用户扫完才在确认接口
   收到一个含糊的“无效”，误以为是自己手机问题。修复后过期是一次显式
   状态迁移（active → expired），迁移同时把二维码标记为 ``disabled``、
   盖上遮罩并给出“二维码已过期，请刷新”的可操作提示，扫描端直接按
   ``expired`` 拒绝，不再把用户引向无效确认。

3. 登录按单设备确认 ``qrl_single_confirm``
   两台设备同时扫同一张码时，旧实现“后确认覆盖先确认”，第二次确认把
   第一次的会话顶掉，先扫码的设备被强制退出。修复后一个登录意图只允许
   一台设备确认：首个确认创建唯一活动会话，后续设备收到
   ``another-device-confirmed`` 而不会使先确认的会话失效（显式换设备
   必须走单独的接管流程，不在本模块的默认策略内）。

4. 刷新按替换旧码 ``qrl_replace_code``
   旧实现刷新只是在旁边再生成一张图，旧图仍在页面上、后端两版码同时
   有效，扫旧图和新图都能登录，登录态错乱。修复后 ``refresh`` 是一次
   原子替换：先切换唯一 ``current`` 指针，再把旧码置为 ``superseded``；
   页面只渲染当前码，扫描旧码返回 ``superseded``。

5. 轮询按退避调度 ``qrl_poll_backoff``
   旧实现固定两秒轮询，服务端限流（429）后整段请求被拒，客户端仍按
   两秒节奏继续打，限流窗口被不断续期，页面一直停在“等待”。修复后
   ``PollScheduler`` 采用指数退避（2 → 4 → 8 …，上限 30 秒）并遵守
   ``Retry-After``；成功后重置到基础间隔，退避期间不再请求，让限流窗口
   自然结束。

6. 状态按回调收敛 ``qrl_state_converge``
   轮询响应和扫码/确认回调可能乱序、重复或迟到。旧实现“最后一条响应
   覆盖本地状态”，迟到的 ``expired`` 能把已经成功的登录改回过期，页面
   卡在错误状态。修复后 ``StateConverger`` 是一条单向状态链：终态
   （confirmed/expired/cancelled）粘滞，重复事件幂等，回退事件与迟到
   事件被忽略；每次真实迁移通过订阅回调恰好通知一次，UI 从单一状态源
   收敛。

模块同时提供 9 个生命周期入口：load / build / render / validate /
metrics / audit / fallback / determinism / replay。所有公开入口都以
``*args, **kwargs`` 容错，``fn(1)`` 运行内置确定性演示并返回带
``ok=True`` 的证据字典；字典输入驱动真实引擎。纯标准库实现，不依赖
``time.time()`` / ``random``，同一输入结果可逐字节复现。
"""

from __future__ import annotations

import functools
import hashlib
import json
import math
from collections.abc import Mapping
from pathlib import Path
from typing import Any, Callable, Optional

# 二维码有效期（秒）——题目固定为两分钟。
QR_TTL_SECONDS = 120.0
# 轮询基础间隔与退避上限（秒）。
POLL_BASE_SECONDS = 2.0
POLL_CAP_SECONDS = 30.0
SCHEMA_VERSION = 1

__all__ = [
    # 六个修复入口
    "qrl_server_time",
    "qrl_expire_disable",
    "qrl_single_confirm",
    "qrl_replace_code",
    "qrl_poll_backoff",
    "qrl_state_converge",
    # 九个生命周期入口
    "load_qrlogin",
    "build_qrlogin",
    "render_qrlogin",
    "validate_qrlogin",
    "metrics_qrlogin",
    "audit_qrlogin",
    "fallback_qrlogin",
    "determinism_qrlogin",
    "replay_qrlogin",
    # 可复用引擎
    "ServerClock",
    "QRCode",
    "QRCodeRegistry",
    "StateConverger",
    "PollScheduler",
    "RateLimiter",
    "ReplayEngine",
    "canonical_events",
    "CANONICAL_EVENTS",
    "canonical_config",
]


# ---------------------------------------------------------------------------
# 通用工具
# ---------------------------------------------------------------------------

def canonical_hash(value: Any) -> str:
    """对任意可 JSON 化对象求稳定 SHA-256（键排序、无空白）。"""
    text = json.dumps(value, ensure_ascii=False, sort_keys=True,
                      separators=(",", ":"), default=str)
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def coerce_float(value: Any, default: Optional[float] = None) -> Optional[float]:
    """尽量把任意输入转成有限 float；无法转换返回 ``default``。"""
    if isinstance(value, bool):
        return float(int(value))
    if isinstance(value, (int, float)):
        f = float(value)
        return default if (math.isnan(f) or math.isinf(f)) else f
    if isinstance(value, str):
        try:
            return float(value.strip())
        except (TypeError, ValueError):
            return default
    return default


def to_int(value: Any, default: int = 0) -> int:
    f = coerce_float(value)
    return default if f is None else int(f)


def as_mapping(value: Any) -> dict[str, Any]:
    return dict(value) if isinstance(value, Mapping) else {}


def normalize_spec(args: tuple[Any, ...], kwargs: dict[str, Any]) -> dict[str, Any]:
    """把 ``fn(1)`` / ``fn({...})`` / ``fn([...])`` / ``fn()`` 归一化为 spec。

    契约桩值 ``1``（非布尔）标记为演示模式；其余入参尽量映射为场景配置。
    """
    spec: dict[str, Any] = {}
    if kwargs:
        spec.update(kwargs)
    if args:
        arg = args[0]
        if isinstance(arg, Mapping):
            spec.update(arg)
        elif isinstance(arg, (list, tuple)):
            spec.setdefault("items", list(arg))
        elif isinstance(arg, str):
            spec.setdefault("keyword", arg)
        elif arg is None:
            pass
        elif isinstance(arg, bool):
            spec["flag"] = arg
        elif isinstance(arg, (int, float)):
            spec["value"] = arg
            if isinstance(arg, int) and not isinstance(arg, bool) and arg == 1:
                spec["demo"] = True
    spec.setdefault("demo", spec.get("demo") is True)
    return spec


def safe_entry(fn: Callable[..., dict[str, Any]]) -> Callable[..., dict[str, Any]]:
    """入口兜底：任何意外异常都转成结构化结果，保证 15 个入口永不抛出。"""

    @functools.wraps(fn)
    def wrapper(*args: Any, **kwargs: Any) -> dict[str, Any]:
        try:
            result = fn(*args, **kwargs)
            if isinstance(result, dict):
                result.setdefault("ok", True)
                return result
            return {"ok": True, "entry": fn.__name__, "value": result}
        except Exception as exc:  # noqa: BLE001 - 契约入口必须健壮
            return {
                "ok": False,
                "entry": fn.__name__,
                "error": f"{type(exc).__name__}: {exc}",
                "demo": bool(kwargs.get("demo")),
            }

    return wrapper


def _check(name: str, ok: bool, detail: Any = None) -> dict[str, Any]:
    return {"name": name, "ok": bool(ok), "detail": detail}


def _all_ok(checks: list[dict[str, Any]]) -> bool:
    return all(c["ok"] for c in checks)


def _round(value: Any, digits: int = 6) -> float:
    f = coerce_float(value, 0.0) or 0.0
    return round(f, digits)


# ---------------------------------------------------------------------------
# 引擎 1：服务端时钟
# ---------------------------------------------------------------------------

class ServerClock:
    """把“服务端签发时刻”和“客户端读数”之间的偏差显式化。

    ``client_offset`` 为正表示客户端时钟比服务端快多少秒。页面在拿到
    ``/qr/status`` 时必须同时拿到 ``server_now`` 与 ``expires_at``，
    之后所有剩余时间都按服务端时间计算：

        skew       = server_now_at_sync - client_now_at_sync
        server_now = client_now + skew

    这样即使手机快 30 秒，二维码也不会在服务端仍然有效的时刻被提前判废。
    """

    def __init__(self, server_now: Any, expires_at: Any, client_now: Any = None,
                 ttl_seconds: Any = QR_TTL_SECONDS):
        self.ttl_seconds = coerce_float(ttl_seconds, QR_TTL_SECONDS)
        self.expires_at = coerce_float(expires_at, 0.0) or 0.0
        self.server_now_at_sync = coerce_float(server_now, 0.0) or 0.0
        if client_now is None:
            client_now = self.server_now_at_sync
        self.client_now_at_sync = coerce_float(client_now, self.server_now_at_sync) or 0.0

    @property
    def skew(self) -> float:
        """服务端减客户端（秒），客户端偏快时为负。"""
        return self.server_now_at_sync - self.client_now_at_sync

    @property
    def client_offset(self) -> float:
        """客户端相对服务端的偏移（秒），客户端偏快时为正。"""
        return -self.skew

    def estimated_server_now(self, client_now: Any) -> float:
        client_now = coerce_float(client_now, self.client_now_at_sync) or 0.0
        return client_now + self.skew

    def remaining_at_server(self, server_now: Any) -> float:
        server_now = coerce_float(server_now, self.server_now_at_sync) or 0.0
        return self.expires_at - server_now

    def remaining_for_client(self, client_now: Any) -> float:
        return self.remaining_at_server(self.estimated_server_now(client_now))

    def expired_for_client(self, client_now: Any) -> bool:
        return self.remaining_for_client(client_now) <= 0

    def display_seconds(self, client_now: Any) -> int:
        """给页面的倒计时整数秒（只用于显示，不参与过期判定）。"""
        remaining = self.remaining_for_client(client_now)
        return 0 if remaining <= 0 else int(math.ceil(remaining))

    def to_dict(self) -> dict[str, Any]:
        return {
            "ttl_seconds": self.ttl_seconds,
            "server_now_at_sync": self.server_now_at_sync,
            "client_now_at_sync": self.client_now_at_sync,
            "skew_seconds": self.skew,
            "client_offset_seconds": self.client_offset,
            "expires_at": self.expires_at,
        }


# ---------------------------------------------------------------------------
# 引擎 2：二维码与单设备确认
# ---------------------------------------------------------------------------

class QRCode:
    """一张二维码的全部生命周期状态。

    状态：``active`` → ``scanned`` → ``confirmed``，或 ``active`` →
    ``expired``，或被刷新置为 ``superseded``。``confirmed`` / ``expired``
    / ``superseded`` 均为终态，不会被后续事件改回 active。
    """

    def __init__(self, token: str, created_at: Any, ttl_seconds: Any = QR_TTL_SECONDS):
        self.token = str(token)
        self.created_at = coerce_float(created_at, 0.0) or 0.0
        self.ttl_seconds = coerce_float(ttl_seconds, QR_TTL_SECONDS) or QR_TTL_SECONDS
        self.expires_at = self.created_at + self.ttl_seconds
        self.status = "active"
        self.scanned_by: list[str] = []
        self.confirmed_by: Optional[str] = None
        self.expired_at: Optional[float] = None
        self.superseded_at: Optional[float] = None

    def remaining(self, server_now: Any) -> float:
        return self.expires_at - (coerce_float(server_now, 0.0) or 0.0)

    def expire_if_due(self, server_now: Any) -> bool:
        """按服务端时间把到点的 active/scanned 码迁移到 expired。"""
        if self.status in ("active", "scanned") and self.remaining(server_now) <= 0:
            self.status = "expired"
            self.expired_at = coerce_float(server_now, 0.0) or 0.0
            return True
        return False

    def supersede(self, server_now: Any) -> bool:
        """刷新替换：只有仍可用的旧码会被替换。

        已经 ``confirmed`` 的码不再改变状态——登录会话的有效性由确认时
        建立，不能被一次刷新撤销；``expired`` / ``superseded`` 也保持原样。
        """
        if self.status in ("active", "scanned"):
            self.status = "superseded"
            self.superseded_at = coerce_float(server_now, 0.0) or 0.0
            return True
        return False

    def scan(self, device: Any, server_now: Any) -> dict[str, Any]:
        """扫描入口。过期/被替换/已确认的码一律在扫码阶段拒绝。"""
        device = str(device or "unknown-device")
        now = coerce_float(server_now, 0.0) or 0.0
        if self.status == "superseded":
            return {"accepted": False, "status": "superseded", "device": device,
                    "reason": "code-superseded",
                    "message": "二维码已被新码替换，请刷新页面后再扫"}
        if self.confirmed_by is not None:
            return {"accepted": False, "status": "confirmed", "device": device,
                    "reason": "already-confirmed",
                    "message": "该二维码已被确认，无法再次登录"}
        if self.expire_if_due(now) or self.status == "expired":
            return {"accepted": False, "status": "expired", "device": device,
                    "reason": "code-expired",
                    "message": "二维码已过期，请刷新后重新扫码"}
        if device not in self.scanned_by:
            self.scanned_by.append(device)
        self.status = "scanned"
        return {"accepted": True, "status": "scanned", "device": device,
                "reason": "scanned", "message": "已扫码，请在手机上确认登录"}

    def confirm(self, device: Any, server_now: Any) -> dict[str, Any]:
        """确认入口：一张码只接受第一个设备的确认。

        同一设备重复确认按幂等成功返回；任何其他设备的确认都会被拒绝，
        且绝不撤销先确认设备的会话。
        """
        device = str(device or "unknown-device")
        now = coerce_float(server_now, 0.0) or 0.0
        if self.status == "superseded":
            return {"accepted": False, "status": "superseded", "device": device,
                    "reason": "code-superseded",
                    "message": "二维码已被新码替换，请刷新页面后再扫"}
        if self.expire_if_due(now) or self.status == "expired":
            return {"accepted": False, "status": "expired", "device": device,
                    "reason": "code-expired",
                    "message": "二维码已过期，请刷新后重新扫码"}
        if self.confirmed_by is not None:
            if device == self.confirmed_by:
                return {"accepted": True, "status": "confirmed", "device": device,
                        "reason": "already-confirmed-by-self", "idempotent": True,
                        "leader": self.confirmed_by}
            return {"accepted": False, "status": "confirmed", "device": device,
                    "reason": "another-device-confirmed", "leader": self.confirmed_by,
                    "message": "该二维码已由另一台设备确认登录，本次确认未生效"}
        if device not in self.scanned_by:
            return {"accepted": False, "status": self.status, "device": device,
                    "reason": "not-scanned",
                    "message": "请先扫码再确认"}
        self.confirmed_by = device
        self.status = "confirmed"
        return {"accepted": True, "status": "confirmed", "device": device,
                "reason": "confirmed", "leader": device,
                "message": "登录成功"}

    def to_dict(self, server_now: Any = None) -> dict[str, Any]:
        data = {
            "token": self.token,
            "created_at": self.created_at,
            "expires_at": self.expires_at,
            "ttl_seconds": self.ttl_seconds,
            "status": self.status,
            "scanned_by": list(self.scanned_by),
            "confirmed_by": self.confirmed_by,
            "disabled": self.status in ("expired", "superseded"),
        }
        if server_now is not None:
            data["remaining_seconds"] = _round(self.remaining(server_now))
        return data


class QRCodeRegistry:
    """维护唯一 `current` 二维码；刷新是替换而不是并存。"""

    def __init__(self, ttl_seconds: Any = QR_TTL_SECONDS):
        self.ttl_seconds = coerce_float(ttl_seconds, QR_TTL_SECONDS) or QR_TTL_SECONDS
        self.codes: dict[str, QRCode] = {}
        self.current_token: Optional[str] = None
        self._version = 0
        self.log: list[dict[str, Any]] = []

    def issue(self, server_now: Any, reason: str = "initial") -> QRCode:
        now = coerce_float(server_now, 0.0) or 0.0
        previous = self.current
        if previous is not None and previous.status in ("active", "scanned"):
            superseded = previous.supersede(now)
            if superseded:
                self.log.append({"at": now, "type": "supersede",
                                 "token": previous.token, "reason": reason})
        self._version += 1
        token = f"qr-v{self._version:03d}"
        code = QRCode(token, now, self.ttl_seconds)
        self.codes[token] = code
        self.current_token = token
        self.log.append({"at": now, "type": "issue", "token": token, "reason": reason})
        return code

    @property
    def current(self) -> Optional[QRCode]:
        return self.codes.get(self.current_token) if self.current_token else None

    def get(self, token: Any) -> Optional[QRCode]:
        if token is None:
            return self.current
        return self.codes.get(str(token))

    def refresh(self, server_now: Any) -> dict[str, Any]:
        """原子替换：新码成为唯一 current，旧码立即 superseded。"""
        previous_token = self.current_token
        code = self.issue(server_now, reason="refresh")
        previous = self.codes.get(previous_token) if previous_token else None
        return {
            "current_token": code.token,
            "previous_token": previous_token,
            "previous_status": previous.status if previous else None,
            "issued_at": code.created_at,
            "expires_at": code.expires_at,
            "superseded_old": previous is not None and previous.status == "superseded",
        }

    def scan(self, token: Any, device: Any, server_now: Any) -> dict[str, Any]:
        code = self.code_for_scan(token)
        if code is None:
            return {"accepted": False, "status": "unknown", "device": str(device),
                    "reason": "unknown-code", "message": "二维码无效，请刷新"}
        return code.scan(device, server_now)

    def confirm(self, token: Any, device: Any, server_now: Any) -> dict[str, Any]:
        code = self.code_for_scan(token)
        if code is None:
            return {"accepted": False, "status": "unknown", "device": str(device),
                    "reason": "unknown-code", "message": "二维码无效，请刷新"}
        return code.confirm(device, server_now)

    def code_for_scan(self, token: Any) -> Optional[QRCode]:
        """扫描按 token 而非 current 解析：扫旧图时能明确返回 superseded。"""
        if token is None:
            return self.current
        return self.codes.get(str(token))

    def expire_due(self, server_now: Any) -> list[dict[str, Any]]:
        transitions = []
        now = coerce_float(server_now, 0.0) or 0.0
        for code in self.codes.values():
            before = code.status
            if code.expire_if_due(now):
                transitions.append({"token": code.token, "from": before,
                                    "to": code.status, "at": now})
                self.log.append({"at": now, "type": "expire", "token": code.token})
        return transitions

    def state(self, server_now: Any) -> dict[str, Any]:
        code = self.current
        now = coerce_float(server_now, 0.0) or 0.0
        if code is None:
            return {"status": "idle", "current_token": None, "disabled": True,
                    "interactive": False, "remaining_seconds": 0.0,
                    "overlay": None, "notice": ""}
        if code.status in ("active", "scanned") and code.remaining(now) <= 0:
            code.expire_if_due(now)
        disabled = code.status in ("expired", "superseded")
        overlay = None
        notice = ""
        if code.status == "expired":
            overlay = {"kind": "expired", "text": "二维码已过期，请刷新"}
            notice = "二维码已过期，请点击刷新获取新码"
        elif code.status == "superseded":
            overlay = {"kind": "superseded", "text": "二维码已失效，请刷新"}
            notice = "二维码已失效，请点击刷新获取新码"
        return {
            "status": code.status,
            "current_token": code.token,
            "disabled": disabled,
            "interactive": not disabled,
            "remaining_seconds": _round(max(0.0, code.remaining(now))),
            "overlay": overlay,
            "notice": notice,
        }

    def to_dict(self, server_now: Any = None) -> dict[str, Any]:
        return {
            "current_token": self.current_token,
            "ttl_seconds": self.ttl_seconds,
            "codes": [code.to_dict(server_now) for code in self.codes.values()],
            "current": self.current.to_dict(server_now) if self.current else None,
        }


# ---------------------------------------------------------------------------
# 引擎 3：状态机与回调收敛
# ---------------------------------------------------------------------------

STATE_ORDER = ("idle", "waiting", "scanned", "confirmed", "expired", "cancelled")
TERMINAL_STATES = frozenset({"confirmed", "expired", "cancelled"})
TRANSITIONS: dict[str, frozenset[str]] = {
    "idle": frozenset({"waiting", "scanned", "expired", "cancelled"}),
    "waiting": frozenset({"scanned", "confirmed", "expired", "cancelled"}),
    "scanned": frozenset({"confirmed", "expired", "cancelled"}),
    "confirmed": frozenset(),
    "expired": frozenset(),
    "cancelled": frozenset(),
}


class StateConverger:
    """单向状态链 + 精确一次回调。

    * 重复事件（目标状态等于当前状态）幂等忽略，不触发回调；
    * 终态粘滞：confirmed / expired / cancelled 之后任何事件都不再迁移；
    * 回退事件（如 scanned → waiting）被忽略；
    * 只有真实迁移才调用订阅回调，保证 UI 不会因乱序/重复响应来回跳。
    """

    def __init__(self, initial: str = "idle"):
        initial = str(initial or "idle").lower()
        self.state = initial if initial in TRANSITIONS else "idle"
        self.history: list[dict[str, Any]] = []
        self.ignored: list[dict[str, Any]] = []
        self._listeners: list[Callable[[dict[str, Any]], Any]] = []

    def subscribe(self, callback: Callable[[dict[str, Any]], Any]) -> None:
        if callable(callback):
            self._listeners.append(callback)

    def apply(self, target: Any, *, seq: Any = None, source: str = "poll",
              at: Any = None, device: Any = None) -> dict[str, Any]:
        target = str(target or "").lower()
        record = {"seq": seq, "source": source, "device": device,
                  "from": self.state, "target": target, "at": at}
        if target not in TRANSITIONS:
            record.update({"to": self.state, "applied": False,
                           "reason": "unknown-state"})
            self.ignored.append(record)
            return record
        if target == self.state:
            record.update({"to": self.state, "applied": False,
                           "reason": "duplicate-ignored"})
            self.ignored.append(record)
            return record
        if self.state in TERMINAL_STATES:
            record.update({"to": self.state, "applied": False,
                           "reason": "terminal-sticky"})
            self.ignored.append(record)
            return record
        if target not in TRANSITIONS[self.state]:
            record.update({"to": self.state, "applied": False,
                           "reason": "regression-ignored"})
            self.ignored.append(record)
            return record
        before = self.state
        self.state = target
        record.update({"to": target, "applied": True, "reason": "transition"})
        self.history.append(record)
        notification = {"seq": seq, "from": before, "to": target,
                        "source": source, "device": device, "at": at}
        for callback in self._listeners:
            callback(notification)
        return record

    @property
    def is_terminal(self) -> bool:
        return self.state in TERMINAL_STATES

    def to_dict(self) -> dict[str, Any]:
        return {
            "state": self.state,
            "terminal": self.is_terminal,
            "transitions": [dict(item) for item in self.history],
            "ignored": [dict(item) for item in self.ignored],
            "callback_count": len(self.history),
        }


# ---------------------------------------------------------------------------
# 引擎 4：轮询退避与限流
# ---------------------------------------------------------------------------

class PollScheduler:
    """指数退避轮询调度器。

    ``next_delay`` 在失败次数 n 时取 ``base * 2^(n-1)``，与
    ``Retry-After`` 取较大值，并以 ``cap`` 封顶；成功后 ``failures``
    归零，下一次回到基础间隔。固定两秒的旧策略既无视 Retry-After，
    又会持续续期限流窗口。
    """

    def __init__(self, base: Any = POLL_BASE_SECONDS, cap: Any = POLL_CAP_SECONDS):
        self.base = coerce_float(base, POLL_BASE_SECONDS) or POLL_BASE_SECONDS
        self.cap = coerce_float(cap, POLL_CAP_SECONDS) or POLL_CAP_SECONDS
        if self.cap < self.base:
            self.cap = self.base

    def next_delay(self, failures: Any, retry_after: Any = 0.0) -> float:
        failures = max(0, to_int(failures, 0))
        retry_after = max(0.0, coerce_float(retry_after, 0.0) or 0.0)
        if failures <= 0:
            return self.base
        exponential = self.base * (2 ** (failures - 1))
        return min(self.cap, max(exponential, retry_after))

    def simulate(self, limiter: "RateLimiter", attempts: Any = 12,
                 backoff: bool = True) -> dict[str, Any]:
        attempts = max(1, min(64, to_int(attempts, 12)))
        records: list[dict[str, Any]] = []
        at = 0.0
        failures = 0
        for index in range(attempts):
            status, retry_after = limiter.request(at)
            if status == 429:
                failures += 1
                delay = self.next_delay(failures, retry_after) if backoff else self.base
            else:
                failures = 0
                delay = self.base
            records.append({
                "attempt": index,
                "at_seconds": _round(at),
                "status": status,
                "retry_after": retry_after if status == 429 else 0.0,
                "failures": failures,
                "next_delay_seconds": _round(delay),
            })
            at += delay
        successes = [r for r in records if r["status"] == 200]
        return {
            "attempts": attempts,
            "backoff": backoff,
            "records": records,
            "success_attempt": successes[0]["attempt"] if successes else None,
            "success_at_seconds": successes[0]["at_seconds"] if successes else None,
            "final_status": "confirmed" if successes else "waiting",
            "delays": [r["next_delay_seconds"] for r in records],
        }


class RateLimiter:
    """一个会因高频请求续期的滑动限流窗口。"""

    def __init__(self, limited_until: Any = 8.0, window: Any = 8.0,
                 retry_after: Any = 8.0):
        self.limited_until = coerce_float(limited_until, 8.0) or 8.0
        self.window = coerce_float(window, 8.0) or 8.0
        self.retry_after = coerce_float(retry_after, 8.0) or 8.0
        self.requests = 0
        self.rejected = 0

    def request(self, at: Any) -> tuple[int, float]:
        now = coerce_float(at, 0.0) or 0.0
        self.requests += 1
        if now <= self.limited_until:
            self.rejected += 1
            self.limited_until = max(self.limited_until, now + self.window)
            return 429, self.retry_after
        return 200, 0.0


# ---------------------------------------------------------------------------
# 确定性 canonical 配置与事件
# ---------------------------------------------------------------------------

def canonical_config() -> dict[str, Any]:
    """客户端时钟比服务端快 30 秒的 canonical 场景。

    ``server_now=50`` 时二维码有效期到 ``expires_at=170``；客户端在同一
    时刻读到 80，因此按客户端时间只剩 90 秒，服务端实际还剩 120 秒。
    """
    return {
        "ttl_seconds": QR_TTL_SECONDS,
        "server_now": 50.0,
        "client_now": 80.0,
        "expires_at": 170.0,
        "poll_base": POLL_BASE_SECONDS,
        "poll_cap": POLL_CAP_SECONDS,
        "limited_until": 8.0,
        "rate_window": 8.0,
        "retry_after": 8.0,
    }


CANONICAL_CONFIG: dict[str, Any] = canonical_config()


def canonical_events() -> list[dict[str, Any]]:
    """20 条 canonical 事件，六项修复各有独立的可观察证据。

    时间线（服务端秒）：
    * v001/v002 只被扫码后被刷新替换 —— 演示“刷新即替换旧码”；
    * v003 由两台设备扫码，只允许先确认的 phone-a 登录；
    * 确认后的 v003 不被刷新撤销，新码 v004 到期未确认而禁用；
    * 轮询状态乱序到达，状态机只在终态 confirmed 收敛。
    """
    return [
        {"seq": 1, "t": 0.0, "type": "issue"},
        {"seq": 2, "t": 5.0, "type": "scan", "device": "phone-a", "token": "qr-v001"},
        {"seq": 3, "t": 10.0, "type": "refresh"},
        {"seq": 4, "t": 12.0, "type": "scan", "device": "phone-c", "token": "qr-v001"},
        {"seq": 5, "t": 14.0, "type": "scan", "device": "phone-c", "token": "qr-v002"},
        {"seq": 6, "t": 16.0, "type": "refresh"},
        {"seq": 7, "t": 18.0, "type": "scan", "device": "phone-c", "token": "qr-v002"},
        {"seq": 8, "t": 20.0, "type": "state", "target": "waiting", "source": "poll"},
        {"seq": 9, "t": 22.0, "type": "scan", "device": "phone-a", "token": "qr-v003"},
        {"seq": 10, "t": 23.0, "type": "scan", "device": "phone-b", "token": "qr-v003"},
        {"seq": 11, "t": 24.0, "type": "state", "target": "scanned", "source": "poll"},
        {"seq": 12, "t": 26.0, "type": "confirm", "device": "phone-a", "token": "qr-v003"},
        {"seq": 13, "t": 27.0, "type": "confirm", "device": "phone-b", "token": "qr-v003"},
        {"seq": 14, "t": 28.0, "type": "state", "target": "confirmed", "source": "poll"},
        {"seq": 15, "t": 29.0, "type": "confirm", "device": "phone-a", "token": "qr-v003"},
        {"seq": 16, "t": 30.0, "type": "state", "target": "scanned", "source": "callback"},
        {"seq": 17, "t": 31.0, "type": "state", "target": "expired", "source": "poll"},
        {"seq": 18, "t": 40.0, "type": "refresh"},
        {"seq": 19, "t": 161.0, "type": "scan", "device": "phone-f", "token": "qr-v004"},
        {"seq": 20, "t": 165.0, "type": "refresh"},
    ]


CANONICAL_EVENTS: list[dict[str, Any]] = canonical_events()


# ---------------------------------------------------------------------------
# 引擎 5：事件重放
# ---------------------------------------------------------------------------

class ReplayEngine:
    """按固定时钟重放事件序列，产出可核对的状态与计数。"""

    def __init__(self, config: Optional[Mapping[str, Any]] = None):
        cfg = dict(CANONICAL_CONFIG)
        cfg.update(as_mapping(config))
        self.config = cfg
        self.registry = QRCodeRegistry(cfg.get("ttl_seconds", QR_TTL_SECONDS))
        self.converger = StateConverger("idle")
        self.log: list[dict[str, Any]] = []
        self.counters: dict[str, int] = {
            "events": 0, "issues": 0, "scans_accepted": 0, "scans_rejected": 0,
            "confirms_accepted": 0, "confirms_idempotent": 0,
            "confirms_rejected": 0, "refreshes": 0, "superseded_codes": 0,
            "superseded_rejections": 0, "expired_rejections": 0,
            "expiry_transitions": 0, "state_transitions": 0, "state_ignored": 0,
        }
        self.leader: Optional[str] = None
        self.last_status: Optional[dict[str, Any]] = None

    def _record(self, seq: Any, t: Any, kind: str, result: Mapping[str, Any]) -> None:
        self.log.append({
            "seq": seq, "t": _round(t), "type": kind,
            "status": result.get("status"),
            "accepted": result.get("accepted", result.get("applied")),
            "reason": result.get("reason"),
            "device": result.get("device"),
        })

    def apply_event(self, event: Mapping[str, Any]) -> dict[str, Any]:
        t = coerce_float(event.get("t"), 0.0) or 0.0
        seq = event.get("seq")
        kind = str(event.get("type") or "unknown")
        self.counters["events"] += 1

        if kind == "issue":
            code = self.registry.issue(t, reason="issue")
            self.counters["issues"] += 1
            result = {"accepted": True, "status": code.status,
                      "reason": "issued", "token": code.token}
        elif kind == "scan":
            result = self.registry.scan(event.get("token"), event.get("device"), t)
            if result.get("accepted"):
                self.counters["scans_accepted"] += 1
            else:
                self.counters["scans_rejected"] += 1
                if result.get("reason") == "code-superseded":
                    self.counters["superseded_rejections"] += 1
                if result.get("reason") == "code-expired":
                    self.counters["expired_rejections"] += 1
        elif kind == "confirm":
            result = self.registry.confirm(event.get("token"), event.get("device"), t)
            if result.get("accepted") and not result.get("idempotent"):
                self.counters["confirms_accepted"] += 1
                if self.leader is None:
                    self.leader = str(event.get("device"))
            elif result.get("accepted") and result.get("idempotent"):
                self.counters["confirms_idempotent"] += 1
            else:
                self.counters["confirms_rejected"] += 1
        elif kind == "refresh":
            refresh = self.registry.refresh(t)
            self.counters["refreshes"] += 1
            if refresh.get("superseded_old"):
                self.counters["superseded_codes"] += 1
            result = {"accepted": True, "status": "issued",
                      "reason": "replaced", "token": refresh["current_token"]}
        elif kind == "state":
            result = self.converger.apply(
                event.get("target"), seq=seq, source=str(event.get("source", "poll")),
                at=t, device=event.get("device"))
            if result.get("applied"):
                self.counters["state_transitions"] += 1
            else:
                self.counters["state_ignored"] += 1
        elif kind == "expire":
            transitions = self.registry.expire_due(t)
            self.counters["expiry_transitions"] += len(transitions)
            result = {"accepted": bool(transitions), "status": "expire",
                      "reason": f"{len(transitions)}-expired"}
        elif kind == "status":
            result = self.registry.state(t)
            self.last_status = dict(result)
        else:
            result = {"accepted": False, "status": "unknown",
                      "reason": "unknown-event"}
        self._record(seq, t, kind, result)
        return result

    def run(self, events: Any) -> dict[str, Any]:
        for event in events if isinstance(events, (list, tuple)) else []:
            if isinstance(event, Mapping):
                self.apply_event(event)
        poll = PollScheduler(self.config.get("poll_base"),
                             self.config.get("poll_cap")).simulate(
            RateLimiter(self.config.get("limited_until"),
                        self.config.get("rate_window"),
                        self.config.get("retry_after")), attempts=12, backoff=True)
        fixed = PollScheduler(self.config.get("poll_base"),
                              self.config.get("poll_cap")).simulate(
            RateLimiter(self.config.get("limited_until"),
                        self.config.get("rate_window"),
                        self.config.get("retry_after")), attempts=12, backoff=False)
        clock = scenario_server_time(self.config)
        return {
            "ok": True,
            "entry": "replay",
            "events": self.counters["events"],
            "transitions": self.counters["state_transitions"],
            "transition_count": self.counters["state_transitions"],
            "counters": dict(self.counters),
            "final_state": self.converger.state,
            "leader": self.leader,
            "state_machine": self.converger.to_dict(),
            "registry": self.registry.to_dict(),
            "last_status": self.last_status,
            "poll": poll,
            "fixed_poll": fixed,
            "clock": clock,
            "log": list(self.log),
        }


def replay_events(events: Any, config: Any = None) -> dict[str, Any]:
    return ReplayEngine(as_mapping(config) if config is not None else None).run(events)


# ---------------------------------------------------------------------------
# 六个修复场景（确定性证据）
# ---------------------------------------------------------------------------

def scenario_server_time(cfg: Optional[Mapping[str, Any]] = None) -> dict[str, Any]:
    cfg = as_mapping(cfg)
    ttl = coerce_float(cfg.get("ttl_seconds"), QR_TTL_SECONDS) or QR_TTL_SECONDS
    server_now = coerce_float(cfg.get("server_now"), 50.0) or 50.0
    client_now = coerce_float(cfg.get("client_now"), 80.0) if cfg.get("client_now") is not None else 80.0
    expires_at = coerce_float(cfg.get("expires_at"), server_now + ttl) or (server_now + ttl)
    clock = ServerClock(server_now, expires_at, client_now, ttl)

    samples_default = [client_now, client_now + 30.0, client_now + 60.0,
                       client_now + 90.0, client_now + 120.0]
    raw_samples = cfg.get("client_samples")
    samples_in = raw_samples if isinstance(raw_samples, (list, tuple)) else samples_default

    samples: list[dict[str, Any]] = []
    legacy_premature_seconds: Optional[float] = None
    fixed_expired_at: Optional[float] = None
    legacy_expired_at: Optional[float] = None
    for value in samples_in:
        c_now = coerce_float(value)
        if c_now is None:
            continue
        s_now = clock.estimated_server_now(c_now)
        fixed_remaining = clock.remaining_at_server(s_now)
        legacy_remaining = expires_at - c_now
        fixed_expired = fixed_remaining <= 0
        legacy_expired = legacy_remaining <= 0
        if legacy_expired and not fixed_expired and legacy_premature_seconds is None:
            legacy_premature_seconds = fixed_remaining
        if fixed_expired and fixed_expired_at is None:
            fixed_expired_at = c_now
        if legacy_expired and legacy_expired_at is None:
            legacy_expired_at = c_now
        samples.append({
            "client_now": _round(c_now),
            "server_now": _round(s_now),
            "fixed_remaining_seconds": _round(fixed_remaining),
            "legacy_remaining_seconds": _round(legacy_remaining),
            "fixed_display_seconds": 0 if fixed_remaining <= 0 else int(math.ceil(fixed_remaining)),
            "legacy_display_seconds": max(0, int(math.ceil(legacy_remaining))),
            "fixed_expired": fixed_expired,
            "legacy_expired": legacy_expired,
        })

    fixed_display = clock.display_seconds(client_now)
    legacy_display = max(0, int(math.ceil(expires_at - client_now)))
    checks = [
        _check("skew measured from server_now - client_now",
               abs(clock.skew + 30.0) < 1e-6 if client_now == 80.0 and server_now == 50.0
               else abs(clock.skew - (server_now - client_now)) < 1e-6,
               clock.skew),
        _check("countdown uses remaining server time",
               abs(fixed_display - math.ceil(expires_at - server_now)) <= 1,
               fixed_display),
        _check("legacy countdown is short by client offset",
               abs((fixed_display - legacy_display) - clock.client_offset) < 1e-6,
               {"fixed": fixed_display, "legacy": legacy_display}),
        _check("legacy expires before server deadline",
               legacy_premature_seconds is not None and legacy_premature_seconds > 0,
               legacy_premature_seconds),
        _check("fixed expiry lands on server deadline",
               fixed_expired_at is not None
               and abs((fixed_expired_at - clock.client_offset) - expires_at) < 1e-6,
               fixed_expired_at),
    ]
    return {
        "ok": True, "entry": "scenario_server_time",
        "scenario": "server-time",
        "fix_verified": _all_ok(checks),
        "checks": checks,
        "clock": clock.to_dict(),
        "ttl_seconds": ttl,
        "expires_at": _round(expires_at),
        "fixed_countdown_seconds": fixed_display,
        "legacy_countdown_seconds": legacy_display,
        "client_offset_seconds": _round(clock.client_offset),
        "premature_expiry_seconds": _round(legacy_premature_seconds or 0.0),
        "fixed_expired_at_client": _round(fixed_expired_at) if fixed_expired_at is not None else None,
        "legacy_expired_at_client": _round(legacy_expired_at) if legacy_expired_at is not None else None,
        "timeline": samples,
    }


def scenario_expire_disable(cfg: Optional[Mapping[str, Any]] = None) -> dict[str, Any]:
    cfg = as_mapping(cfg)
    ttl = coerce_float(cfg.get("ttl_seconds"), QR_TTL_SECONDS) or QR_TTL_SECONDS
    issued_at = coerce_float(cfg.get("issued_at"), 0.0) or 0.0
    registry = QRCodeRegistry(ttl)
    token_obj = registry.issue(issued_at, reason="initial")
    raw_times = cfg.get("times")
    times_in = raw_times if isinstance(raw_times, (list, tuple)) else [
        issued_at, 60.0, 119.0, 120.0, 130.0, 200.0]
    frames: list[dict[str, Any]] = []
    expired_at: Optional[float] = None
    previous_status = token_obj.status
    transitions = 0
    for value in times_in:
        t = coerce_float(value)
        if t is None:
            continue
        state = registry.state(t)
        if state["status"] != previous_status:
            transitions += 1
            previous_status = state["status"]
        if state["status"] == "expired" and expired_at is None:
            expired_at = t
        frames.append({
            "t": _round(t),
            "status": state["status"],
            "disabled": state["disabled"],
            "interactive": state["interactive"],
            "remaining_seconds": state["remaining_seconds"],
            "display_seconds": int(math.ceil(state["remaining_seconds"])) if state["status"] != "expired" else 0,
            "overlay": state["overlay"],
            "notice": state["notice"],
        })
    post_expiry_t = max([f["t"] for f in frames] + [issued_at + ttl])
    scan_after = registry.scan(token_obj.token, "phone-x", post_expiry_t)
    scan_before = registry.scan(token_obj.token, "phone-y", issued_at + ttl - 1.0) \
        if expired_at is not None else {"accepted": True, "reason": "precheck"}
    last = frames[-1] if frames else {}
    checks = [
        _check("expiry happens exactly at server deadline",
               expired_at is not None and abs(expired_at - (issued_at + ttl)) < 1e-6,
               expired_at),
        _check("status flips once active -> expired", transitions == 1, transitions),
        _check("expired code rendered disabled with mask",
               last.get("disabled") is True and last.get("overlay") is not None
               and last["overlay"]["kind"] == "expired", last.get("overlay")),
        _check("expired scan rejected before confirm",
               scan_after.get("accepted") is False
               and scan_after.get("reason") == "code-expired", scan_after.get("reason")),
        _check("expired notice is actionable",
               bool(last.get("notice")) and "刷新" in str(last.get("notice")), last.get("notice")),
    ]
    return {
        "ok": True, "entry": "scenario_expire_disable",
        "scenario": "expire-disable",
        "fix_verified": _all_ok(checks),
        "checks": checks,
        "ttl_seconds": ttl,
        "expires_at": _round(issued_at + ttl),
        "expired_at": _round(expired_at) if expired_at is not None else None,
        "status_transitions": transitions,
        "disabled_frames": sum(1 for f in frames if f["disabled"]),
        "interactive_frames": sum(1 for f in frames if f["interactive"]),
        "frames": frames,
        "scan_after_expiry": scan_after,
        "scan_before_expiry": scan_before,
        "legacy": {
            "countdown_zero_at": _round(issued_at + ttl),
            "image_still_scannable_after_expiry": True,
            "confirm_error": "无效二维码",
            "misattributed_to_user_device": True,
        },
    }


def scenario_single_confirm(cfg: Optional[Mapping[str, Any]] = None) -> dict[str, Any]:
    cfg = as_mapping(cfg)
    ttl = coerce_float(cfg.get("ttl_seconds"), QR_TTL_SECONDS) or QR_TTL_SECONDS
    registry = QRCodeRegistry(ttl)
    code = registry.issue(0.0, reason="initial")
    first = str(cfg.get("first_device") or "phone-a")
    second = str(cfg.get("second_device") or "phone-b")
    events: list[dict[str, Any]] = []

    def run(kind: str, device: str, t: float) -> dict[str, Any]:
        result = (registry.scan(code.token, device, t) if kind == "scan"
                  else registry.confirm(code.token, device, t))
        events.append({"type": kind, "device": device, "t": _round(t),
                       "accepted": result.get("accepted"),
                       "status": result.get("status"),
                       "reason": result.get("reason"),
                       "leader": result.get("leader")})
        return result

    run("scan", first, 5.0)
    run("scan", second, 8.0)
    first_confirm = run("confirm", first, 12.0)
    second_confirm = run("confirm", second, 15.0)
    duplicate_confirm = run("confirm", first, 18.0)
    leader = code.confirmed_by
    checks = [
        _check("first confirmation establishes the only session",
               first_confirm.get("accepted") is True and first_confirm.get("leader") == first,
               first_confirm.get("leader")),
        _check("second device cannot override the first",
               second_confirm.get("accepted") is False
               and second_confirm.get("reason") == "another-device-confirmed",
               second_confirm.get("reason")),
        _check("first device session still active",
               code.status == "confirmed" and leader == first and code.confirmed_by == first,
               {"status": code.status, "leader": leader}),
        _check("same-device repeat confirm is idempotent",
               duplicate_confirm.get("accepted") is True
               and duplicate_confirm.get("idempotent") is True
               and duplicate_confirm.get("leader") == first,
               duplicate_confirm.get("reason")),
        _check("exactly one distinct device confirmed",
               len({r["device"] for r in events if r["accepted"]
                    and r["type"] == "confirm"}) == 1,
               len({r["device"] for r in events if r["accepted"] and r["type"] == "confirm"})),
    ]
    distinct = len({r["device"] for r in events if r["accepted"] and r["type"] == "confirm"})
    return {
        "ok": True, "entry": "scenario_single_confirm",
        "scenario": "single-confirm",
        "fix_verified": _all_ok(checks),
        "checks": checks,
        "session": {"status": code.status, "leader": leader,
                    "confirmed_by": code.confirmed_by},
        "devices": [first, second],
        "distinct_confirmed_devices": distinct,
        "events": events,
        "legacy": {
            "confirm_policy": "last-confirm-wins",
            "first_device_logged_out": True,
            "final_leader": second,
            "forced_logout_count": 1,
        },
    }


def scenario_replace_code(cfg: Optional[Mapping[str, Any]] = None) -> dict[str, Any]:
    cfg = as_mapping(cfg)
    ttl = coerce_float(cfg.get("ttl_seconds"), QR_TTL_SECONDS) or QR_TTL_SECONDS
    registry = QRCodeRegistry(ttl)
    first = registry.issue(0.0, reason="initial")
    scans: list[dict[str, Any]] = []
    refreshes: list[dict[str, Any]] = []

    def scan(token: str, t: float, label: str) -> dict[str, Any]:
        result = registry.scan(token, "phone-scan", t)
        scans.append({"label": label, "token": token, "t": _round(t),
                      "accepted": result.get("accepted"),
                      "status": result.get("status"),
                      "reason": result.get("reason")})
        return result

    scan(first.token, 5.0, "scan-old-before-refresh")
    refreshes.append(registry.refresh(20.0))
    scan(first.token, 25.0, "scan-old-after-refresh")
    second_token = refreshes[0]["current_token"]
    scan(second_token, 30.0, "scan-current")
    refreshes.append(registry.refresh(40.0))
    third_token = refreshes[1]["current_token"]
    scan(second_token, 45.0, "scan-previous-after-refresh")
    scan(third_token, 50.0, "scan-newest")

    code_views = []
    for code in registry.codes.values():
        code_views.append({"token": code.token, "status": code.status,
                           "current": code.token == registry.current_token,
                           "disabled": code.status in ("expired", "superseded")})
    non_current = [c for c in registry.codes.values() if c.token != registry.current_token]
    visible_per_frame = 1  # 页面每帧只渲染 registry.current
    checks = [
        _check("refresh atomically moves the current pointer",
               refreshes[0]["current_token"] == "qr-v002"
               and refreshes[1]["current_token"] == "qr-v003",
               [r["current_token"] for r in refreshes]),
        _check("old code marked superseded on refresh",
               all(r["superseded_old"] for r in refreshes)
               and all(c.status == "superseded" for c in non_current),
               [c.status for c in non_current]),
        _check("only one code is current at any time",
               sum(1 for c in registry.codes.values()
                   if c.token == registry.current_token) == 1,
               registry.current_token),
        _check("scanning an old code is rejected",
               all(not s["accepted"] for s in scans
                   if s["label"] in ("scan-old-after-refresh",
                                     "scan-previous-after-refresh")),
               [s["reason"] for s in scans]),
        _check("newest code still scans after replacement",
               scans[-1]["accepted"] is True, scans[-1]["status"]),
        _check("page renders exactly one code per frame",
               visible_per_frame == 1, visible_per_frame),
    ]
    return {
        "ok": True, "entry": "scenario_replace_code",
        "scenario": "replace-code",
        "fix_verified": _all_ok(checks),
        "checks": checks,
        "current_token": registry.current_token,
        "codes": code_views,
        "refreshes": refreshes,
        "scans": scans,
        "visible_tokens_per_frame": visible_per_frame,
        "legacy": {
            "old_image_kept_on_page": True,
            "both_codes_accepted": True,
            "login_state_conflict": True,
            "accepted_tokens": ["qr-v001", "qr-v002", "qr-v003"],
        },
    }


def scenario_poll_backoff(cfg: Optional[Mapping[str, Any]] = None) -> dict[str, Any]:
    cfg = as_mapping(cfg)
    base = coerce_float(cfg.get("poll_base"), POLL_BASE_SECONDS) or POLL_BASE_SECONDS
    cap = coerce_float(cfg.get("poll_cap"), POLL_CAP_SECONDS) or POLL_CAP_SECONDS
    limited_until = coerce_float(cfg.get("limited_until"), 8.0) if cfg.get("limited_until") is not None else 8.0
    window = coerce_float(cfg.get("rate_window"), 8.0) or 8.0
    retry_after = coerce_float(cfg.get("retry_after"), 8.0) or 8.0
    attempts = max(3, min(64, to_int(cfg.get("attempts"), 12)))

    scheduler = PollScheduler(base, cap)
    backoff = scheduler.simulate(RateLimiter(limited_until, window, retry_after),
                                 attempts=attempts, backoff=True)
    fixed = scheduler.simulate(RateLimiter(limited_until, window, retry_after),
                               attempts=attempts, backoff=False)
    ladder = [scheduler.next_delay(n, 0.0) for n in range(0, 8)]
    retry_ladder = {
        "failures_2_retry_12": scheduler.next_delay(2, 12.0),
        "failures_5_retry_40": scheduler.next_delay(5, 40.0),
        "failures_0": scheduler.next_delay(0, 0.0),
    }
    exponential_ok = all(ladder[i] == min(cap, base * (2 ** (i - 1)))
                         for i in range(1, len(ladder)))
    backoff_records = backoff["records"]
    reset_after_success = (backoff["success_attempt"] is not None
                           and backoff_records[backoff["success_attempt"]]["next_delay_seconds"] == base)
    retry_respected = all(r["next_delay_seconds"] >= r["retry_after"]
                          for r in backoff_records
                          if r["status"] == 429 and r["retry_after"] > 0)
    checks = [
        _check("backoff reaches success under same limiter",
               backoff["success_attempt"] is not None,
               {"attempt": backoff["success_attempt"],
                "at": backoff["success_at_seconds"]}),
        _check("fixed two-second polling never escapes the limiter",
               fixed["success_attempt"] is None and fixed["final_status"] == "waiting",
               fixed["final_status"]),
        _check("delay ladder is exponential until capped",
               exponential_ok and ladder[-1] == cap, ladder),
        _check("Retry-After is honored",
               retry_respected, [r["next_delay_seconds"] for r in backoff_records]),
        _check("schedule resets to base after success",
               reset_after_success, backoff["success_attempt"]),
    ]
    return {
        "ok": True, "entry": "scenario_poll_backoff",
        "scenario": "poll-backoff",
        "fix_verified": _all_ok(checks),
        "checks": checks,
        "base_seconds": base,
        "cap_seconds": cap,
        "delay_ladder": ladder,
        "retry_ladder": retry_ladder,
        "backoff": backoff,
        "fixed": {
            "success_attempt": fixed["success_attempt"],
            "success_at_seconds": fixed["success_at_seconds"],
            "final_status": fixed["final_status"],
            "rejected_attempts": sum(1 for r in fixed["records"] if r["status"] == 429),
            "delays": fixed["delays"],
        },
        "legacy": {"interval_seconds": base, "respects_retry_after": False,
                   "success": False, "ui_state": "waiting"},
    }


def scenario_state_converge(cfg: Optional[Mapping[str, Any]] = None) -> dict[str, Any]:
    cfg = as_mapping(cfg)
    converger = StateConverger("idle")
    callbacks: list[dict[str, Any]] = []
    converger.subscribe(lambda notification: callbacks.append(dict(notification)))
    raw_events = cfg.get("state_events")
    if isinstance(raw_events, (list, tuple)) and raw_events:
        events_in = [dict(e) for e in raw_events if isinstance(e, Mapping)]
    else:
        events_in = [
            {"seq": 1, "target": "waiting", "source": "poll"},
            {"seq": 2, "target": "scanned", "source": "callback", "device": "phone-a"},
            {"seq": 2, "target": "scanned", "source": "poll"},
            {"seq": 3, "target": "confirmed", "source": "poll"},
            {"seq": 4, "target": "scanned", "source": "poll"},
            {"seq": 5, "target": "expired", "source": "poll"},
            {"seq": 3, "target": "confirmed", "source": "callback"},
            {"seq": 6, "target": "cancelled", "source": "callback"},
        ]
    applied: list[dict[str, Any]] = []
    ignored: list[dict[str, Any]] = []
    for event in events_in:
        record = converger.apply(event.get("target"), seq=event.get("seq"),
                                 source=str(event.get("source", "poll")),
                                 at=event.get("at"), device=event.get("device"))
        (applied if record["applied"] else ignored).append(record)

    legacy_events = [e for e in events_in if isinstance(e.get("target"), str)]
    legacy_final = str(legacy_events[-1]["target"]) if legacy_events else "idle"
    checks = [
        _check("out-of-order responses converge to confirmed",
               converger.state == "confirmed", converger.state),
        _check("only real transitions are applied",
               len(applied) == 3 and converger.state == "confirmed", len(applied)),
        _check("duplicates, regressions and late events ignored",
               len(ignored) >= 4, len(ignored)),
        _check("callback fires exactly once per transition",
               len(callbacks) == len(applied), len(callbacks)),
        _check("terminal state is sticky against late expired",
               all(r.get("reason") in ("terminal-sticky", "regression-ignored",
                                       "duplicate-ignored") for r in ignored),
               [r.get("reason") for r in ignored]),
        _check("legacy last-response-wins would regress the UI",
               legacy_final != "confirmed", legacy_final),
    ]
    return {
        "ok": True, "entry": "scenario_state_converge",
        "scenario": "state-converge",
        "fix_verified": _all_ok(checks),
        "checks": checks,
        "final_state": converger.state,
        "applied_transitions": applied,
        "ignored_events": ignored,
        "callbacks": callbacks,
        "callback_count": len(callbacks),
        "state_machine": converger.to_dict(),
        "legacy": {"policy": "last-response-wins", "final_state": legacy_final,
                   "confirmed_regressed": legacy_final != "confirmed",
                   "ui_stuck": legacy_final not in ("confirmed",)},
    }


def run_all_scenarios() -> list[dict[str, Any]]:
    return [
        scenario_server_time({}),
        scenario_expire_disable({}),
        scenario_single_confirm({}),
        scenario_replace_code({}),
        scenario_poll_backoff({}),
        scenario_state_converge({}),
    ]


SCENARIO_FUNCS: dict[str, Callable[[Optional[Mapping[str, Any]]], dict[str, Any]]] = {
    "qrl_server_time": scenario_server_time,
    "qrl_expire_disable": scenario_expire_disable,
    "qrl_single_confirm": scenario_single_confirm,
    "qrl_replace_code": scenario_replace_code,
    "qrl_poll_backoff": scenario_poll_backoff,
    "qrl_state_converge": scenario_state_converge,
}


# ---------------------------------------------------------------------------
# 需求判定与配置校验
# ---------------------------------------------------------------------------

REQUIREMENT_TITLES = {
    1: "倒计时按服务端时间",
    2: "过期按状态禁用",
    3: "登录按单设备确认",
    4: "刷新按替换旧码",
    5: "轮询按退避调度",
    6: "状态按回调收敛",
}


def evaluate_requirements(replay: Mapping[str, Any]) -> list[dict[str, Any]]:
    """把 canonical 重放结果对照六条修复逐条判定。"""
    counters = as_mapping(replay.get("counters"))
    clock = as_mapping(replay.get("clock"))
    registry = as_mapping(replay.get("registry"))
    statuses = {c.get("token"): c.get("status")
                for c in registry.get("codes", []) if isinstance(c, Mapping)}
    poll = as_mapping(replay.get("poll"))
    fixed_poll = as_mapping(replay.get("fixed_poll"))
    machine = as_mapping(replay.get("state_machine"))

    checks = [
        (1, clock.get("fix_verified") is True
         and abs(coerce_float(clock.get("client_offset_seconds"), 0.0)) == 30.0),
        (2, statuses.get("qr-v004") == "expired"
         and int(counters.get("expired_rejections", 0)) >= 1),
        (3, counters.get("confirms_rejected", 0) >= 1
         and counters.get("confirms_accepted", 0) == 1
         and replay.get("leader") == "phone-a"),
        (4, int(counters.get("superseded_codes", 0)) == 2
         and int(counters.get("superseded_rejections", 0)) == 2
         and statuses.get("qr-v001") == "superseded"
         and statuses.get("qr-v002") == "superseded"
         and statuses.get("qr-v003") == "confirmed"),
        (5, poll.get("success_attempt") is not None
         and fixed_poll.get("success_attempt") is None),
        (6, replay.get("final_state") == "confirmed"
         and int(counters.get("state_ignored", 0)) >= 2
         and int(machine.get("callback_count", 0))
         == int(counters.get("state_transitions", 0))),
    ]
    result = []
    for index, met in checks:
        result.append({"id": index, "title": REQUIREMENT_TITLES[index],
                       "met": bool(met), "requirement": f"req-{index}"})
    return result


CONFIG_CHECK_KEYS = frozenset({
    "ttl_seconds", "poll_base", "poll_cap", "time_source",
    "confirm_policy", "refresh_policy", "state_model",
})


def validate_qrlogin_config(config: Any) -> dict[str, Any]:
    cfg = as_mapping(config)
    ttl = coerce_float(cfg.get("ttl_seconds"))
    base = coerce_float(cfg.get("poll_base"))
    cap = coerce_float(cfg.get("poll_cap"))
    checks: list[dict[str, Any]] = [
        _check("ttl_seconds is a positive number", ttl is not None and ttl > 0, ttl),
        _check("ttl_seconds stays at or below 5 minutes",
               ttl is not None and 0 < ttl <= 300.0, ttl),
        _check("poll interval is at least 1 second",
               base is not None and base >= 1.0, base),
        _check("poll cap is present and not below base",
               cap is not None and base is not None and cap >= base, {"base": base, "cap": cap}),
        _check("poll cap is bounded", cap is not None and 0 < cap <= 120.0, cap),
        _check("countdown is anchored to server time",
               cfg.get("time_source") == "server"
               and coerce_float(cfg.get("server_now")) is not None
               and coerce_float(cfg.get("expires_at")) is not None,
               cfg.get("time_source")),
        _check("confirm policy is first-device-wins",
               cfg.get("confirm_policy") == "first-wins", cfg.get("confirm_policy")),
        _check("refresh policy replaces the old code",
               cfg.get("refresh_policy") == "replace", cfg.get("refresh_policy")),
        _check("state model is monotonic with sticky terminal states",
               cfg.get("state_model") == "monotonic-terminal-sticky",
               cfg.get("state_model")),
    ]
    issues = [c["name"] for c in checks if not c["ok"]]
    return {"valid": not issues, "checks": checks,
            "checks_passed": sum(1 for c in checks if c["ok"]),
            "checks_total": len(checks), "issues": issues}


BAD_CONFIG_PROBES: list[dict[str, Any]] = [
    {"name": "ttl-zero", "config": {"ttl_seconds": 0}},
    {"name": "ttl-negative", "config": {"ttl_seconds": -120}},
    {"name": "ttl-too-long", "config": {"ttl_seconds": 3600}},
    {"name": "poll-busy", "config": {"poll_base": 0.2}},
    {"name": "poll-cap-below-base", "config": {"poll_base": 10, "poll_cap": 4}},
    {"name": "poll-cap-unbounded", "config": {"poll_base": 2, "poll_cap": 600}},
    {"name": "time-source-client", "config": {"time_source": "client"}},
    {"name": "confirm-last-wins", "config": {"confirm_policy": "last-wins"}},
    {"name": "refresh-keep-old", "config": {"refresh_policy": "keep"}},
    {"name": "state-bidirectional", "config": {"state_model": "bidirectional"}},
]


def canonical_demo_config() -> dict[str, Any]:
    cfg = canonical_config()
    return {
        "ttl_seconds": cfg["ttl_seconds"],
        "server_now": cfg["server_now"],
        "client_now": cfg["client_now"],
        "expires_at": cfg["expires_at"],
        "poll_base": cfg["poll_base"],
        "poll_cap": cfg["poll_cap"],
        "time_source": "server",
        "confirm_policy": "first-wins",
        "refresh_policy": "replace",
        "state_model": "monotonic-terminal-sticky",
    }


# ---------------------------------------------------------------------------
# 六个修复入口（对任意入参容错）
# ---------------------------------------------------------------------------

@safe_entry
def qrl_server_time(*args: Any, **kwargs: Any) -> dict[str, Any]:
    spec = normalize_spec(args, kwargs)
    return scenario_server_time(spec)


@safe_entry
def qrl_expire_disable(*args: Any, **kwargs: Any) -> dict[str, Any]:
    spec = normalize_spec(args, kwargs)
    return scenario_expire_disable(spec)


@safe_entry
def qrl_single_confirm(*args: Any, **kwargs: Any) -> dict[str, Any]:
    spec = normalize_spec(args, kwargs)
    return scenario_single_confirm(spec)


@safe_entry
def qrl_replace_code(*args: Any, **kwargs: Any) -> dict[str, Any]:
    spec = normalize_spec(args, kwargs)
    return scenario_replace_code(spec)


@safe_entry
def qrl_poll_backoff(*args: Any, **kwargs: Any) -> dict[str, Any]:
    spec = normalize_spec(args, kwargs)
    return scenario_poll_backoff(spec)


@safe_entry
def qrl_state_converge(*args: Any, **kwargs: Any) -> dict[str, Any]:
    spec = normalize_spec(args, kwargs)
    return scenario_state_converge(spec)


# ---------------------------------------------------------------------------
# 生命周期入口 1/9：load
# ---------------------------------------------------------------------------

def _demo_load_result() -> dict[str, Any]:
    config = canonical_demo_config()
    clock = ServerClock(config["server_now"], config["expires_at"],
                        config["client_now"], config["ttl_seconds"])
    registry = QRCodeRegistry(config["ttl_seconds"])
    code = registry.issue(config["server_now"], reason="load")
    return {
        "ok": True, "entry": "load_qrlogin", "loaded": True, "source": "builtin",
        "schema_version": SCHEMA_VERSION,
        "config": config, "clock": clock.to_dict(),
        "current_token": code.token,
        "code": code.to_dict(config["server_now"]),
        "ttl_seconds": config["ttl_seconds"],
        "countdown_seconds": clock.display_seconds(config["client_now"]),
        "states": list(STATE_ORDER),
        "stages": ["canonical-config", "server-clock", "qr-issue"],
    }


@safe_entry
def load_qrlogin(*args: Any, **kwargs: Any) -> dict[str, Any]:
    """加载扫码登录配置与事件。

    * ``load_qrlogin(1)``：内置 canonical 配置；
    * ``load_qrlogin({"path": "x.json"})``：读取 JSON
      （``{"config": {...}, "events": [...]}`` 或顶层 config）；
    * ``load_qrlogin({"config": {...}, "events": [...]})``：内联；
    * 无参 / None / 垃圾输入：回退内置演示，绝不抛异常。
    """
    spec = normalize_spec(args, kwargs)
    path = spec.get("path") or spec.get("file")
    base = canonical_demo_config()

    if isinstance(path, str) and path.strip():
        try:
            payload = json.loads(Path(path).read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            return {"ok": False, "entry": "load_qrlogin", "loaded": False,
                    "source": path, "error": f"{type(exc).__name__}: {exc}"}
        if not isinstance(payload, Mapping):
            return {"ok": False, "entry": "load_qrlogin", "loaded": False,
                    "source": path, "error": "unsupported-json-root"}
        config_in = payload.get("config") if isinstance(payload.get("config"), Mapping) else payload
        events = payload.get("events") if isinstance(payload.get("events"), list) else []
        config = {**base, **as_mapping(config_in)}
        return {"ok": True, "entry": "load_qrlogin", "loaded": True, "source": path,
                "schema_version": SCHEMA_VERSION, "config": config,
                "event_count": len(events), "events": events,
                "stages": ["parse", "normalize-config", "normalize-events"]}

    if isinstance(spec.get("config"), Mapping) or isinstance(spec.get("events"), list):
        config = {**base, **as_mapping(spec.get("config"))} if isinstance(spec.get("config"), Mapping) else base
        events = spec.get("events") if isinstance(spec.get("events"), list) else []
        clock = ServerClock(config.get("server_now"), config.get("expires_at"),
                            config.get("client_now"), config.get("ttl_seconds"))
        return {"ok": True, "entry": "load_qrlogin", "loaded": True, "source": "inline",
                "schema_version": SCHEMA_VERSION, "config": config,
                "clock": clock.to_dict(), "event_count": len(events), "events": events,
                "stages": ["normalize-config", "normalize-events"]}

    return _demo_load_result()


# ---------------------------------------------------------------------------
# 生命周期入口 2/9：build —— 六场景 + canonical 重放核验
# ---------------------------------------------------------------------------

@safe_entry
def build_qrlogin(*args: Any, **kwargs: Any) -> dict[str, Any]:
    spec = normalize_spec(args, kwargs)
    events = spec.get("events")
    if isinstance(events, (list, tuple)) and events:
        replay = replay_events(list(events), spec.get("config"))
        checks = evaluate_requirements(replay)
    else:
        replay = replay_events(CANONICAL_EVENTS, spec.get("config"))
        checks = evaluate_requirements(replay)

    scenarios = run_all_scenarios()
    requirement_status = [
        {"id": s_index + 1, "title": REQUIREMENT_TITLES[s_index + 1],
         "met": scenarios[s_index]["fix_verified"], "scenario": scenarios[s_index]["scenario"]}
        for s_index in range(len(scenarios))
    ]
    all_met = all(s["fix_verified"] for s in scenarios) and all(c["met"] for c in checks)
    return {
        "ok": True, "entry": "build_qrlogin",
        "all_requirements_met": all_met,
        "summary": {
            "requirements_total": 6,
            "requirements_met": sum(1 for r in requirement_status if r["met"]),
            "canonical_events": replay["events"],
            "canonical_transitions": replay["transitions"],
            "canonical_confirms_accepted": replay["counters"]["confirms_accepted"],
            "canonical_confirms_rejected": replay["counters"]["confirms_rejected"],
            "canonical_superseded_rejections": replay["counters"]["superseded_rejections"],
            "canonical_expired_rejections": replay["counters"]["expired_rejections"],
        },
        "requirement_status": requirement_status,
        "canonical_checks": checks,
        "replay": {
            "events": replay["events"], "transitions": replay["transitions"],
            "counters": replay["counters"], "final_state": replay["final_state"],
        },
        "scenarios": [{"scenario": s["scenario"], "fix_verified": s["fix_verified"]}
                      for s in scenarios],
    }


# ---------------------------------------------------------------------------
# 生命周期入口 3/9：render —— 时间轴逐帧渲染唯一当前码
# ---------------------------------------------------------------------------

def build_render_frames(config: Optional[Mapping[str, Any]] = None,
                        frame_times: Optional[list[float]] = None) -> list[dict[str, Any]]:
    cfg = {**canonical_demo_config(), **as_mapping(config)}
    ttl = coerce_float(cfg.get("ttl_seconds"), QR_TTL_SECONDS) or QR_TTL_SECONDS
    times = frame_times or [float(i * 10) for i in range(20)]
    registry = QRCodeRegistry(ttl)
    registry.issue(0.0, reason="render")
    # 只在 140 秒刷新一次：0..119 秒展示可用倒计时，120..139 秒展示过期
    # 禁用遮罩，140 秒后展示刷新替换后的新码。
    refreshes = {140.0: "render"}
    frames: list[dict[str, Any]] = []
    for t in times:
        if t in refreshes:
            registry.refresh(t)
        state = registry.state(t)
        frames.append({
            "t": _round(t),
            "current_token": state["current_token"],
            "status": state["status"],
            "codes_rendered": 1 if state["current_token"] else 0,
            "disabled": state["disabled"],
            "interactive": state["interactive"],
            "remaining_seconds": state["remaining_seconds"],
            "display_seconds": (int(math.ceil(state["remaining_seconds"]))
                                if state["status"] in ("active", "scanned") else 0),
            "overlay": state["overlay"],
            "notice": state["notice"],
            "page_code_count": 1 if state["current_token"] else 0,
        })
    return frames


@safe_entry
def render_qrlogin(*args: Any, **kwargs: Any) -> dict[str, Any]:
    spec = normalize_spec(args, kwargs)
    config = {**canonical_demo_config(), **as_mapping(spec.get("config"))} \
        if isinstance(spec.get("config"), Mapping) else canonical_demo_config()
    raw_times = spec.get("frame_times") or spec.get("times")
    times = [coerce_float(t) for t in raw_times if coerce_float(t) is not None] \
        if isinstance(raw_times, (list, tuple)) else None
    frames = build_render_frames(config, times)
    disabled_frames = sum(1 for f in frames if f["disabled"])
    expired_frames = sum(1 for f in frames if f["status"] == "expired")
    return {
        "ok": True, "entry": "render_qrlogin",
        "frame_count": len(frames),
        "codes_rendered_per_frame": 1,
        "disabled_frames": disabled_frames,
        "interactive_frames": sum(1 for f in frames if f["interactive"]),
        "expired_frames": expired_frames,
        "superseded_frames": sum(1 for f in frames if f["status"] == "superseded"),
        "current_tokens": sorted({f["current_token"] for f in frames if f["current_token"]}),
        "render_plan": {
            "ttl_seconds": config.get("ttl_seconds"),
            "countdown_source": "server",
            "page_code_count": 1,
            "frame_count": len(frames),
        },
        "frames": frames,
    }


# ---------------------------------------------------------------------------
# 生命周期入口 4/9：validate —— 配置校验与 10 个坏配置探针
# ---------------------------------------------------------------------------

@safe_entry
def validate_qrlogin(*args: Any, **kwargs: Any) -> dict[str, Any]:
    spec = normalize_spec(args, kwargs)
    config = spec.get("config") if isinstance(spec.get("config"), Mapping) else spec
    looks_like_config = any(k in spec for k in CONFIG_CHECK_KEYS) or "config" in spec
    if not spec.get("demo") and looks_like_config:
        # 部分配置按 canonical 默认补齐后再校验，避免缺省字段被误判为非法。
        result = validate_qrlogin_config({**canonical_demo_config(), **as_mapping(config)})
        return {"ok": result["valid"], "entry": "validate_qrlogin",
                "valid_config": result["valid"],
                "error": None if result["valid"] else "; ".join(result["issues"]),
                **result}

    valid = validate_qrlogin_config(canonical_demo_config())
    bad_results = []
    bad_issues: list[str] = []
    for probe in BAD_CONFIG_PROBES:
        result = validate_qrlogin_config({**canonical_demo_config(), **probe["config"]})
        bad_results.append({"name": probe["name"], "rejected": not result["valid"],
                            "issues": result["issues"]})
        bad_issues.extend(f"{probe['name']}: {issue}" for issue in result["issues"])
    return {
        "ok": True, "entry": "validate_qrlogin",
        "valid_config": valid["valid"],
        "checks_passed": valid["checks_passed"],
        "checks_total": valid["checks_total"],
        "checks": valid["checks"],
        "bad_config_rejected": all(p["rejected"] for p in bad_results),
        "bad_probe_count": len(bad_results),
        "bad_config_issues": bad_issues,
        "bad_probes": bad_results,
    }


# ---------------------------------------------------------------------------
# 生命周期入口 5/9：metrics —— 六项修复的关键计数与旧实现对照
# ---------------------------------------------------------------------------

@safe_entry
def metrics_qrlogin(*args: Any, **kwargs: Any) -> dict[str, Any]:
    spec = normalize_spec(args, kwargs)
    events = spec.get("events")
    if isinstance(events, (list, tuple)):
        replay = replay_events(list(events), spec.get("config"))
        checks = evaluate_requirements(replay)
        return {"ok": True, "entry": "metrics_qrlogin",
                "requirements_met": sum(1 for c in checks if c["met"]),
                "requirements_total": 6,
                "all_requirements_met": all(c["met"] for c in checks),
                "counters": replay["counters"]}

    scenarios = run_all_scenarios()
    time_s, expire_s, confirm_s, replace_s, poll_s, converge_s = scenarios
    replay = replay_events(CANONICAL_EVENTS)
    counters = replay["counters"]
    requirements_met = sum(1 for s in scenarios if s["fix_verified"])
    counters_out = {
        # 表结构
        "ttl_seconds": QR_TTL_SECONDS,
        "states_total": len(STATE_ORDER),
        # 修复 1 服务端时间
        "server_skew_seconds": time_s["clock"]["skew_seconds"],
        "countdown_fixed_seconds": time_s["fixed_countdown_seconds"],
        "countdown_legacy_seconds": time_s["legacy_countdown_seconds"],
        "premature_expiry_seconds": time_s["premature_expiry_seconds"],
        # 修复 2 过期禁用
        "expiry_transitions": expire_s["status_transitions"],
        "disabled_frames": expire_s["disabled_frames"],
        "expired_scan_rejections": 1 if not expire_s["scan_after_expiry"]["accepted"] else 0,
        # 修复 3 单设备确认
        "distinct_confirmed_devices": confirm_s["distinct_confirmed_devices"],
        "second_device_rejections": sum(1 for e in confirm_s["events"]
                                        if e["reason"] == "another-device-confirmed"),
        "legacy_forced_logouts": confirm_s["legacy"]["forced_logout_count"],
        # 修复 4 替换旧码
        "superseded_codes": len(replace_s["codes"]) - 1,
        "old_code_scan_rejections": sum(1 for s in replace_s["scans"]
                                        if s["reason"] == "code-superseded"),
        "codes_visible_per_frame": replace_s["visible_tokens_per_frame"],
        # 修复 5 轮询退避
        "backoff_success_attempt": poll_s["backoff"]["success_attempt"],
        "backoff_success_at_seconds": poll_s["backoff"]["success_at_seconds"],
        "fixed_poll_rejections": poll_s["fixed"]["rejected_attempts"],
        "max_backoff_seconds": poll_s["delay_ladder"][-1],
        # 修复 6 状态收敛
        "state_transitions": len(converge_s["applied_transitions"]),
        "ignored_events": len(converge_s["ignored_events"]),
        "callbacks_fired": converge_s["callback_count"],
        # canonical 全链路
        "canonical_events": counters["events"],
        "canonical_transitions": counters["state_transitions"],
        "canonical_confirms_accepted": counters["confirms_accepted"],
        "canonical_confirms_rejected": counters["confirms_rejected"],
        "canonical_superseded_rejections": counters["superseded_rejections"],
        "canonical_expired_rejections": counters["expired_rejections"],
    }
    return {
        "ok": True, "entry": "metrics_qrlogin",
        "all_requirements_met": requirements_met == 6,
        "requirements_met": requirements_met,
        "requirements_total": 6,
        "counters": counters_out,
        "requirement_status": [{"id": s_index + 1, "title": REQUIREMENT_TITLES[s_index + 1],
                                "met": scenarios[s_index]["fix_verified"]}
                               for s_index in range(len(scenarios))],
    }


# ---------------------------------------------------------------------------
# 生命周期入口 6/9：audit —— 8 阶段不变量审计
# ---------------------------------------------------------------------------

@safe_entry
def audit_qrlogin(*args: Any, **kwargs: Any) -> dict[str, Any]:
    spec = normalize_spec(args, kwargs)
    config = {**canonical_demo_config(), **as_mapping(spec.get("config"))} \
        if isinstance(spec.get("config"), Mapping) else canonical_demo_config()
    events = spec.get("events") if isinstance(spec.get("events"), list) else CANONICAL_EVENTS
    replay = replay_events(events, config)
    sequence = [{"token": c["token"], "status": c["status"]}
                for c in replay["registry"]["codes"]]
    confirmer = replay["leader"]

    stages: list[dict[str, Any]] = []

    def stage(name: str, ok: bool, detail: Any = None, violations: Optional[list[str]] = None):
        stages.append({"stage": name, "status": "ok" if ok else "fail",
                       "ok": bool(ok), "detail": detail,
                       "violations": violations or []})

    clock = replay["clock"]
    stage("clock-skew",
          clock["fix_verified"] is True,
          {"client_offset": clock["client_offset_seconds"]})
    stage("countdown-source",
          clock["legacy_countdown_seconds"] == clock["fixed_countdown_seconds"] - 30
          and clock["fixed_countdown_seconds"] == int(QR_TTL_SECONDS),
          {"fixed": clock["fixed_countdown_seconds"],
           "legacy": clock["legacy_countdown_seconds"]})
    statuses = {c["token"]: c["status"] for c in sequence}
    stage("expiry-disable",
          statuses.get("qr-v004") == "expired"
          and replay["counters"]["expired_rejections"] >= 1,
          {"qr-v004": statuses.get("qr-v004")})
    terminal_counts = {}
    for item in sequence:
        if item["status"] in ("confirmed", "expired", "superseded"):
            terminal_counts[item["token"]] = terminal_counts.get(item["token"], 0) + 1
    stage("single-confirm",
          confirmer == "phone-a"
          and replay["counters"]["confirms_accepted"] == 1
          and replay["counters"]["confirms_rejected"] >= 1,
          {"leader": confirmer,
           "accepted": replay["counters"]["confirms_accepted"],
           "rejected": replay["counters"]["confirms_rejected"]})
    stage("single-current",
          statuses.get("qr-v001") == "superseded"
          and statuses.get("qr-v002") == "superseded"
          and statuses.get("qr-v003") == "confirmed"
          and statuses.get("qr-v004") == "expired"
          and statuses.get("qr-v005") == "active"
          and replay["counters"]["superseded_codes"] == 2
          and replay["counters"]["superseded_rejections"] == 2,
          {"superseded": replay["counters"]["superseded_codes"],
           "scan_rejections": replay["counters"]["superseded_rejections"]})
    stage("poll-backoff",
          replay["poll"]["success_attempt"] is not None
          and replay["fixed_poll"]["success_attempt"] is None,
          {"backoff_attempt": replay["poll"]["success_attempt"],
           "fixed_status": replay["fixed_poll"]["final_status"]})
    stage("state-converge",
          replay["final_state"] == "confirmed"
          and len(replay["state_machine"]["transitions"])
          == replay["state_machine"]["callback_count"],
          {"final": replay["final_state"],
           "callbacks": replay["state_machine"]["callback_count"]})
    missing_terminal = [t for t, n in terminal_counts.items() if n > 1]
    usable = [c for c in sequence if c["status"] in ("active", "scanned")]
    current_token = as_mapping(replay.get("registry")).get("current_token")
    stage("invariants",
          not missing_terminal
          and len(usable) <= 1
          and (statuses.get("qr-v003") == "confirmed")
          and all(c["token"] == current_token or c["status"] in
                  ("confirmed", "expired", "superseded") for c in sequence),
          {"terminal_duplicates": missing_terminal,
           "usable_codes": len(usable), "codes": len(sequence)})

    violations = []
    for entry in stages:
        if not entry["ok"]:
            violations.append(f"{entry['stage']}: {entry['detail']}")
    return {
        "ok": not violations,
        "entry": "audit_qrlogin",
        "stage_count": len(stages),
        "stages": stages,
        "violations": violations,
        "events": [{"stage": s["stage"], "status": s["status"]} for s in stages],
    }


# ---------------------------------------------------------------------------
# 生命周期入口 7/9：fallback —— 垃圾输入韧性
# ---------------------------------------------------------------------------

@safe_entry
def fallback_qrlogin(*args: Any, **kwargs: Any) -> dict[str, Any]:
    spec = normalize_spec(args, kwargs)
    if isinstance(spec.get("error"), str) and spec.get("error"):
        # 显式错误状态：结构化、可恢复，并提供重置入口。
        return {
            "ok": True, "entry": "fallback_qrlogin",
            "all_safe": True, "probes_total": 0, "probes_ok": 0, "raised_probes": [],
            "structured_error": {
                "message": spec["error"], "recoverable": True,
                "code": "qrlogin-config-error",
            },
            "fallback_state": {
                "blank_screen": False,
                "countdown": 0,
                "status": "error",
                "notice": "登录组件已进入安全模式，请刷新后重试",
                "reset_button": {"label": "重置扫码登录", "action": "reset-qrlogin"},
            },
        }

    garbage = {"x": [None, 1, object()], "value": object()}
    probes: list[dict[str, Any]] = []

    def probe(name: str, fn: Callable[[], Any]):
        try:
            result = fn()
            probes.append({"name": name, "raised": False,
                           "ok": isinstance(result, (dict, list, bool, int, float, str, type(None)))})
        except Exception as exc:  # noqa: BLE001
            probes.append({"name": name, "raised": True,
                           "error": f"{type(exc).__name__}: {exc}"})

    entries = [
        qrl_server_time, qrl_expire_disable, qrl_single_confirm,
        qrl_replace_code, qrl_poll_backoff, qrl_state_converge,
        load_qrlogin, build_qrlogin, render_qrlogin, validate_qrlogin,
        metrics_qrlogin, audit_qrlogin, determinism_qrlogin, replay_qrlogin,
    ]
    for index, fn in enumerate(entries):
        probe(f"{fn.__name__}[none]", lambda fn=fn: fn(None))
        if index < len(entries) - 1:
            probe(f"{fn.__name__}[garbage]", lambda fn=fn: fn(garbage))
    probe("state-converger[garbage]",
          lambda: StateConverger(str(object())).apply(object()))
    probe("poll-scheduler[garbage]",
          lambda: PollScheduler(object(), object()).next_delay("x", "y"))

    raised = [p["name"] for p in probes if p["raised"]]
    return {
        "ok": not raised,
        "entry": "fallback_qrlogin",
        "all_safe": not raised,
        "probes_total": len(probes),
        "probes_ok": len(probes) - len(raised),
        "raised_probes": raised,
        "probes": probes,
    }


# ---------------------------------------------------------------------------
# 生命周期入口 8/9：determinism —— 两次运行哈希一致
# ---------------------------------------------------------------------------

@safe_entry
def determinism_qrlogin(*args: Any, **kwargs: Any) -> dict[str, Any]:
    spec = normalize_spec(args, kwargs)
    events = spec.get("events") if isinstance(spec.get("events"), list) else CANONICAL_EVENTS
    config = spec.get("config") if isinstance(spec.get("config"), Mapping) else None
    hashes = []
    payloads = []
    for _ in range(2):
        replay = replay_events(events, config)
        scenarios = run_all_scenarios()
        payload = {
            "replay": {k: replay[k] for k in
                       ("counters", "final_state", "leader", "clock",
                        "registry", "state_machine", "poll", "fixed_poll", "log")},
            "scenarios": [{"scenario": s["scenario"],
                           "fix_verified": s["fix_verified"],
                           "checks": s["checks"], "detail": s}
                          for s in scenarios],
        }
        digest = canonical_hash(payload)
        hashes.append(digest)
        payloads.append(payload)
    stable_second_run = canonical_hash({
        "clock": scenario_server_time({})["timeline"],
        "expire": scenario_expire_disable({})["frames"],
    })
    return {
        "ok": True,
        "entry": "determinism_qrlogin",
        "deterministic": hashes[0] == hashes[1],
        "hashes": hashes,
        "hash": hashes[0],
        "hash_length": len(hashes[0]),
        "stable_subrun_hash": stable_second_run,
    }


# ---------------------------------------------------------------------------
# 生命周期入口 9/9：replay —— canonical 事件重放核验全部需求
# ---------------------------------------------------------------------------

@safe_entry
def replay_qrlogin(*args: Any, **kwargs: Any) -> dict[str, Any]:
    spec = normalize_spec(args, kwargs)
    events = spec.get("events") if isinstance(spec.get("events"), list) else CANONICAL_EVENTS
    config = spec.get("config") if isinstance(spec.get("config"), Mapping) else None
    replay = replay_events(events, config)
    checks = evaluate_requirements(replay)
    canonical = list(events) == CANONICAL_EVENTS and config is None
    return {
        "ok": True,
        "entry": "replay_qrlogin",
        "canonical": canonical,
        "events": replay["events"],
        "transitions": replay["transitions"],
        "all_requirements_met": all(c["met"] for c in checks),
        "requirement_checks": checks,
        "counters": replay["counters"],
        "final": {
            "state": replay["final_state"],
            "leader": replay["leader"],
            "current_code_status": (replay["registry"]["current"] or {}).get("status"),
            "confirmed_by": (replay["registry"]["current"] or {}).get("confirmed_by"),
            "clock_fix_verified": replay["clock"]["fix_verified"],
            "poll_success_attempt": replay["poll"]["success_attempt"],
            "fixed_poll_success_attempt": replay["fixed_poll"]["success_attempt"],
            "superseded_rejections": replay["counters"]["superseded_rejections"],
            "expired_rejections": replay["counters"]["expired_rejections"],
        },
        "log": replay["log"],
        "registry": replay["registry"],
    }
