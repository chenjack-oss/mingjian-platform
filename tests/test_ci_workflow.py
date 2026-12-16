# -*- coding: utf-8 -*-
"""CI/CD 配置回归测试：防止有人把安全门禁步骤或部署备份步骤误删。"""
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
CI = ROOT / ".github" / "workflows" / "ci.yml"
DEPLOY = ROOT / ".github" / "workflows" / "deploy.yml"


def test_ci_runs_pytest_scripts_and_security_offline():
    text = CI.read_text(encoding="utf-8")
    assert "pytest tests/" in text
    assert "python scripts/security_eval.py --offline" in text
    assert "python -m tests.run_scripts" in text
    assert "security-eval-report" in text
    # D10：门禁读 evalops 报告（不跑 LLM），防误删
    assert "scripts/evalops_gate.py" in text
    assert "evals/gate_policy_mingjian.json" in text
    assert "evals/evalops_report_mingjian.json" in text
    assert "evals/evalops_baseline_mingjian.json" in text


def test_deploy_workflow_is_manual_and_backs_up_first():
    assert DEPLOY.exists(), "缺少 CD 部署 workflow"
    text = DEPLOY.read_text(encoding="utf-8")
    assert "workflow_dispatch:" in text, "生产部署必须手动触发"
    assert "DEPLOY_SSH_KEY" in text and "DEPLOY_HOST" in text
    assert "pg_dump" in text, "部署前必须有 DB 备份"
    assert "code_backup" in text, "部署前必须有代码备份"
    assert "docker compose build" in text and "docker compose up -d" in text
    assert "/health" in text, "部署后必须做健康检查"
