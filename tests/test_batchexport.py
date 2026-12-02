import pytest
import ai.batchexport as mod

CASES = [
    ("bex_unique_suffix", (1,)),
    ("bex_item_result", (1,)),
    ("bex_illegal_replace", (1,)),
    ("bex_placeholder_commit", (1,)),
    ("bex_cancel_cleanup", (1,)),
    ("bex_open_escape", (1,)),
    ("load_batchexport", (1,)),
    ("build_batchexport", (1,)),
    ("render_batchexport", (1,)),
    ("validate_batchexport", (1,)),
    ("metrics_batchexport", (1,)),
    ("audit_batchexport", (1,)),
    ("fallback_batchexport", (1,)),
    ("determinism_batchexport", (1,)),
    ("replay_batchexport", (1,)),
]

@pytest.mark.parametrize("fn_name,args", CASES)
def test_contract(fn_name, args):
    fn = getattr(mod, fn_name)
    assert fn(*args) is not None
