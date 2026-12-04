import pytest
import web.qrlogin as mod

CASES = [
    ("qrl_server_time", (1,)),
    ("qrl_expire_disable", (1,)),
    ("qrl_single_confirm", (1,)),
    ("qrl_replace_code", (1,)),
    ("qrl_poll_backoff", (1,)),
    ("qrl_state_converge", (1,)),
    ("load_qrlogin", (1,)),
    ("build_qrlogin", (1,)),
    ("render_qrlogin", (1,)),
    ("validate_qrlogin", (1,)),
    ("metrics_qrlogin", (1,)),
    ("audit_qrlogin", (1,)),
    ("fallback_qrlogin", (1,)),
    ("determinism_qrlogin", (1,)),
    ("replay_qrlogin", (1,)),
]

@pytest.mark.parametrize("fn_name,args", CASES)
def test_contract(fn_name, args):
    fn = getattr(mod, fn_name)
    assert fn(*args) is not None
