"""扫码登录六项修复的行为测试（补充 tests/test_qrlogin.py 的契约用例）。

不修改题目自带契约测试，这里对每一项修复做真实断言。
"""

import pytest

import web.qrlogin as mod
from web.qrlogin import (
    PollScheduler,
    QRCodeRegistry,
    ServerClock,
    StateConverger,
)


# -- 1. 倒计时按服务端时间 -------------------------------------------------
def test_skew_is_server_minus_client():
    clock = ServerClock(server_now=50, expires_at=170, client_now=80)
    assert clock.skew == -30.0
    assert clock.client_offset == 30.0


def test_countdown_uses_server_time_not_client_wall_clock():
    clock = ServerClock(server_now=50, expires_at=170, client_now=80)
    # 客户端快 30 秒：按客户端相减只剩 90 秒，修复后应仍显示 120 秒。
    assert clock.display_seconds(80) == 120
    assert 170 - 80 == 90  # 旧实现的错误读数


def test_client_offset_does_not_expire_server_valid_code():
    clock = ServerClock(server_now=50, expires_at=170, client_now=80)
    assert not clock.expired_for_client(170)   # 客户端已到 170，但服务端才 140
    assert not clock.expired_for_client(199)
    assert clock.expired_for_client(200)       # 服务端到 170 → 客户端 200 才过期


def test_server_time_scenario_marks_legacy_premature():
    result = mod.qrl_server_time(1)
    assert result["fix_verified"] is True
    assert result["premature_expiry_seconds"] == 30.0
    assert result["fixed_countdown_seconds"] == 120
    assert result["legacy_countdown_seconds"] == 90


# -- 2. 过期按状态禁用 -----------------------------------------------------
def test_expiry_flips_status_at_deadline():
    registry = QRCodeRegistry(120)
    code = registry.issue(0)
    assert registry.state(119)["status"] == "active"
    state = registry.state(120)
    assert state["status"] == "expired"
    assert state["disabled"] is True
    assert state["interactive"] is False
    assert code.status == "expired"


def test_expired_scan_rejected_before_confirm():
    registry = QRCodeRegistry(120)
    code = registry.issue(0)
    scan = registry.scan(code.token, "phone", 120)
    assert scan["accepted"] is False
    assert scan["reason"] == "code-expired"


def test_expired_notice_is_actionable():
    registry = QRCodeRegistry(120)
    registry.issue(0)
    state = registry.state(200)
    assert state["overlay"]["kind"] == "expired"
    assert "刷新" in state["notice"]


# -- 3. 登录按单设备确认 ---------------------------------------------------
def test_first_confirm_wins_and_second_device_cannot_override():
    registry = QRCodeRegistry(120)
    code = registry.issue(0)
    registry.scan(code.token, "phone-a", 5)
    registry.scan(code.token, "phone-b", 6)
    first = registry.confirm(code.token, "phone-a", 7)
    second = registry.confirm(code.token, "phone-b", 8)
    assert first["accepted"] is True
    assert second["accepted"] is False
    assert second["reason"] == "another-device-confirmed"
    assert code.confirmed_by == "phone-a"
    assert code.status == "confirmed"  # 先确认的会话未被顶掉


def test_same_device_repeat_confirm_is_idempotent():
    registry = QRCodeRegistry(120)
    code = registry.issue(0)
    registry.scan(code.token, "phone-a", 5)
    registry.confirm(code.token, "phone-a", 6)
    again = registry.confirm(code.token, "phone-a", 7)
    assert again["accepted"] is True
    assert again["idempotent"] is True
    assert again["leader"] == "phone-a"


def test_confirm_requires_prior_scan():
    registry = QRCodeRegistry(120)
    code = registry.issue(0)
    result = registry.confirm(code.token, "phone-x", 5)
    assert result["accepted"] is False
    assert result["reason"] == "not-scanned"


# -- 4. 刷新按替换旧码 -----------------------------------------------------
def test_refresh_supersedes_old_code():
    registry = QRCodeRegistry(120)
    old = registry.issue(0)
    refresh = registry.refresh(20)
    assert refresh["current_token"] == "qr-v002"
    assert refresh["previous_status"] == "superseded"
    assert old.status == "superseded"


def test_old_code_scan_rejected_after_refresh():
    registry = QRCodeRegistry(120)
    old = registry.issue(0)
    registry.refresh(20)
    assert registry.scan(old.token, "phone", 25)["reason"] == "code-superseded"
    assert registry.scan("qr-v002", "phone", 30)["accepted"] is True


def test_only_one_current_code_and_one_rendered():
    registry = QRCodeRegistry(120)
    registry.issue(0)
    registry.refresh(20)
    registry.refresh(40)
    current = [c for c in registry.codes.values()
               if c.token == registry.current_token]
    assert len(current) == 1
    assert registry.current_token == "qr-v003"


