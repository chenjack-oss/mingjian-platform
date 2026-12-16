"""
P2 执行核：单智能体 + 工具循环 + 技能 + 上下文压缩

这是与旧项目**架构级**的区别：

    旧项目：understand(LLM 先分类) → 按 label 选执行器 → 跑重型调研图
    本平台：模型在一个 ReAct 循环里**边看边决定**调不调工具、写不写文档

「先判后做」的三个代价：
    1. 每轮多一次 LLM 调用（1~3s 纯开销）
    2. 判错整轮错，中途无法改主意
    3. 只能落到预设的 N 个桶里，无法组合（先查、再算、再写）

改成「边做边判」之后，"是否需要文档"这件事由**模型自己**决定，
而不是由上游一个分类节点预设 —— 这正是"像 Codex 一样智能"的落点。

四档在 P2 里的新语义（不再是"执行器选择器"，而是"能力/预算约束"）：
    direct   强制不带工具的单次调用（用户手动要最快路径时用）
    auto     默认：进循环，全部工具可用，模型自己决定用不用
    tool     引导优先使用文件/数据类工具
    rag      引导基于知识库作答（未接入时诚实降级）
    research 引导加载 deep-research 技能并按其方法论执行
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any, AsyncIterator, Dict, List, Optional

from src import context
from src.config import settings

from src.observe.logging_setup import get_logger

logger = get_logger(__name__)

# ---------------------------------------------------------------------------
# 系统提示词：已资产化（D1-2，2026-12-16）
# ---------------------------------------------------------------------------
# 正文搬到 src/prompts/builtin.py（内置默认 / 兜底），运行时由 src/prompts/store.py
# 从 prompt_versions 表解析生产版本或灰度版本（可按 user 分桶灰度、可回滚、可审计）。
# 这里保留同名常量导出以兼容旧引用与测试；修改线上行为请走 /v1/prompts 发布流程。
from src.prompts.builtin import (BASE_SYSTEM_PROMPT, TIER_GUIDANCE,  # noqa: F401,E402
                                 TIER_GUIDANCE_PREFETCH)


# ---------------------------------------------------------------------------
# 模型
# ---------------------------------------------------------------------------
_models: Dict[str, Any] = {}

# deepagents 0.7 的 FilesystemMiddleware 默认会给模型挂一套内置虚拟文件工具
# （ls/read_file/write_file/edit_file/delete/glob/grep/execute）。它们写入的是
# deepagents 的 StateBackend 虚拟工作区，**不会落到用户会话目录**，但模型会以为
# 自己已经“生成文件”了 —— 实测用户要 md 文件时模型调 write_file 后回复“已生成”，
# 磁盘上却什么都没有。这里用官方 HarnessProfile 把这些内置工具从模型可见工具中
# 排除，文件读写一律走我们自己的 list_my_files / read_uploaded_file / write_document。
_DEEPAGENT_BUILTIN_FS_TOOLS = frozenset({
    "ls", "read_file", "write_file", "edit_file", "delete", "glob", "grep", "execute",
})


def _install_harness_profile() -> None:
    try:
        from deepagents import HarnessProfile, register_harness_profile
        # 我们的模型都由 ChatOpenAI 构造，deepagents 识别到的 provider 是 openai
        register_harness_profile(
            "openai",
            HarnessProfile(excluded_tools=_DEEPAGENT_BUILTIN_FS_TOOLS),
        )
    except Exception as e:  # noqa: BLE001 注册失败不影响主链路（最坏回到旧行为）
        logger.warning(f"[agent] 注册 harness profile 失败（内置文件工具未隐藏）: "
                       f"{type(e).__name__}: {e}")


_install_harness_profile()
# 图缓存上限：10 个模型可选后 key 空间 = tier(5) × effort(4) × model(11) = 220，
# 不设上限的话每换一个模型就永久多留一张图（含 checkpointer 绑定）。粗粒度 FIFO 淘汰即可。
_GRAPH_CACHE_MAX = 24


def _norm_model_id(model_id: Any) -> str:
    """"auto" 与空串同义（按档位走系统默认），必须归一化 —— 否则缓存键会分裂成两份。"""
    mid = str(model_id or "").strip()
    return "" if mid == "auto" else mid


# 快路径哨兵：用户没选模型、auto 档且复杂度=simple 时用它选快模型。
# 不写进 model_catalog（不作为用户可选项暴露），只在内部装配用。
FAST_MODEL_SENTINEL = "__fast__"


def resolve_effective_model(tier: str, model_id: str, query: str,
                            provider: Any = None) -> str:
    """决定本次请求实际用哪个模型 id（空串=默认主模型）。

    auto 简单问题快路径：未显式选模型 + 无备用 provider + 复杂度规则判 simple
    → 走快模型（FAST_MODEL_SENTINEL）。复杂问题/显式选模型保持原样。
    复杂度判断是纯规则零成本（见 routing/complexity.py），不改工具集：
    auto 仍保留全部工具，只是换更快的模型来驱动。
    """
    mid = _norm_model_id(model_id)
    if mid or provider is not None:
        return mid
    if tier != "auto" or not (query or "").strip():
        return mid
    try:
        from src.routing import complexity
        if complexity.judge(query).level != "simple":
            return mid
    except Exception:  # noqa: BLE001 判定失败退回默认模型
        return mid
    # 没配快模型就不切换（否则哨兵解析回默认模型，白白多一张缓存图）
    if not settings.llm_model_fast:
        return mid
    return FAST_MODEL_SENTINEL


def build_model(tier: str = "auto", effort: str = "", provider: Any = None,
                model_id: str = ""):
    """构造 OpenAI 兼容模型对象（按「档位 + 推理强度 + 供应商」缓存）。

    provider 为空 = 主链路（DeepSeek）；传入 providers.fallback() = 备用链路（百炼）。
    🔴 缓存键必须含供应商：否则主备共用同一个模型对象，切供应商会切了个寂寞。

    注意：**传模型对象而不是字符串**。
    deepagents 的 resolve_model 会对字符串做 apply_provider_profile，
    按 provider 自动替换提示词与工具集，行为不可控。

    为什么 direct 档要单独配快模型：
    direct 的定位是"零工具、最快路径"，此时延迟几乎全部来自模型本身。
    用 MJ_LLM_MODEL_FAST（如 qwen-flash / qwen-turbo）能实打实砍掉首字延迟，
    而不是靠提示词恳求模型"简短一点"。

    effort（推理强度）：low / high / max，透传给 DeepSeek 的 effort 参数。
    留空 = 走模型默认（high）。缓存键含 effort，因为不同强度是不同模型行为。
    """
    if not model_id and provider is None:
        try:
            from src import context as _ctx
            model_id = _ctx.get_model() or ""
        except Exception:  # noqa: BLE001 后台线程/测试可能没有上下文
            model_id = ""
    model_id = _norm_model_id(model_id)
    _key = (tier, effort, provider.key() if provider is not None else "", model_id)
    if _key in _models:
        return _models[_key]

    if provider is not None:
        # 跨供应商切换：端点 / 密钥 / 型号**三件套一起换**
        model_name = provider.model_for(tier)
        base_url = provider.base_url
        api_key = provider.api_key
    elif model_id == FAST_MODEL_SENTINEL:
        # auto 简单问题快路径：未显式选模型时用配置的快模型（省延迟 + 省 token）
        model_name = settings.llm_model_fast or settings.llm_model
        base_url = settings.llm_base_url
        api_key = settings.llm_api_key
    elif model_id:
        # 用户在 UI 选的模型（model_catalog）：按供应商解析端点+密钥
        from src.llm import model_catalog
        _sel = model_catalog.resolve(model_id, tier)
        model_name = _sel["model"]
        base_url = _sel["base_url"]
        api_key = _sel["api_key"]
    else:
        model_name = settings.llm_model
        if tier == "direct" and settings.llm_model_fast:
            model_name = settings.llm_model_fast
        base_url = settings.llm_base_url
        api_key = settings.llm_api_key

    try:
        from langchain_openai import ChatOpenAI
        from src.llm import resilience

        kw: Dict[str, Any] = {
            "model": model_name,
            "base_url": base_url,
            "api_key": api_key,
            "temperature": float(os.getenv("MJ_LLM_TEMPERATURE", "0.3")),
            "timeout": settings.llm_timeout,
            # 🔴 必须是 0：SDK 内部若再重试一层，会与我们的熔断重试相乘（2×2=4 次），
            # 而且 SDK 那层不区分错误类型，等于把熔断绕过去一半。
            "max_retries": 0,
        }
        # effort（推理强度）透传给 DeepSeek：low/high/max。
        # 必须用 extra_body 而不是 model_kwargs：
        #   - extra_body → openai SDK 把它合并进请求体 JSON（DeepSeek 能读到 effort）
        #   - model_kwargs → 被当成 SDK 的 create() 关键字参数 → TypeError:
        #     AsyncCompletions.create() got an unexpected keyword argument 'effort'
        #   （这是实测踩到的坑：本地只验证了 model_kwargs 挂载成功，没验证最终
        #     是进请求体还是被当 SDK 参数，直到线上真调用才炸。）
        # 留空则不传，走模型默认。
        # 🔴 2026-10-19：effort 是 **DeepSeek 的私有参数**，只在 DeepSeek 端点上发。
        #    发给百炼会被当未知字段（严格校验时直接 400）——备用链路必须跳过。
        #    这也是「只换 model 名不够」的又一处证据：跨供应商降级时，
        #    私有参数、提示词口径都要跟着换，不是换个字符串就完事。
        if effort in ("low", "high", "max") and "deepseek" in (base_url or "").lower():
            kw["extra_body"] = {"effort": effort}
        # 熔断挂在 HTTP 层：粒度是**每一次模型调用**，而不是一整轮对话。
        # provider 传进去 → 主备各用各自的熔断器（互不污染记账）。
        # base_url 传进熔断器 key：catalog 选的模型不走 provider 对象，
        # 只按 model_name 建闸会让不同供应商的同名模型互相污染记账。
        sync_cli, async_cli = resilience.build_http_clients(
            model_name, settings.llm_timeout, provider=provider, base_url=base_url)
        if async_cli is not None:
            kw["http_client"] = sync_cli
            kw["http_async_client"] = async_cli

        m = ChatOpenAI(**kw)
        _primary: Any = m

        # 🔴 2026-10-14 修复：不再用 with_fallbacks 装配备用模型。
        # with_fallbacks 会把 ChatOpenAI 包成 RunnableWithFallbacks —— 它不是
        # BaseChatModel 子类，deepagents 的 resolve_model 的 isinstance 检查拦不住它，
        # 于是把它当模型字符串去 get_provider_profile → spec.partition(":") →
        # AttributeError('ChatOpenAI' object has no attribute 'partition')，工具调用
        # 路径 500。direct 档正常（单模型）、auto/tool/research 档必崩（带 fallback）。
        #
        # 备用模型的降级职责已由 resilience 层承担（HTTP 层熔断 + executor 的
        # is_llm_down 降级话术），不需要 langchain 的 RunnableWithFallbacks 再叠一层
        # —— 两套降级语义重叠且互相冲突。这里只返回真正的 BaseChatModel。
        # 备用模型仍会注册进 resilience（build_http_clients 各自一个熔断器），
        # 实际切换在 executor 层按 is_llm_down / CircuitOpen 做，而不是在模型对象层包装。
        #
        # 🔴 2026-10-19：备用链路升级为**跨供应商**（DeepSeek → 百炼 qwen-max），
        #    因此这里建的是"备用供应商的图"，不是"换个型号重试"：
        #      - 端点、密钥、型号三件套一起换（providers.Provider）
        #      - 主备各一个熔断器，主链路失败不会把备用链路一起熔断
        try:
            from src.llm import providers as _P
            fb = _P.fallback()
            if fb is not None and (provider is None or fb.key() != provider.key()):
                logger.info("[agent] 备用供应商已就绪（主链路故障时由 executor 切换）："
                            "%s / %s @ %s", fb.name, fb.model, fb.base_url)
        except Exception as _e:      # noqa: BLE001 备用链路不可用不影响主链路装配
            logger.debug("[agent] 备用供应商不可用：%s", _e)
    except Exception as e:  # langchain-openai 缺失时给出可操作的提示
        raise RuntimeError(
            f"模型后端不可用（{type(e).__name__}: {e}）。"
            "请确认已安装 langchain-openai，并配置主链路 MJ_LLM_BASE_URL / MJ_LLM_API_KEY"
            "（备用链路 MJ_LLM_FALLBACK_BASE_URL / MJ_LLM_FALLBACK_API_KEY）。"
        ) from e
    _models[_key] = m
    logger.info(f"[agent] 模型已构造：tier={tier} effort={effort or '默认'} "
                f"model={model_name} @ {base_url}")
    return m


# ---------------------------------------------------------------------------
# 工具集（按档位裁剪）
# ---------------------------------------------------------------------------
_mcp_tools_cache: Optional[List[Any]] = None


async def mcp_tools() -> List[Any]:
    """MCP 业务工具（进程内缓存一次）。

    为什么要缓存：每次建图都去 list_tools 会重复走一次 JSON-RPC 往返；
    而工具集在这台机器上是不变的，缓存一次即可。
    失败返回 [] —— MCP Server 起不来不该让整个平台不可用。
    """
    global _mcp_tools_cache
    if _mcp_tools_cache is not None:
        return _mcp_tools_cache
    try:
        from src.mcp_client.client import langchain_tools
        _mcp_tools_cache = await langchain_tools()
    except Exception as e:
        logger.warning(f"[agent] MCP 工具加载失败（降级为空）: {type(e).__name__}: {e}")
        _mcp_tools_cache = []
        # 观测：MCP 降级是低频关键事件，开独立 trace 留痕（不在主 trace 上下文里）
        from src.observe import tracing
        _tr = tracing.start_trace("mcp.degraded", metadata={"reason": type(e).__name__})
        tracing.end_trace(_tr, output={"degraded_to": "empty"},
                          metadata={"reason": type(e).__name__})
    return _mcp_tools_cache


async def tools_for_tier(tier: str) -> List[Any]:
    from src.capabilities.files import (list_my_files, read_uploaded_file,
                                        write_document)
    from src.capabilities.search import internet_search
    from src.capabilities.memory_tools import memory_search, memory_entities
    from src.agent.subagents import registry
    # 工具级 exactly-once：给所有工具包一层幂等（断点续跑时防 superstep 重放重复执行）。
    # 只对 StructuredTool 生效，非工具对象透传；用环境变量 MJ_TOOL_IDEMPOTENCY 可关。
    from src.resume import toolwrap as _tw

    if tier == "direct":
        return []

    # 记忆主动查询工具：所有非 direct 档都挂（记忆是通用能力，不是某档专属）。
    # 与被动注入（inject_memories）正交互补。
    memory = [memory_search, memory_entities]

    # 工具包装顺序：幂等在内层（防 superstep 重放重复执行），网关鉴权在外层
    # （越权调用在进执行前就被拒，返回 denied 让模型收敛而不是整轮失败）。
    from src.authz.gateway import wrap_tools_with_authz as _authz

    def _wrap(tools: List[Any]) -> List[Any]:
        return _authz(_tw.wrap_tools(tools))

    # P6：已经下放给子智能体的工具，主智能体手里要摘掉。
    # 不摘的话主智能体会直接调而不派发，子智能体永远用不上，
    # 上下文隔离和返回契约也就都白做了。
    # 剥离有两套：kb 工具按前缀 `kb_` 摘，db/web/doc 工具按具体名摘。
    def _strip(tools: List[Any]) -> List[Any]:
        if not registry.strip_main_tools():
            return tools
        prefixes = registry.delegated_tool_prefixes(tier)
        names = registry.delegated_tool_names(tier)
        if not prefixes and not names:
            return tools
        kept = [t for t in tools
                if not (any(getattr(t, "name", "").startswith(p) for p in prefixes)
                        or getattr(t, "name", "") in names)]
        if len(kept) != len(tools):
            logger.info(f"[agent] 主智能体已剥离下放工具：{len(tools) - len(kept)} 个"
                        f"（下放给 {registry.planned_for(tier)}）")
        return kept

    async def _mcp_kept() -> List[Any]:
        return _strip(await mcp_tools())

    if tier == "tool":
        # tool 档不挂子智能体，文件工具由主智能体自己握（写文档在这里是主智能体直用）
        return _wrap(memory + [list_my_files, read_uploaded_file, write_document] + await _mcp_kept())

    if tier == "rag":
        # P5：知识库已通过 MCP 接入（kb_search / kb_lookup / kb_stats）。
        # P6：这三个工具改由 kb-analyst 子智能体持有，主智能体只剩派发权。
        return _wrap(memory + [list_my_files, read_uploaded_file, write_document] + await _mcp_kept())

    # auto / research：内置工具也参与剥离（research 档下 web/doc 子智能体后，
    # 主智能体手里的 internet_search / write_document 要摘掉，否则不派发）
    builtins = memory + [internet_search, list_my_files, read_uploaded_file, write_document]
    return _wrap(_strip(builtins) + await _mcp_kept())


# ---------------------------------------------------------------------------
# 中间件（0.7.19 的必需补偿 + 上下文压缩）
# ---------------------------------------------------------------------------
def build_middleware():
    """
    0.7.19 有两个必须手动补的东西（旧项目验证过）：
      1. TodoListMiddleware —— 0.7.x 默认装配里被移除了
      2. BASE_AGENT_PROMPT —— 改名成私有变量且默认不拼（本平台自己写了系统提示词，
         不需要那套"教模型用 write_todos/文件系统"的内置指令，故不拼）
    另外加上 SummarizationMiddleware 做真正的上下文压缩（P1 只做了窗口截断）。
    """
    mw = []
    try:
        from langchain.agents.middleware import TodoListMiddleware
        mw.append(TodoListMiddleware())
    except Exception as e:
        logger.warning(f"[agent] TodoListMiddleware 不可用（跳过）: {e}")

    try:
        from langchain.agents.middleware import SummarizationMiddleware
        # 注意参数名（实测 langchain 1.4.2）：
        #   trigger=("tokens", N)  /  keep=("messages", N)
        # 不是旧版的 max_tokens_before_summary / messages_to_keep，写错会 TypeError。
        mw.append(SummarizationMiddleware(
            model=build_model(),
            trigger=("tokens", int(os.getenv("MJ_SUMMARY_TRIGGER", "6000"))),
            keep=("messages", int(os.getenv("MJ_SUMMARY_KEEP", "20"))),
        ))
    except Exception as e:
        # 参数或类不存在都不致命：退化为 P1 的窗口截断
        logger.warning(f"[agent] SummarizationMiddleware 未启用（回退窗口截断）: {e}")
    return mw


# ---------------------------------------------------------------------------
# 装配图（按档位缓存）
# ---------------------------------------------------------------------------
_graphs: Dict[str, Any] = {}


def _skills_dir() -> Optional[List[str]]:
    d = Path(os.getenv("MJ_SKILLS_DIR", str(Path(__file__).resolve().parents[2] / "skills")))
    if d.is_dir():
        return [str(d)]
    logger.info(f"[agent] skills 目录不存在，跳过挂载: {d}")
    return None


async def get_graph(tier: str, effort: str = "", provider: Any = None,
                    model_id: str = "") -> Any:
    """
    按档位装配并缓存图。

    provider 传入时为**该供应商**单独建一张图（主备各一张，缓存键含供应商）。
    为什么是"另建一张图"而不是"换掉图里的模型"：deepagents 的图在装配时就把
    模型对象绑死在节点上了，运行时替换会踩到 Runnable 的不可变性；
    而主备切换是**低频事件**（只在主链路熔断/不可用时发生），
    多一张缓存图（tier × effort × 供应商）的成本完全可以接受。

    改成 async 的原因：checkpointer 在 Postgres 路径要 await setup()，
    不能在同步函数里硬跑事件循环（会和 FastAPI 的循环打架）。

    为什么按档位分别建图而不是一张图通吃：
    direct 档不带任何工具时，模型没有任何"可以调工具"的选项，
    "直接答"才是强制的而不是靠提示词恳求 —— 这是用结构保证行为。

    effort（推理强度）参与缓存键：不同强度 = 不同模型构造参数 = 不同行为，
    必须分开建图。effort 只有 3 档（low/high/max）+ 空（默认），
    缓存量 = tier 数 × 4，完全可控。
    """
    if not model_id and provider is None:
        try:
            from src import context as _ctx
            model_id = _ctx.get_model() or ""
        except Exception:  # noqa: BLE001
            model_id = ""
    model_id = _norm_model_id(model_id)
    # Prompt 资产（D1-2）：系统提示词按当前请求用户分桶解析（可命中灰度版本），
    # 版本进入图缓存键 —— 切版本/回滚后旧图不会被继续复用（最多缓存两套变体）。
    from src.prompts import store as _prompts
    _bucket = _prompts.current_bucket()
    _base = _prompts.resolve_prompt("system.base", _bucket)
    _base_sig = f"v{_base['version']}:{_base['channel']}"
    _key = (tier, effort, provider.key() if provider is not None else "",
            model_id, _base_sig)
    if _key in _graphs:
        return _graphs[_key]

    from deepagents import create_deep_agent
    from src.session.checkpointer import get_checkpointer

    import datetime as _dt
    system = (_base.get("content") or BASE_SYSTEM_PROMPT).replace(
        "{CURRENT_DATE}", _dt.datetime.now().strftime("%Y-%m-%d"))

    checkpointer, _kind = await get_checkpointer()

    tools = await tools_for_tier(tier)

    # P6：子智能体装配。registry 里用一个同名零工具的占位规格顶掉默认的
    # general-purpose 子智能体 —— 默认那个会自动拿到主智能体的全部工具
    # （graph.py:837-841），等于把刚摘掉的权限又从后门塞回去。
    from src.agent.subagents import registry
    subagents = await registry.specs_for_tier(tier)
    extra: Dict[str, Any] = {}
    if registry.enabled():
        extra["subagents"] = subagents

    # 超出上限时淘汰最早插入的一张图（顺序字典天然按插入序）
    while len(_graphs) >= _GRAPH_CACHE_MAX:
        _graphs.pop(next(iter(_graphs)))
    graph = create_deep_agent(
        model=build_model(tier, effort, provider, model_id),
        system_prompt=system,
        tools=tools,
        middleware=build_middleware(),
        skills=_skills_dir(),
        checkpointer=checkpointer,
        **extra,
    )
    _graphs[_key] = graph
    logger.info(f"[agent] 已装配图：tier={tier} effort={effort or '默认'} "
                f"tools={len(tools)} subagents={[s['name'] for s in subagents]}")
    # 子智能体各拿到哪些工具必须留痕：权限裁剪一旦被第三方升级悄悄改回去，
    # 行为上完全正常，只有这份清单能暴露（见 registry.audit 的说明）。
    for row in registry.audit(subagents):
        logger.info(f"[agent]   subagent {row['name']}: "
                    f"{row['n_tools']} 个工具 {row['tools']}")
    for leak in registry.privilege_leak(subagents):
        logger.warning(f"[agent] 权限自检未通过：{leak}")
    return graph


# ---------------------------------------------------------------------------
# 档位引导语（不是分类结果，只是给模型的先验）
# ---------------------------------------------------------------------------
# D1-2：档位引导语也已资产化，正文与内置默认见 src/prompts/builtin.py 的
# TIER_GUIDANCE / TIER_GUIDANCE_PREFETCH；每次请求由 compose_input() 按当前
# 生效版本（production / 灰度命中的 canary）解析，不再读模块常量。


def dedup_history(history: List[Dict[str, str]], query: str) -> List[Dict[str, str]]:
    """去掉 history 末尾与「本轮提问」重复的 user 消息。

    为什么需要：service/stream 先落库 user 消息、再取 recent_turns，历史末尾
    天然已包含本轮提问；run_agent 末尾还会把本轮提问（含预检索/引导语）作为最后
    一条 HumanMessage 追加 —— 不去重模型会看到同一个问题两遍（浪费 token，
    逐字重复的提问还容易诱发模型复读/重复作答）。截断过的历史同样要认：
    recent_turns 的超长截断格式是 ``前 msg_chars 字 + " …（已截断）"``。
    """
    out = list(history or [])
    q = (query or "").strip()
    if not q:
        return out
    while out and out[-1].get("role") == "user":
        content = (out[-1].get("content") or "").strip()
        truncated = content.endswith("（已截断）") and content.startswith(q[:200])
        if content == q or truncated:
            out.pop()
        else:
            break
    return out


def compose_input(query: str, tier: str, prefetch: Optional[Dict[str, Any]] = None,
                  bucket: Optional[str] = None) -> str:
    """拼装本轮输入：提问（+ 预检索片段）+ 当前生效版本的档位引导语。

    D1-2：引导语从 Prompt 资产库解析（按用户分桶可命中灰度版本）；DB 不可用/未知档位
    时解析器回落内置默认/空串，行为与资产化之前一致（direct 档无引导语）。
    """
    from src.prompts import store as _prompts
    if bucket is None:
        bucket = _prompts.current_bucket()
    if prefetch and prefetch.get("block"):
        pk = f"tier_prefetch.{tier}"
        key = pk if pk in _prompts.PROMPT_KEYS else f"tier.{tier}"
        g = _prompts.resolve_prompt(key, bucket).get("content") or ""
        body = f"{query}\n\n{prefetch['block']}"
        return f"{body}\n\n{g}" if g else body
    g = _prompts.resolve_prompt(f"tier.{tier}", bucket).get("content") or ""
    return f"{query}\n\n{g}" if g else query


# ---------------------------------------------------------------------------
# 执行（产出事件流）
# ---------------------------------------------------------------------------
def recursion_limit() -> int:
    """图递归上限（首跑与续跑共用同一环境变量、同一默认值，保证行为一致）。"""
    return int(os.getenv("MJ_RECURSION_LIMIT", "80"))


async def _stream_graph(graph: Any, stream_input: Any,
                        config: Dict[str, Any],
                        initial_text: str = "",
                        start_ts: Optional[float] = None,
                        base_stats: Optional[Dict[str, Any]] = None,
                        ) -> AsyncIterator[Dict[str, Any]]:
    """把图的 astream 事件流转成平台事件协议（token/tool/error/done）。

    这是「首跑」与「续跑」共用的唯一解析路径（P-4 正式集成后，续跑不再复制一份）。

    :param stream_input: 首跑传 ``{"messages": [...]}``，续跑传 ``None``
        （LangGraph 约定：None = 从最后一个 checkpoint 继续，messages = 新一轮）。
        **这一个参数就是「续跑」与「新一轮」的全部区别**，调用方必须显式表态。
    :param initial_text: 续跑前已经生成过的文本。只在本次没有产出任何新 AI 文本时兜底，
        不参与拼接（拼接会和本次重新生成的内容重复）。首跑传空串即可。
    """
    import time as _time
    from langchain_core.messages import AIMessageChunk

    # 轻量运行摘要（可观测性）：首字延迟 / 模型轮次 / 工具调用次数。
    # 不依赖外部 trace 系统，直接随 done 事件回流到 meta，前端可展示。
    _t_enter = start_ts if start_ts is not None else _time.time()
    _ttft_ms: Optional[int] = None
    _msg_ids: set = set()
    _tool_calls = 0

    final_text = ""
    # 只保留**最后一条** AI 消息的文本。
    # 一轮 ReAct 里模型会先吐一段"我将：1. 检索…"再调工具，检索完再吐最终答案。
    # 不加区分地全拼起来，最终答案里就会混进这段中间自白（实测踩到）。
    # AIMessageChunk.id 在同一条消息的各分片间不变、跨消息必变，正好用作分段依据。
    last_msg_id: Optional[str] = None
    # 流式 tool_call 是分片的：name 只在首片出现，后续分片 name 为空、
    # index 相同。不去重会向前端推一堆空名事件，UI 上表现为"工具名一闪而过"。
    seen_tool_calls: set = set()
    # token 计量：OpenAI 兼容端的 usage 只在**最后一个分片**出现
    # （stream_options.include_usage）。绝不能累加 —— 上游给的若是累计值，
    # 累加会直接翻倍，数字就假了。取最后一个非空值是两种情况下都安全的做法。
    usage_seen: Dict[str, int] = {}
    try:
        async for chunk in graph.astream(stream_input, config=config,
                                         stream_mode="messages"):
            msg, meta = chunk if isinstance(chunk, tuple) else (chunk, {})
            node = (meta or {}).get("langgraph_node", "")

            if isinstance(msg, AIMessageChunk):
                mid = getattr(msg, "id", None)
                if mid:
                    _msg_ids.add(mid)
                if mid and mid != last_msg_id:
                    last_msg_id = mid
                    final_text = ""

                text = getattr(msg, "content", "") or ""
                if isinstance(text, list):      # 多模态内容块
                    text = "".join(
                        p.get("text", "") for p in text
                        if isinstance(p, dict) and p.get("type") == "text")
                if text:
                    if _ttft_ms is None:
                        _ttft_ms = max(0, int((_time.time() - _t_enter) * 1000))
                    final_text += text
                    yield {"type": "token", "text": text}

                um = getattr(msg, "usage_metadata", None)
                if um:
                    cand = {k: int(v) for k, v in dict(um).items()
                            if isinstance(v, (int, float)) and v}
                    if cand:
                        usage_seen = cand

                for tc in getattr(msg, "tool_calls", None) or []:
                    name = tc.get("name", "")
                    if not name:
                        continue
                    # 🔴 去重键必须带消息 id：index 是「单条 AIMessage 内」的工具序号，
                    #    跨消息会重复从 0 开始；只用 index 会把第二轮调用的同名工具吞掉
                    #    （表现为 tools_used/前端进度缺第二次工具调用）。
                    key = (mid, tc.get("index", name))
                    if key in seen_tool_calls:
                        continue
                    seen_tool_calls.add(key)
                    _tool_calls += 1
                    logger.info("[agent] tool_call name=%s node=%s", name, node)
                    yield {"type": "tool", "name": name,
                           "args": tc.get("args", {}), "node": node}

    except Exception as e:
        yield {"type": "error", "error": f"{type(e).__name__}: {e}"}
        return

    content = final_text or initial_text
    if not content:
        content = "（模型未返回内容）"
    stats: Dict[str, Any] = dict(base_stats or {})
    stats.update({
        "model_rounds": len(_msg_ids) if _msg_ids else (1 if final_text else 0),
        "tool_calls": _tool_calls,
        "ttft_ms": _ttft_ms if _ttft_ms is not None else 0,
    })
    yield {"type": "done", "content": content, "usage": usage_seen,
           "stats": stats}


async def run_agent(query: str, history: List[Dict[str, str]], tier: str,
                    thread_id: str, provider: Any = None
                    ) -> AsyncIterator[Dict[str, Any]]:
    """
    异步产出事件：{"type": "token"|"tool"|"done"|"error", ...}

    为什么做成事件流而不是等跑完再返回：
    旧项目的调研要 165~186s 且全程只在节点边界推事件，中间几十秒完全黑屏。
    有了 token 级事件，用户"感知延迟"会大幅下降（P3 再把它接到前端）。
    """
    import time as _time
    from langchain_core.messages import HumanMessage

    _t_agent = _time.time()
    _prefetch_ms = 0

    # effort（推理强度）从 ContextVar 读取 —— run_agent 不接收 effort 参数，
    # 避免改 executor/service 的调用链；请求边界已在 bind() 时 set 好。
    # 空串 = 用户没选，走模型默认（high）。
    from src import context as _ctx
    _effort = _ctx.get_effort() or ""
    _model = _ctx.get_model() or ""
    # auto 简单问题快路径（默认模型太慢时省延迟；显式选模型/复杂问题/备用链路不受影响）
    _model = resolve_effective_model(tier, _model, query, provider)

    # 能力边界前置门控：越权写操作 / 外部事务（订票、发邮件、打印）在**进图之前**拒掉。
    # 为什么不在出口改：流式已经把错误内容吐给用户了，且模型已经烧掉一轮工具调用。
    # 为什么不用 prompt 兜：prompt 是软约束，实测仍会"先查一次、查不到再编一个"。
    # 放在 get_graph 之前 —— 拒答不需要建图，也就不会加载工具、不会产生任何 token。
    from src.capabilities import capability_gate as _gate
    _refusal = _gate.preflight(query)
    if _refusal:
        yield {"type": "token", "text": _refusal}
        yield {"type": "done", "content": _refusal, "usage": {},
               "stats": {"model_rounds": 0, "tool_calls": 0, "ttft_ms": 0,
                         "prefetch_ms": 0}}
        return

    # provider 非空 = 走备用供应商（由 executor 在主链路不可用时传入）
    graph = await get_graph(tier, _effort, provider, _model)

    messages = []
    # P-1：长期记忆注入。放在 history 最前面，作为一条带标记的"上下文提示"，
    # 而不是 system prompt（system 是档位相关的，记忆是用户相关的，两者正交）。
    # 用 ContextVar 拿 user_id —— run_agent 本身不接收 user_id 参数，
    # 避免改 executor/service 的调用链；请求边界已在 bind() 时 set 好。
    # 记忆是"增强"不是"必需"：读取失败、为空都静默跳过，绝不阻塞主链路。
    _uid = ""
    try:
        from src import context as _ctx
        from src.agent import memory as _mem
        _uid = _ctx.get_user_id() or ""
        if _uid:
            # P2：org 级记忆按部门隔离——取当前用户部门传给检索
            _dept = ""
            try:
                from src.db import repo as _repo
                _u = _repo.get_user_by_id(_uid)
                _dept = (_u or {}).get("dept_id") or ""
            except Exception:      # noqa: BLE001 取不到就按「无部门」，只看全组织记忆
                pass
            _block = await _mem.inject_memories(_uid, query=query, dept_id=_dept)
            if _block:
                messages.append(HumanMessage(content=_block))
    except Exception:   # noqa: BLE001 记忆注入失败不致命
        pass
    for h in dedup_history(history, query):
        if h.get("role") == "user":
            messages.append(HumanMessage(content=h.get("content", "")))
        else:
            from langchain_core.messages import AIMessage
            messages.append(AIMessage(content=h.get("content", "")))
    # KB-first：auto/rag 档进图前确定性预检索一次（命中才注入，未命中走原流程）。
    # 放在能力门控、记忆、历史之后，只影响本轮提问的组装，不改动图结构。
    # 多轮追问：带上一轮的 question / sources，短追问合并上一轮问题检索，
    # 仍未命中时沿用上一轮证据（见 kb_prefetch.prefetch）。
    _pf = None
    if tier in ("auto", "rag"):
        _previous: Optional[Dict[str, Any]] = None
        if _uid:
            try:
                from src import context as _ctx
                from src.db import repo as _repo
                _sid = _ctx.get_session_id() or ""
                if _sid:
                    _previous = _repo.previous_turn(_uid, _sid)
            except Exception as e:  # noqa: BLE001 上一轮上下文读取失败不影响主链路
                logger.debug(f"[agent] 读取上一轮证据失败（按无上下文处理）: {type(e).__name__}: {e}")
        _pt = _time.time()
        try:
            from src.routing import kb_prefetch as _kb_pf
            _pf = await _kb_pf.prefetch(query, tier, previous=_previous)
        except Exception as e:  # noqa: BLE001 预检索失败不能拖垮主链路
            logger.warning(f"[agent] 知识库预检索异常（降级原流程）: {type(e).__name__}: {e}")
        _prefetch_ms = max(0, int((_time.time() - _pt) * 1000))
    messages.append(HumanMessage(content=compose_input(query, tier, prefetch=_pf)))

    config = {
        "configurable": {"thread_id": thread_id},
        "recursion_limit": recursion_limit(),
    }

    # 首跑：塞完整 messages（记忆 + 历史 + 档位引导语 + 本轮提问）。
    # 事件解析统一走 _stream_graph（与续跑共用同一条路径，P-4 正式集成）。
    # Prompt 版本留痕（D1-2）：本轮实际用到的 prompt 版本随 stats → meta 落库。
    try:
        from src.prompts import store as _prompts
        _prompt_versions = _prompts.prompt_info(tier, _uid or None)
    except Exception:      # noqa: BLE001 留痕失败不影响主链路
        _prompt_versions = {}
    async for ev in _stream_graph(graph, {"messages": messages}, config,
                                  start_ts=_t_agent,
                                  base_stats={"prefetch_ms": _prefetch_ms,
                                              "prompt_versions": _prompt_versions}):
        yield ev
