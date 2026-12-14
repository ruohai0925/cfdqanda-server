"""
Step 063: rhoCentralFoam hints for supersonic / shock prompts.

#870 (Mach 3 cylinder) failed for two reasons that Foam-Agent's repair loop
could not see: the whole domain initialised at the freestream velocity, and
fvSchemes without rhoCentralFoam's reconstruct(...) entries. Supersonic
prompts now get a [PLATFORM NOTE] with both fixes in auto and v1 controlled
mode. Step-by-step mode (v2) leaves it out: judging the initial conditions
and schemes at setup_review is the student's exercise there.
"""

import os
import sys
from unittest.mock import MagicMock, patch

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


@pytest.fixture
def worker():
    env = {"FOAM_AGENT_DIR": "/tmp/test-foam-agent", "SUPABASE_URL": "http://127.0.0.1:9",
           "SUPABASE_SERVICE_KEY": "offline-test"}
    os.makedirs("/tmp/test-foam-agent", exist_ok=True)
    with patch.dict(os.environ, env, clear=False), \
         patch.dict(sys.modules, {"allrun_validator": MagicMock(), "token_extractor": MagicMock()}), \
         patch("supabase.create_client", return_value=MagicMock()):
        sys.modules.pop("worker", None)
        import worker as w
        yield w
        w._bound_pipeline_job_id = None
        w._step_llm_configs.clear()


def _types(worker, prompt):
    return [w["type"] for w in worker._check_prompt(prompt, 1)]


@pytest.mark.parametrize("prompt", [
    "Mach 3 inviscid flow past a 2D cylinder, show the bow shock",
    "Ma=2.5 flow over a wedge",
    "Use rhoCentralFoam for a forward-facing step",
    "Supersonic flow over a sphere",
    "马赫数 3 的圆柱绕流，观察弓形激波",
    "超声速钝体绕流",
    "mach number: 1.8 nozzle exit",
])
def test_supersonic_prompts_get_the_hint(worker, prompt):
    assert "supersonic_hints" in _types(worker, prompt)


@pytest.mark.parametrize("prompt", [
    "2D lid-driven cavity at Re = 10 with icoFoam",
    "Mach 0.3 subsonic flow over an airfoil with rhoPimpleFoam",
    "Pipe flow with Ma = 0.8",
    "Heat transfer in a 3 m long duct",
])
def test_other_prompts_do_not(worker, prompt):
    assert "supersonic_hints" not in _types(worker, prompt)


def test_hint_names_both_fixes(worker):
    note = worker._SUPERSONIC_NOTE
    for needle in ("reconstruct(rho) vanLeer", "reconstruct(U) vanLeerV", "reconstruct(T) vanLeer",
                   "uniform (0 0 0)", "freestream"):
        assert needle in note


def _row(ps):
    return {"id": 42, "user_id": "u1", "prompt": "Mach 3 flow past a cylinder", "status": "running",
            "pipeline_mode": "controlled", "pipeline_stage": None, "pipeline_state": ps}


def _augmented_after_first_touch(worker, ps):
    import step_pipeline as sp
    sb = MagicMock()
    sb.table.return_value.select.return_value.eq.return_value.execute.return_value.data = [
        {"status": "checkpoint"}]
    with patch.object(worker, "supabase", sb), patch.object(worker, "_ensure_mcp_server"), \
            patch.object(sp, "advance") as adv, \
            patch.object(worker, "_mcp_stage_plan", new=MagicMock(return_value=None)), \
            patch("asyncio.run"):
        worker._handle_controlled_pipeline(_row(ps))
    if adv.called:
        return adv.call_args[0][1]["augmented_prompt"]
    return ps["augmented_prompt"]


def test_step_mode_leaves_the_hint_out(worker):
    aug = _augmented_after_first_touch(worker, {"version": 2, "steps": {}, "history": []})
    assert "[PLATFORM CONSTRAINTS]" in aug           # other platform notes still there
    assert "reconstruct(rho)" not in aug


def test_v1_controlled_keeps_the_hint(worker):
    aug = _augmented_after_first_touch(worker, {"active_checkpoints": ["plan_review"]})
    assert "reconstruct(rho)" in aug
