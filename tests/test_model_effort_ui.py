# -*- coding: utf-8 -*-
"""模型选择与推理强度联动单测：非 DeepSeek 模型隐藏/清空 effort，不静默忽略用户设置。"""
from pathlib import Path


def test_model_catalog_exposes_provider_for_effort_linkage():
    from src.llm import model_catalog

    models = model_catalog.list_models()
    by_id = {m["id"]: m for m in models}
    assert by_id["deepseek-v4-pro"]["provider"] == "deepseek"
    # 百炼通道里的 deepseek 模型同样是百炼端点，effort 不生效（按 provider 判断而非名字）
    assert by_id["deepseek-v4.1-flash-1214"]["provider"] == "bailian"
    assert by_id["qwen-plus"]["provider"] == "bailian"
    assert all("ready" in m for m in models)


def test_frontend_effort_visibility_contract():
    html = (Path(__file__).resolve().parents[1] / "src" / "web" / "index_v2.html").read_text(
        encoding="utf-8")
    # 两个推理控件块都带 effortctl class，供按模型显示/隐藏
    assert html.count('class="ctl effortctl"') == 2
    assert "function effortSupported(id)" in html
    assert "return (m.provider || '') === 'deepseek';" in html
    assert "if(!ok) curEffort = '';" in html
    assert "el.style.display = ok ? '' : 'none';" in html
    # 选模型时同步刷新控件 + 发送时兜底不传 effort
    assert "if(!effortSupported(curModel)) curEffort = '';" in html
    assert "const effort = effortSupported(curModel) ? curEffort : '';" in html
    assert "不支持推理强度" in html
