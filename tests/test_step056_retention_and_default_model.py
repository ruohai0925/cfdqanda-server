"""
Step 056: keep finished tasks, and gpt-6-luna as the default Codex model.

- TTL_COMPLETED_DAYS / TTL_FAILED_DAYS come from the environment; 0 turns the
  automatic expiry off (production keeps every task: ~5 GB of 100 GB used).
  Users' own deletions still purge after PURGE_RETENTION_DAYS.
- A job that names no model runs DEFAULT_CODEX_MODEL, gpt-6-luna unless the
  environment overrides it.
"""

import importlib
import os
import sys
from unittest.mock import MagicMock, patch

import pytest

BASE_ENV = {"FOAM_AGENT_DIR": "/tmp/test-foam-agent", "SUPABASE_URL": "https://t.supabase.co",
            "SUPABASE_SERVICE_KEY": "k"}


def load_worker(**extra):
    os.makedirs("/tmp/test-foam-agent", exist_ok=True)
    sys.modules.setdefault("allrun_validator", MagicMock())
    sys.modules.setdefault("token_extractor", MagicMock())
    env = {**BASE_ENV, **extra}
    with patch.dict(os.environ, env, clear=False), patch("supabase.create_client", return_value=MagicMock()):
        for k in ("TTL_COMPLETED_DAYS", "TTL_FAILED_DAYS", "DEFAULT_CODEX_MODEL"):
            if k not in extra:
                os.environ.pop(k, None)
        sys.modules.pop("worker", None)
        return importlib.import_module("worker")


def test_ttl_defaults_are_the_old_values():
    w = load_worker()
    assert (w.TTL_FAILED_DAYS, w.TTL_COMPLETED_DAYS) == (30, 90)


def test_ttl_comes_from_the_environment():
    w = load_worker(TTL_FAILED_DAYS="180", TTL_COMPLETED_DAYS="0")
    assert (w.TTL_FAILED_DAYS, w.TTL_COMPLETED_DAYS) == (180, 0)


def test_bad_ttl_value_falls_back_to_default():
    w = load_worker(TTL_FAILED_DAYS="forever")
    assert w.TTL_FAILED_DAYS == 30


def test_zero_ttl_expires_nothing():
    w = load_worker(TTL_FAILED_DAYS="0", TTL_COMPLETED_DAYS="0")
    w.supabase = MagicMock()
    w._purge_expired_simulations()
    w.supabase.table.assert_not_called()


def test_only_the_enabled_ttl_runs():
    w = load_worker(TTL_FAILED_DAYS="30", TTL_COMPLETED_DAYS="0")
    w.supabase = MagicMock()
    w._purge_expired_simulations()
    update = w.supabase.table.return_value.update.return_value.is_.return_value
    update.in_.assert_called_once_with("status", ["failed", "cancelled"])
    update.eq.assert_not_called()


def test_default_codex_model_is_gpt_6_luna():
    assert load_worker().DEFAULT_CODEX_MODEL == "gpt-6-luna"


def test_default_codex_model_can_be_overridden():
    assert load_worker(DEFAULT_CODEX_MODEL="gpt-5.6-sol").DEFAULT_CODEX_MODEL == "gpt-5.6-sol"


@pytest.mark.parametrize("cfg,expected", [({}, "gpt-6-luna"), ({"model_version": "gpt-5.5"}, "gpt-5.5")])
def test_jobs_without_a_model_get_the_default(cfg, expected):
    env = load_worker()._build_llm_env(cfg)
    assert env["FOAMAGENT_MODEL_VERSION"] == expected
