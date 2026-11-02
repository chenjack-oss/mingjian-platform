"""
OpenAI 兼容接口的最小客户端（支持**跨供应商主备降级**）

为什么自己写 60 行而不用 langchain 的 init_chat_model：
    P1 只需要"发一段 messages 拿回一段文本"，引入 langchain 会带进几十个传递依赖
    （langchain-core / langsmith / pydantic 版本约束），对"先把地基打稳"这一期是负担。
    P2 接入 deepagents 时再统一到 langchain 生态（agent/core.py 走的就是那条路）。

🔴 2026-10-19 主备改造：
    默认主链路 = DeepSeek 官方（api.deepseek.com / deepseek-v4-pro / deepseek-flash），
    备用链路 = 阿里云百炼（dashscope / qwen-max / qwen-flash）。
    切换单位不是"型号"而是**供应商三件套**（端点 + 密钥 + 型号），见 providers.py 的说明：
    只换 model 名不换端点 = 假降级，真出故障时一次都切不动。

失败语义不变：全部后端都失败才抛 LLMUnavailable —— 由上层决定降级，
绝不在这里"编一个像样的回答"糊过去。
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional, Tuple

import httpx

from src.config import settings
from src.llm import providers as P
from src.observe.logging_setup import get_logger

logger = get_logger(__name__)


class LLMUnavailable(RuntimeError):
    pass


def available() -> bool:
    """只要有**任意一个**可用后端就算可用（主链路没配 key 时会落到备用链路）。"""
    return bool(P.chain())


def _payload(p: P.Provider, messages: List[Dict[str, str]],
             temperature: float, max_tokens: int) -> Dict[str, Any]:
    return {
        "model": p.model,
        "messages": messages,
        "temperature": temperature,
        "max_tokens": max_tokens,
        "stream": False,
    }


async def _call_one(p: P.Provider, messages: List[Dict[str, str]],
                    temperature: float, max_tokens: int,
                    timeout: Optional[float]) -> str:
    """打一个后端：HTTP 层错误分类 + 重试 + 熔断全在 resilience 里做。"""
    from src.llm import resilience

    url = p.base_url.rstrip("/") + "/chat/completions"
    headers = {
        "Authorization": f"Bearer {p.api_key}",
        "Content-Type": "application/json",
    }

    async def _fn() -> str:
        async with httpx.AsyncClient(timeout=timeout or settings.llm_timeout) as cli:
            r = await cli.post(url, json=_payload(p, messages, temperature,
                                                  max_tokens), headers=headers)
            # 🔴 这里必须显式 raise_for_status：5xx/429 若不转成异常，
            # 熔断器会把"上游持续报错"记成成功，闸永远打不开（L3 故障注入发现的盲区）。
            r.raise_for_status()
            data = r.json()
        try:
            return (data["choices"][0]["message"]["content"] or "").strip()
        except Exception as e:      # noqa: BLE001
            raise LLMUnavailable(f"模型返回格式异常: {e}") from e

    br = resilience.breaker_for(p)
    if br is None:
        return await _fn()
    return await br.call(_fn)


async def chat_with_provider(messages: List[Dict[str, str]],
                             temperature: float = 0.3,
                             max_tokens: int = 2048,
                             timeout: Optional[float] = None
                             ) -> Tuple[str, Optional[P.Provider]]:
    """依次尝试主 → 备，返回（文本，实际服务的供应商）。

    为什么返回供应商对象而不是只返回文本：
        降级必须可见 —— 调用方要能把"这笔答案是备用模型出的"写进响应/日志，
        否则就是静默降级（用户以为拿到的是主力模型的答案）。
    """
    chain = P.chain()
    if not chain:
        raise LLMUnavailable(
            "未配置任何可用模型后端：主链路需 MJ_LLM_BASE_URL + MJ_LLM_API_KEY，"
            "备用链路需 MJ_LLM_FALLBACK_BASE_URL + MJ_LLM_FALLBACK_API_KEY")

    errs: List[str] = []
    for idx, p in enumerate(chain):
        try:
            text = await _call_one(p, messages, temperature, max_tokens, timeout)
            if idx > 0:
                logger.warning("主模型不可用，已降级到备用链路：%s / %s",
                               p.name, p.model)
            return text, p
        except Exception as e:      # noqa: BLE001 换下一个后端，不中断
            errs.append(f"{p.name}/{p.model}: {type(e).__name__}: {str(e)[:160]}")
            logger.warning("模型后端调用失败（%s/%s），%s", p.name, p.model, e)

    raise LLMUnavailable("全部模型后端不可用 → " + " ｜ ".join(errs))


async def chat(messages: List[Dict[str, str]],
               temperature: float = 0.3,
               max_tokens: int = 2048,
               timeout: Optional[float] = None) -> str:
    """返回助手文本。失败抛 LLMUnavailable —— 由上层决定降级。"""
    text, _ = await chat_with_provider(messages, temperature, max_tokens, timeout)
    return text