# -- 5. 轮询按退避调度 -----------------------------------------------------
def test_backoff_ladder_is_exponential_then_capped():
    scheduler = PollScheduler(base=2, cap=30)
    assert [scheduler.next_delay(n) for n in range(0, 6)] == [
        2.0, 2.0, 4.0, 8.0, 16.0, 30.0]
    assert scheduler.next_delay(10) == 30.0


def test_backoff_honors_retry_after():
    scheduler = PollScheduler(base=2, cap=30)
    assert scheduler.next_delay(2, retry_after=12) == 12.0
    assert scheduler.next_delay(1, retry_after=99) == 30.0  # 封顶


def test_fixed_interval_never_escapes_limiter():
    scheduler = PollScheduler(base=2, cap=30)
    limiter = mod.RateLimiter(limited_until=8, window=8, retry_after=8)
    fixed = scheduler.simulate(limiter, attempts=12, backoff=False)
    assert fixed["success_attempt"] is None
    # 退避后同一限流窗口内能够成功
    limiter2 = mod.RateLimiter(limited_until=8, window=8, retry_after=8)
    backoff = scheduler.simulate(limiter2, attempts=12, backoff=True)
    assert backoff["success_attempt"] is not None


def test_backoff_resets_to_base_after_success():
    scheduler = PollScheduler(base=2, cap=30)
    assert scheduler.next_delay(0) == 2.0


# -- 6. 状态按回调收敛 -----------------------------------------------------
def test_state_machine_converges_and_ignores_regressions():
    machine = StateConverger("idle")
    notifications = []
    machine.subscribe(notifications.append)
    machine.apply("waiting", seq=1)
    machine.apply("scanned", seq=2)
    machine.apply("scanned", seq=2)          # 重复
    machine.apply("confirmed", seq=3)
    machine.apply("scanned", seq=4)          # 迟到回退
    machine.apply("expired", seq=5)          # 终态粘滞
    assert machine.state == "confirmed"
    assert len(notifications) == 3           # 只有真实迁移通知
    reasons = {r["reason"] for r in machine.ignored}
    assert "duplicate-ignored" in reasons
    assert "terminal-sticky" in reasons


def test_terminal_states_are_sticky():
    for terminal in ("confirmed", "expired", "cancelled"):
        machine = StateConverger(terminal)
        record = machine.apply("waiting")
        assert record["applied"] is False
        assert record["reason"] == "terminal-sticky"


def test_callback_fires_exactly_once_per_transition():
    machine = StateConverger("idle")
    seen = []
    machine.subscribe(lambda n: seen.append(n))
    for target in ("waiting", "waiting", "scanned", "confirmed", "scanned"):
        machine.apply(target)
    assert len(seen) == 3
    assert [n["to"] for n in seen] == ["waiting", "scanned", "confirmed"]


# -- 生命周期入口 -----------------------------------------------------------
@pytest.mark.parametrize("fn_name", [
    "load_qrlogin", "build_qrlogin", "render_qrlogin", "validate_qrlogin",
    "metrics_qrlogin", "audit_qrlogin", "fallback_qrlogin",
    "determinism_qrlogin", "replay_qrlogin",
])
def test_lifecycle_entries_ok(fn_name):
    result = getattr(mod, fn_name)(1)
    assert isinstance(result, dict)
    assert result.get("ok") is True


def test_build_covers_all_six_requirements():
    result = mod.build_qrlogin(1)
    assert result["all_requirements_met"] is True
    assert result["summary"]["requirements_met"] == 6
    assert [c["met"] for c in result["canonical_checks"]] == [True] * 6


def test_audit_has_eight_ok_stages():
    result = mod.audit_qrlogin(1)
    assert result["ok"] is True
    assert result["stage_count"] == 8
    assert result["violations"] == []


def test_validate_rejects_ten_bad_configs():
    result = mod.validate_qrlogin(1)
    assert result["checks_passed"] == result["checks_total"]
    assert result["bad_probe_count"] == 10
    assert all(p["rejected"] for p in result["bad_probes"])


def test_fallback_never_raises_on_garbage():
    result = mod.fallback_qrlogin(1)
    assert result["all_safe"] is True
    assert result["raised_probes"] == []


def test_determinism_two_runs_identical():
    result = mod.determinism_qrlogin(1)
    assert result["deterministic"] is True
    assert result["hashes"][0] == result["hashes"][1]
    assert len(result["hash"]) == 64


def test_replay_is_canonical_and_met():
    result = mod.replay_qrlogin(1)
    assert result["canonical"] is True
    assert result["all_requirements_met"] is True
    assert result["final"]["state"] == "confirmed"


def test_load_demo_reports_server_countdown():
    result = mod.load_qrlogin(1)
    assert result["loaded"] is True
    assert result["countdown_seconds"] == 120
