"""
模型供应商（Provider）抽象：把「端点 + 密钥 + 型号」三件套打包成一个可切换的对象。

**为什么要有这一层**：
    旧的降级配置只有一个 `llm_fallback_model`（一个型号名字符串）。它在**同一家供应商
    内部**切型号是够用的（qwen-max → qwen-flash），但跨供应商就彻底失效：
        DeepSeek 端点 https://api.deepseek.com 上根本没有 qwen-max 这个型号，
        切过去只会拿到 404 model not found；反过来把 DeepSeek 的 key 发给百炼是 401。
    也就是说：**只换 model 名 = 假降级** —— 配置看着齐全，真出故障时一次都切不动。

    供应商三件套不可分：**换型号必须同时换端点和密钥**。这一层就是把这条约束
    固化进代码，让"配错"变成"配不上"，而不是"配上了但降级不了"。

**两条使用纪律**：
1. 主备各自一个熔断器（见 resilience.breaker_for）。共用一个的话，主链路连续失败
   会把备用链路一起熔断，降级链等于自己把自己废掉。
2. 降级必须可见。走备用链路得到的答案要在响应里留痕（degraded 字段），
   静默降级 = 用户以为拿到的是主力模型的答案。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Dict, List, Optional

from src.config import settings

ROLE_PRIMARY = "primary"
ROLE_FALLBACK = "fallback"


@dataclass(frozen=True)
class Provider:
    """一个「可独立工作的模型后端」= 端点 + 密钥 + 型号（+ direct 档快型号）。"""

    role: str                 # primary / fallback
    name: str                 # 展示名，进日志与 /health
    base_url: str
    api_key: str
    model: str                # 主力型号（auto / tool / rag / research 档）
    model_fast: str           # direct 档快型号；空则用 model

    # -- 可用性 ---------------------------------------------------------
    def ready(self) -> bool:
        """三件套齐全才算可用。缺 key 的后端不是"备用"，是"没配"。"""
        return bool(self.base_url and self.api_key and (self.model or self.model_fast))

    # -- 选型 -----------------------------------------------------------
    def model_for(self, tier: str) -> str:
        """按档位选型号：direct 走快模型，其余走主力模型。"""
        if tier == "direct" and self.model_fast:
            return self.model_fast
        return self.model or self.model_fast

    # -- 身份 -----------------------------------------------------------
    def key(self) -> str:
        """后端唯一键。

        为什么键里必须带 base_url：两家供应商可能提供**同名**型号
        （例如都有 qwen-max 的中转站），只按 model 名建熔断器会让两条链路
        互相污染记账 —— 主链路的失败被算到备用链路头上。
        """
        return f"{self.base_url.rstrip('/')}|{self.model}"

    def safe_name(self) -> str:
        """给熔断器 / Redis key 用的安全名（不能有特殊字符）。"""
        safe = "".join(c if c.isalnum() or c in "._-" else "_"
                       for c in f"{self.role}:{self.name}:{self.model}")
        return safe

    def public(self) -> Dict[str, Any]:
        """给 /health 与前端看的描述（**绝不含密钥**）。"""
        return {
            "role": self.role,
            "name": self.name,
            "base_url": self.base_url,
            "model": self.model,
            "model_fast": self.model_fast,
            "ready": self.ready(),
        }


def _vendor_of(base_url: str, default: str) -> str:
    u = (base_url or "").lower()
    if "deepseek" in u:
        return "deepseek"
    if "dashscope" in u or "aliyun" in u:
        return "qwen"
    if "openai-proxy" in u:
        return "openai-proxy"
    return default


def primary() -> Optional[Provider]:
    """主链路供应商（DeepSeek）。没配 key 时返回 None —— 由 chain() 自动落到备用。"""
    p = Provider(
        role=ROLE_PRIMARY,
        name=_vendor_of(settings.llm_base_url, "primary"),
        base_url=settings.llm_base_url,
        api_key=settings.llm_api_key,
        model=settings.llm_model,
        model_fast=settings.llm_model_fast,
    )
    return p if p.ready() else None


def fallback() -> Optional[Provider]:
    """备用链路供应商（百炼 qwen-max）。

    三重关闭条件（任一成立即视为没配备用）：
        1. 总开关 llm_fallback_enabled = 0
        2. 备用端点或密钥为空
        3. 备用型号为空
    """
    if not getattr(settings, "llm_fallback_enabled", True):
        return None
    base = settings.llm_fallback_base_url or settings.llm_base_url
    model = settings.llm_fallback_model or settings.llm_model
    p = Provider(
        role=ROLE_FALLBACK,
        name=_vendor_of(base, "fallback"),
        base_url=base,
        api_key=settings.llm_fallback_api_key,
        model=model,
        model_fast=settings.llm_fallback_model_fast,
    )
    return p if p.ready() else None


def chain() -> List[Provider]:
    """按优先级返回**可用**的供应商：主 → 备。

    去重规则：主备指向同一个后端（同端点 + 同型号）时只留一条。
    否则"降级"会变成"原地再试一次"，用户多等一轮却什么都没换。
    """
    out: List[Provider] = []
    seen = set()
    for p in (primary(), fallback()):
        if p is None:
            continue
        k = p.key()
        if k in seen:
            continue
        seen.add(k)
        out.append(p)
    return out


def has_fallback() -> bool:
    """是否存在**与主链路不同**的可用备用链路。"""
    return len(chain()) > 1


def describe() -> Dict[str, Any]:
    """给 /health 用：主备各自的状态（不含密钥）。"""
    p, f = primary(), fallback()
    return {
        "primary": p.public() if p else None,
        "fallback": f.public() if f else None,
        "fallback_enabled": bool(getattr(settings, "llm_fallback_enabled", True)),
        "cross_vendor": bool(p and f and p.key() != f.key()),
    }
