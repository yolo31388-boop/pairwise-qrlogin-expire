# pairwise-qrlogin-expire

## 领域

应用开发

## 主题

扫码登录与二维码过期

## 说明

二维码有效期两分钟的六类缺陷修复：倒计时按服务端时间、过期按状态禁用、
登录按单设备确认、刷新按替换旧码、轮询按退避调度、状态按回调收敛。

## 目录

- `web/__init__.py`
- `web/qrlogin.py`：核心模块，实现 15 个入口（6 个 `qrl_*` 修复场景入口
  + load/build/render/validate/metrics/audit/fallback/determinism/replay
  9 个生命周期入口），纯标准库、确定性、对任意垃圾入参容错。
- `tests/test_qrlogin.py`：题目自带的 15 个参数化契约用例（`fn(1)` 非 None）。
- `tests/test_qrlogin_behavior.py`：补充行为测试，对六项修复的确定性证据
  与引擎 API 做真实断言。
- `conftest.py`：把仓库根目录加入 `sys.path`。

## 实现要点（与六条修复一一对应）

1. `qrl_server_time` —— `ServerClock` 从 `/qr/status` 的 `server_now` 与
   `client_now` 求出 `skew`，所有倒计时用 `expires_at - server_now`。
   客户端快 30 秒时，修复后仍显示 120 秒，旧实现只剩 90 秒并提前 30 秒
   判废。
2. `qrl_expire_disable` —— 过期是一次显式迁移（active → expired），
   迁移同时把二维码置为 `disabled`、盖上遮罩并给出“请刷新”提示；过期
   码在扫码阶段即被拒绝（`code-expired`），不再拖到确认接口。
3. `qrl_single_confirm` —— 一张码只接受首个设备的确认（`first-wins`）：
   先确认的设备持有唯一会话，其他设备返回 `another-device-confirmed`，
   绝不撤销先确认的会话；同设备重复确认幂等成功。
4. `qrl_replace_code` —— `refresh` 原子替换：切换唯一 `current` 指针并
   把旧码置为 `superseded`，页面每帧只渲染当前码；扫描旧码返回
   `code-superseded`。已确认的会话不受后续刷新影响。
5. `qrl_poll_backoff` —— `PollScheduler` 指数退避 2→4→8…（上限 30 秒）
   并遵守 `Retry-After`；成功后回到基础间隔。固定两秒在同一限流窗口内
   永远失败，退避则能在窗口结束后成功。
6. `qrl_state_converge` —— `StateConverger` 是单向状态链：终态
   （confirmed/expired/cancelled）粘滞，重复/回退/迟到事件被忽略，每次
   真实迁移恰好触发一次订阅回调，UI 从单一状态源收敛。

## 运行

```bash
python -m pytest -q
```

预期：`15` 个契约用例 + `tests/test_qrlogin_behavior.py` 共 `51` 个用例全部通过。

独立行为自检（不依赖 pytest，纯标准库）：

```bash
python3 /home/zhangfeng/feedback/qrlogin_selfcheck/behavior_check.py
```
