# pairwise-qrlogin-expire

## 领域

应用开发

## 主题

扫码登录与二维码过期

## 说明

倒计时按服务端时间、过期按状态禁用、登录按单设备确认。

## 目录

- `web/__init__.py`
- `web/qrlogin.py`：15 个待实现函数，当前全部抛出 `NotImplementedError`
- `tests/test_qrlogin.py`：15 个参数化用例
- `conftest.py`：把仓库根目录加入 `sys.path`

## 运行

```bash
python -m pytest -q
```

初始状态：15 个用例全部失败。
