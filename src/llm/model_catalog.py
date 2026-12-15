# -*- coding: utf-8 -*-
"""可选模型目录（UI 模型选择 / 按请求选模型）。

10 个模型 = DeepSeek 直连 1 + 百炼（DashScope OpenAI 兼容）9。
每个模型只描述「逻辑 id / 展示名 / 供应商 / 真实 model 名」，密钥与 base_url 统一从
settings 取（deepseek → MJ_LLM_*；百炼 → MJ_BAILIAN_*），避免把 key 写进目录。
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Tuple

from src.config import settings


@dataclass(frozen=True)
class ModelSpec:
    id: str
    label: str
    provider: str          # "deepseek" | "bailian"
    model: str             # 供应商侧真实模型 id
    description: str
    tags: Tuple[str, ...] = ()


MODELS: Tuple[ModelSpec, ...] = (
    ModelSpec("deepseek-v4-pro", "DeepSeek V4 Pro", "deepseek", "deepseek-v4-pro",
              "旗舰推理 · 默认主模型", ("强推理",)),
    ModelSpec("deepseek-v4.1-flash-1214", "DeepSeek V4.1 Flash (12.14)", "bailian",
              "deepseek-v4.1-flash-1214", "极速 · 低成本", ("快速", "性价比")),
    ModelSpec("qwen3.8-max", "Qwen3.8 Max", "bailian", "qwen3.8-max",
              "阿里旗舰 · 强推理", ("强推理",)),
    ModelSpec("qwen3.7-max", "Qwen3.7 Max", "bailian", "qwen3.7-max",
              "阿里强模型", ("强推理",)),
    ModelSpec("qwen-plus", "Qwen Plus", "bailian", "qwen-plus",
              "均衡 · 便宜", ("均衡",)),
    ModelSpec("qwen-flash", "Qwen Flash", "bailian", "qwen-flash",
              "超快 · 极便宜", ("快速",)),
    ModelSpec("qwen3.8-flash", "Qwen3.8 Flash", "bailian", "qwen3.8-flash",
              "新一代快模型", ("快速",)),
    ModelSpec("qwen3.7-plus", "Qwen3.7 Plus", "bailian", "qwen3.7-plus",
              "均衡型", ("均衡",)),
    ModelSpec("glm-5.4", "GLM-5.4", "bailian", "glm-5.4",
              "智谱推理模型", ("推理",)),
    ModelSpec("kimi-k3.1-pro", "Kimi K3.1 Pro", "bailian", "kimi-k3.1-pro",
              "月之暗面推理模型", ("推理",)),
)

_BY_ID = {m.id: m for m in MODELS}
DEFAULT_ID = "deepseek-v4-pro"


def get(model_id: Optional[str]) -> Optional[ModelSpec]:
    return _BY_ID.get(str(model_id or "").strip())


def valid_id(model_id: Optional[str]) -> bool:
    """None / "" / "auto" 表示走系统默认（按档位选主/快模型）。"""
    if model_id in (None, "", "auto"):
        return True
    return get(model_id) is not None


def _ready(provider: str) -> bool:
    if provider == "bailian":
        return bool(settings.bailian_api_key)
    return bool(settings.llm_api_key)


def list_models() -> List[Dict[str, Any]]:
    """给前端 /v1/models 用的公开列表（不含任何密钥）。"""
    return [{"id": m.id, "label": m.label, "provider": m.provider,
             "model": m.model, "description": m.description,
             "tags": list(m.tags), "ready": _ready(m.provider),
             "default": m.id == DEFAULT_ID}
            for m in MODELS]


def resolve(model_id: Optional[str] = None, tier: str = "auto") -> Dict[str, Any]:
    """按 model_id + 档位解析出实际调用三元组 {model, base_url, api_key, ...}。"""
    mid = str(model_id or "").strip()
    if mid in ("", "auto"):
        model_name = settings.llm_model
        # 保留既有行为：未显式选模型时 direct 档仍走快模型
        if tier == "direct" and settings.llm_model_fast:
            model_name = settings.llm_model_fast
        return {"id": "auto", "label": model_name, "provider": "deepseek",
                "model": model_name, "base_url": settings.llm_base_url,
                "api_key": settings.llm_api_key}
    spec = _BY_ID.get(mid)
    if spec is None:
        raise ValueError(f"未知模型: {mid}")
    if spec.provider == "bailian":
        base_url, api_key = settings.bailian_base_url, settings.bailian_api_key
    else:
        base_url, api_key = settings.llm_base_url, settings.llm_api_key
    return {"id": spec.id, "label": spec.label, "provider": spec.provider,
            "model": spec.model, "base_url": base_url, "api_key": api_key}


def label_for(model_id: Optional[str] = None, tier: str = "auto") -> str:
    """用于缓存键 / trace / 记账的模型标签（稳定、可比较）。"""
    return str(resolve(model_id, tier)["model"])
