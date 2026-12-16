"""
明辨平台 · API（P1：身份与会话层）

相对旧项目 api/server_v3.py 的关键改动：
1. **所有业务接口必须登录**：current_user 依赖，不传 Key 直接 401
2. **session_id 由服务端生成**：客户端再也指定不了会话，也猜不到别人的
3. **文件按 user 隔离**：下载走 file_id + 归属校验，不再接受客户端传绝对路径
4. **CORS 可配置**：不再写死 "*"，生产用 MJ_CORS_ORIGINS 指定来源
5. **四档路由**：/v1/tiers 列出档位，发消息时可手动指定 tier 覆盖自动判断
"""

from __future__ import annotations

import asyncio
import datetime as dt
import os
from pathlib import Path
from typing import Any, Dict, List, Optional

from fastapi import Depends, FastAPI, File, Form, HTTPException, UploadFile, status
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import (FileResponse, JSONResponse, Response,
                               StreamingResponse)
from pydantic import BaseModel, Field

from src import __version__
from src.api.ratelimit import rate_limit
from src.api.quota import (app_quota_state, check_quota, org_quota_state,
                           quota_state, KINDS)
from src.api.security import build_security_headers, is_https_request
from src.api.tenant import tenant_scope
from src.cache import health as cache_health
from src.cache import rate_remaining
from src.config import settings
from src.db import engine as dbeng
from src.db import repo
from src.governance import budget as budget_mod
from src.identity import app_scope, auth, keys
from src.identity.namespace import make_thread_id, storage_dir
from src.llm import model_catalog
from src.routing.tiers import ALL_TIERS, AUTO, RESEARCH, TIER_META, resolve_tier
from src.session import checkpointer, service, stream
from src.tasks import dispatch as tasks

from src.observe.logging_setup import configure_logging, get_logger
from src.observe import metrics as _metrics

logger = get_logger(__name__)

WEB_DIR = Path(__file__).resolve().parents[1] / "web"

app = FastAPI(title="明辨平台", version=__version__,
              description="P1 身份与会话层 + P2 执行核 + P3 异步任务/缓存/限流")


# ---------------------------------------------------------------------------
# Prometheus 监控（P5）：/metrics 供抓取 + HTTP 指标中间件
# ---------------------------------------------------------------------------
@app.get("/metrics", include_in_schema=False)
def metrics_endpoint():
    from prometheus_client import CONTENT_TYPE_LATEST, generate_latest
    return Response(content=generate_latest(), media_type=CONTENT_TYPE_LATEST)


@app.middleware("http")
async def _metrics_mw(request, call_next):
    """记录 HTTP 请求数/延迟。path 用「路由模板」而非真实路径，避免路径参数导致 label 爆炸。"""
    import time
    t0 = time.time()
    try:
        resp = await call_next(request)
    except Exception:
        _metrics.HTTP_REQUESTS.labels(request.method, "/error", "500").inc()
        raise
    route = request.scope.get("route")
    path = getattr(route, "path", None) or request.url.path
    dur = time.time() - t0
    _metrics.HTTP_REQUESTS.labels(request.method, path, str(resp.status_code)).inc()
    _metrics.HTTP_DURATION.labels(path).observe(dur)
    return resp


def _cors_policy():
    """
    CORS 决策（抽成纯函数是为了能单测 —— 安全策略不该只能靠"起服务看一眼"验证）。

    返回 (origins, allow_credentials, log_level, log_msg)。

    关键修正（原 🟡 风险项）：生产环境必须显式声明来源。
    MJ_ENV=production 且没配 MJ_CORS_ORIGINS 时，旧行为是**静默放行所有来源**
    （fail-open）—— 等于把接口裸奔在公网上，而且因为"能跑"，永远不会被发现。
    现在改成 fail-closed：拒绝一切跨源请求。
    """
    prod = (os.getenv("MJ_ENV") or "").strip().lower() in ("prod", "production")

    if settings.cors_origins != ["*"]:
        return settings.cors_origins, True, None, ""
    if prod:
        return [], False, "error", ("MJ_ENV=production 但未配置 MJ_CORS_ORIGINS："
                                    "已按 fail-closed 拒绝所有跨源请求"
                                    "（设置 MJ_CORS_ORIGINS 后重启生效）")
    # 开发/内网：放行，但必须留痕
    return ["*"], False, "warning", ("未配置 MJ_CORS_ORIGINS，当前放行所有来源"
                                     "（生产环境请显式配置）")


_origins, _allow_cred, _lvl, _msg = _cors_policy()
if _lvl:
    getattr(logger, _lvl)(_msg)

# CORS 方法与请求头按前端实际使用收敛（least privilege）：
# 同源请求不触发预检、不受影响；只有显式白名单来源的跨源调用才受这里约束。
# 这是 2026-12-16 安全加固的一部分：原来 allow_methods/allow_headers 都是 ["*"]。
CORS_ALLOW_METHODS = ["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"]
CORS_ALLOW_HEADERS = ["Authorization", "Content-Type", "X-API-Key",
                      "X-Admin-Token", "X-Org-Id"]
app.add_middleware(CORSMiddleware, allow_origins=_origins,
                   allow_credentials=_allow_cred,
                   allow_methods=CORS_ALLOW_METHODS,
                   allow_headers=CORS_ALLOW_HEADERS)


@app.middleware("http")
async def _security_headers_mw(request, call_next):
    """给所有响应注入安全响应头（策略与理由见 src/api/security.py）。

    放在 CORS 中间件之后注册（Starlette 后注册者在外层）：预检响应也能带安全头；
    用 setdefault 不覆盖业务自己设置的头（如 SSE 的 Cache-Control: no-cache）。
    """
    resp = await call_next(request)
    https = is_https_request(request.url.scheme,
                             request.headers.get("x-forwarded-proto", ""))
    for k, v in build_security_headers(request.url.path, https=https).items():
        resp.headers.setdefault(k, v)
    return resp


# ---------------------------------------------------------------------------
# 序列化辅助
# ---------------------------------------------------------------------------
def _ser(row: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    if row is None:
        return None
    out = {}
    for k, v in row.items():
        if isinstance(v, dt.datetime):
            out[k] = v.isoformat()
        else:
            out[k] = v
    return out


def _ser_all(rows: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    return [_ser(r) for r in rows if r is not None]


def _public_user(row: Dict[str, Any]) -> Dict[str, Any]:
    """
    对外返回的用户信息，**必须剔除 api_key_hash**。

    密钥哈希虽然不是明文，但把它返回给客户端毫无必要，
    只会给离线爆破提供一个可验证的目标（拿到哈希就能本地反复试）。
    最小暴露原则：客户端只需要 id / name / role / status / key 前缀。
    """
    out = _ser(row) or {}
    out.pop("api_key_hash", None)
    # 轮换宽限期内的旧 key 哈希同样不能外泄（与主 key 哈希同性质）
    out.pop("prev_key_hash", None)
    # 请求上下文注入的内部键（_app / _app_id 等）不进对外响应
    for _k in [k for k in out if str(k).startswith("_")]:
        out.pop(_k, None)
    return out


# ---------------------------------------------------------------------------
# 启动
# ---------------------------------------------------------------------------
@app.on_event("startup")
async def on_startup() -> None:
    # 幂等。放这里而不是模块顶部：uvicorn --reload 会重复 import，
    # 而 MJ_LOG_LEVEL 只有在真正启动时读一次才符合直觉。
    configure_logging()
    dbeng.init_db()
    await checkpointer.get_checkpointer()
    logger.info(f"{settings.app_name} {__version__} "
                f"| db={settings.db_url.split('://')[0]} "
                f"| checkpointer={checkpointer.kind()}")

    # 🔴 匿名访问 fail-closed：生产环境绝不允许 MJ_ALLOW_ANONYMOUS=1。
    # 一开 = 所有不带 Key 的请求落到同一个 u_anonymous，全量数据互见。
    # 不能靠注释提醒（auth.py 里已经写过"生产绝不能开"，但还是有误开风险），
    # 必须在启动时硬拦截。想调试请用 MJ_ENV=dev。
    prod = (os.getenv("MJ_ENV") or "").strip().lower() in ("prod", "production")
    if prod and settings.allow_anonymous:
        raise RuntimeError(
            "MJ_ENV=production 不允许 MJ_ALLOW_ANONYMOUS=1："
            "匿名模式下所有请求共享 u_anonymous，数据互相可见，"
            "这是多租户隔离的硬缺口。请关闭匿名开关或改用 dev 环境。"
        )

    # 断点恢复能力（正式集成，P-4）：把 /v1/resume/* 路由与后台回收器挂到本 app 上。
    # install 幂等（重复调用不会重复挂路由），uvicorn --reload 下安全。
    # 🔴 这里在 startup 事件**派发中**调用，所以回收器直接**内联启动**，
    #    不依赖事件再触发一次（install 只挂路由，不注册事件）。
    # 用 MJ_REAPER_ENABLED=0 可只关自动回收器；要整体关断点恢复，删下面这段即可。
    from src.resume.install import install as _install_resume
    _install_resume(app)
    from src.resume import config as _rcfg
    from src.resume import reaper as _reaper
    from src.resume import store as _rstore
    _rstore.ensure()
    if _rcfg.REAPER_ENABLED:
        # 🔴 不能 await！reaper.start() 是**同步函数**（def 不是 async def），
        #    内部用 asyncio.ensure_future 把无限循环 _loop 注册到事件循环后
        #    立即返回 Task。若写 await _reaper.start()，等于 await 一个永不完结的
        #    循环 Task，on_startup 会永久阻塞，uvicorn 永远不监听 8000 ——
        #    表现为「日志停在 reaper 启动、health 一直 starting、端口连不上」。
        #    （2026-11-03 服务器端到端部署实测踩到，本地 MJ_REAPER_ENABLED=0 恰好绕开）
        _reaper.start()
    else:
        logger.info("[resume] 续跑模块已挂载，自动回收器关闭（MJ_REAPER_ENABLED=0）")

    # 启动预热（后台，不阻塞监听）：memory embedding 权重 + direct/auto 两张图。
    # 不预热的话，容器重启后的第一个请求要额外扛 3~6 秒（实测首问 6s、热态 1s）。
    # 测试环境（pytest 的 TestClient）不预热：避免每个用例都去加载模型/起 MCP。
    if os.getenv("MJ_WARMUP", "1") != "0" and not os.getenv("PYTEST_CURRENT_TEST"):
        try:
            app.state.warmup_task = asyncio.create_task(_warmup_runtime())
        except Exception as e:  # noqa: BLE001
            logger.warning(f"[warmup] 启动预热任务创建失败（忽略）: {type(e).__name__}: {e}")


async def _warmup_runtime() -> None:
    """后台预热：内存 embedding + 默认 direct/auto 图（失败全部静默，不影响服务）。"""
    import time as _t
    t0 = _t.time()
    try:
        from src.agent import embedding
        ok = await asyncio.to_thread(embedding.warm)
        logger.info(f"[warmup] memory embedding 预热完成 ok={ok} ({_t.time()-t0:.1f}s)")
    except Exception as e:  # noqa: BLE001
        logger.warning(f"[warmup] embedding 预热失败（忽略）: {type(e).__name__}: {e}")
    try:
        from src.agent import core
        for tier, mid in (("direct", ""), ("auto", ""),
                          ("auto", core.FAST_MODEL_SENTINEL)):
            try:
                await core.get_graph(tier, model_id=mid)
            except Exception as e:  # noqa: BLE001
                logger.warning(f"[warmup] {tier}/{mid or 'default'} 图预热失败（忽略）: {type(e).__name__}: {e}")
        logger.info(f"[warmup] 图预热完成 ({_t.time()-t0:.1f}s)")
    except Exception as e:  # noqa: BLE001
        logger.warning(f"[warmup] 图预热失败（忽略）: {type(e).__name__}: {e}")


# ---------------------------------------------------------------------------
# 元信息
# ---------------------------------------------------------------------------
@app.on_event("shutdown")
async def on_shutdown() -> None:
    await checkpointer.close()
    # 不关的话 stdio 子进程会变成孤儿进程，重启几次机器上就堆一堆 python
    try:
        from src.mcp_client.client import close_all
        close_all()
    except Exception:
        pass
    # 断点恢复回收器收尾：等已派发的续跑收干净再退出（见 reaper.stop 说明）
    try:
        from src.resume import reaper as _reaper
        await _reaper.stop()
    except Exception:
        pass


@app.get("/v1/mcp/tools")
async def list_mcp_tools(user: Dict = Depends(auth.current_user)):
    """列出当前挂载的 MCP 工具（排障用：确认到底挂上了几个、哪些是写操作）。"""
    try:
        from src.mcp_client.client import available_tools
        specs = await available_tools()
    except Exception as e:
        return {"tools": [], "error": f"{type(e).__name__}: {e}"}
    return {"count": len(specs), "tools": [
        {"name": s.name, "server": s.server, "read_only": s.read_only,
         "description": (s.description or "")[:200]} for s in specs]}


@app.get("/health")
async def health():
    ch = cache_health()
    # Langfuse 的客户端是惰性的：这里主动探一次，是为了让 /health 能报出
    # "配了 Key 但连不上" 这种情况 —— 不探的话永远显示 on，排障时反而误导。
    from src.observe import tracing
    lf = tracing.health()
    # MCP 如实上报：server 起不来就是 tools=0，不假装挂上了
    try:
        from src.mcp_client.client import status as mcp_status
        mcp = await mcp_status()
    except Exception as e:
        mcp = {"enabled": False, "tools": 0, "error": f"{type(e).__name__}: {e}"}

    # P7：知识库 HTTP 通道探活（不配就是 off，连不上就是 down）
    try:
        from src.capabilities import agentic_rag
        rag_health = (await agentic_rag.health()) if agentic_rag.available() \
            else {"ok": False, "channel": "off", "reason": "未配置 MJ_AGENTIC_RAG_URL"}
    except Exception as e:
        rag_health = {"ok": False, "channel": "http", "error": f"{type(e).__name__}: {e}"}
    # P9：模型熔断状态。开闸时必须能在 /health 看见 ——
    # 否则"为什么全都快速失败"只能靠猜。
    try:
        from src.llm import resilience
        cb = resilience.health()
    except Exception as e:                  # noqa: BLE001
        cb = {"llm_circuit": "error", "error": f"{type(e).__name__}: {e}"}
    return {
        "status": "ok",
        "service": "mingjian-platform",
        "version": __version__,
        "phase": "中台化 P1-P6",
        "db": settings.db_url.split("://")[0],
        "checkpointer": checkpointer.kind(),
        "llm_ready": bool(settings.llm_api_key and settings.llm_base_url),
        "tiers": ALL_TIERS,
        "anonymous_allowed": settings.allow_anonymous,
        # P3 三项如实上报：没配 Redis 就是 off，连不上就是 down，绝不粉饰
        "redis": ch["redis"],
        "cache": ch["cache"],
        "rate_limit": ch["rate_limit"],
        "async_mode": "eager" if settings.eager else "celery",
        "celery_broker": settings.broker_url.split("://")[0],
        "mcp": mcp.get("tools", 0),
        "mcp_detail": mcp,
        # P7：知识库两条通道如实上报。
        # 只报"工具数量"是不够的 —— 工具挂上了但服务 502 属于"看起来通了其实没通"，
        # 正是最难排的那类故障。所以这里主动探一次 HTTP 服务。
        "agentic_rag": rag_health,
        "llm_circuit": cb,
        # P4：子智能体动态注册的当前生效名单（含环境变量覆盖 + 禁用名单后的最终结果）。
        # 运维从这里一眼看到"实际装配了哪些能力"，而不是去猜代码里的默认值。
        "subagents": _subagents_health(),
        **lf,
    }


def _subagents_health() -> Dict[str, Any]:
    """子智能体装配的健康视图：总开关、生效名单、按档位派发清单。"""
    from src.agent.subagents import registry
    return {
        "enabled": registry.enabled(),
        "active": registry.enabled_subagents(),
        "by_tier": {t: registry.planned_for(t) for t in ALL_TIERS},
    }


@app.get("/v1/kb/status")
async def kb_status(user: Dict = Depends(auth.current_user)):
    """知识库接入状态（实时探活 MCP kb_stats + HTTP 健康检查）。"""
    from src.capabilities import kb_status as _kb
    return await _kb.collect()


@app.get("/v1/tiers")
async def list_tiers(user: Dict = Depends(auth.current_user)):
    """四档清单（供前端渲染切换器）。"""
    return {"tiers": [{"id": t, **TIER_META[t]} for t in ALL_TIERS], "auto": AUTO}


def _scan_skills() -> List[Dict[str, str]]:
    """
    扫描技能目录，解析每个 SKILL.md 的 YAML frontmatter 头几行。

    为什么不 import src.agent.core 来拿：那会把 deepagents 一并拉进 server 启动链路，
    为了渲染一个列表不值得。这里只读文件头 600 字符，name/version/description 都在前几行。
    """
    # WEB_DIR = <root>/src/web → 项目根是其上两级；skills 目录在项目根下
    skills_dir = Path(os.getenv("MJ_SKILLS_DIR",
                                str(WEB_DIR.parent.parent / "skills")))
    out: List[Dict[str, str]] = []
    if not skills_dir.is_dir():
        return out
    for d in sorted(skills_dir.iterdir()):
        f = d / "SKILL.md"
        if not f.is_file():
            continue
        item = {"id": d.name, "name": d.name, "version": "", "description": ""}
        try:
            head = f.read_text(encoding="utf-8", errors="ignore")[:800]
        except OSError:
            continue
        for line in head.splitlines():
            # 简单解析：只认 "field: value" 形式，frontmatter 的缩进行忽略
            stripped = line.strip()
            for field in ("name", "version", "description"):
                if stripped.startswith(f"{field}:"):
                    item[field] = stripped.split(":", 1)[1].strip()
        out.append(item)
    return out


def _check_model(model: Optional[str]) -> str:
    """模型 id 校验：空 / auto 视为默认（返回 ""），未知 id 直接 400。

    为什么在这里拦而不是丢给 service：异步分支下 service 不会被调用，
    非法模型会变成 worker 里的 500；入口拦成 400 才能让调用方看清是自己传错了。
    """
    mid = str(model or "").strip()
    if mid in ("", "auto"):
        return ""
    if not model_catalog.valid_id(mid):
        raise HTTPException(status.HTTP_400_BAD_REQUEST,
                            f"未知模型: {mid}（GET /v1/models 查看可选列表）")
    return mid


@app.get("/v1/models")
async def list_models(user: Dict = Depends(auth.current_user)):
    """可选模型目录（只返回公开描述，不含任何密钥）。ready=False 表示该供应商未配置 Key。"""
    return {"models": model_catalog.list_models(),
            "default": model_catalog.DEFAULT_ID}


@app.get("/v1/meta")
async def meta(user: Dict = Depends(auth.current_user)):
    """
    前端渲染所需的平台元信息：模型、技能、能力开关。

    全部**如实上报**：rag 未接入就是 False，检索没配 Key 就是 False，
    前端据此显示"未接入"而不是假装功能存在。
    """
    from src.capabilities.search import available as search_available

    redis_up = cache_health()["redis"] == "up"
    from src.observe import tracing
    return {
        "version": __version__,
        "phase": "P3",
        "model": {"main": settings.llm_model,
                  "fast": settings.llm_model_fast or settings.llm_model,
                  "default": model_catalog.DEFAULT_ID,
                  "options": model_catalog.list_models()},
        "context_turns": settings.context_turns,
        "skills": _scan_skills(),
        "features": {
            "web_search": search_available(),
            "files": True,
            "rag": False,        # P4 接入 Agentic RAG 后改 True
            "async_tasks": True,
            "cache": bool(redis_up and settings.cache_enabled),
            "rate_limit": bool(redis_up and settings.rate_enabled),
            "observability": tracing.enabled(),
        },
    }


@app.get("/v1/me")
async def me(user: Dict = Depends(auth.current_user)):
    out = {"user": _public_user(user), "usage": repo.usage_summary(user["id"]),
           "rate_remaining": round(rate_remaining(user["id"]), 2)}
    # 应用 Key 调用：返回应用身份与 scope（接入方自检「我是谁 / 能做什么」）
    app = user.get("_app")
    if isinstance(app, dict):
        out["app"] = {"id": app.get("id"), "name": app.get("name"),
                      "org_id": app.get("org_id") or None, "scopes": app.get("scopes"),
                      "key_id": app.get("key_id"), "key_label": app.get("key_label")}
    return out


# ---------------------------------------------------------------------------
# 用户管理（需管理员令牌）
# ---------------------------------------------------------------------------
class CreateUserIn(BaseModel):
    name: str = ""
    role: str = "user"


@app.post("/v1/users", dependencies=[Depends(auth.require_admin)])
async def create_user(body: CreateUserIn):
    """
    创建用户。返回的 api_key **只出现这一次**，之后系统里只有哈希。
    """
    res = repo.create_user(body.name, body.role)
    repo.add_audit(res["user"]["id"], "user_create", target=res["user"]["id"],
                   detail=f"name={body.name}, role={body.role}")
    return {"user": _public_user(res["user"]), "api_key": res["api_key"],
            "hint": "请立即保存此 Key，系统不再保存明文"}


@app.get("/v1/users", dependencies=[Depends(auth.require_admin)])
async def list_users():
    return {"users": [_public_user(u) for u in repo.list_users()]}


class RotateIn(BaseModel):
    user_id: str


@app.post("/v1/users/rotate-key", dependencies=[Depends(auth.require_admin)])
async def rotate_key(body: RotateIn):
    if repo.get_user_by_id(body.user_id) is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "用户不存在")
    plain = repo.rotate_api_key(body.user_id)
    repo.add_audit(body.user_id, "user_rotate_key", target=body.user_id,
                   detail="by=admin；旧 Key 进入宽限期")
    return {"user_id": body.user_id, "api_key": plain}


class UpdateUserIn(BaseModel):
    """用户字段部分更新（PATCH）：只改传入的字段。

    role / status / dept_id / secret_clearance 同时是鉴权输入：
      - role → Tool Gateway 工具白名单
      - secret_clearance / dept_id → ABAC 文档访问判定
      - status=disabled → get_user_by_key 立即拒签（该用户所有 Key 立刻 401）
    所以这里必须集中校验 + 落审计，且禁止把最后一个活跃管理员停用/降级。
    """
    name: Optional[str] = None
    role: Optional[str] = None
    status: Optional[str] = None
    dept_id: Optional[str] = None
    secret_clearance: Optional[int] = None
    # 租户配额 P7：个人每日配额覆盖（null=清除覆盖继承平台默认，0=不限制）
    quota_messages_per_day: Optional[int] = None
    quota_searches_per_day: Optional[int] = None


@app.patch("/v1/users/{user_id}", dependencies=[Depends(auth.require_admin)])
async def update_user(user_id: str, body: UpdateUserIn):
    cur = repo.get_user_by_id(user_id)
    if cur is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "用户不存在")
    raw = body.model_dump(exclude_unset=True)
    if not raw:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "没有可更新的字段")

    new: Dict[str, Any] = {}
    if "name" in raw:
        name = str(raw["name"] or "").strip()
        if not name or len(name) > 128:
            raise HTTPException(status.HTTP_400_BAD_REQUEST, "name 不能为空且不超过 128 字")
        new["name"] = name
    if "role" in raw:
        role = str(raw["role"] or "").strip()
        if role not in repo.USER_ROLES:
            raise HTTPException(status.HTTP_400_BAD_REQUEST,
                                "role 必须是 employee / manager / hr / admin 之一")
        new["role"] = role
    if "status" in raw:
        st = str(raw["status"] or "").strip()
        if st not in repo.USER_STATUSES:
            raise HTTPException(status.HTTP_400_BAD_REQUEST,
                                "status 必须是 active / disabled 之一")
        new["status"] = st
    if "dept_id" in raw:
        dept = str(raw["dept_id"] or "").strip()
        if len(dept) > 64:
            raise HTTPException(status.HTTP_400_BAD_REQUEST, "dept_id 不超过 64 字")
        new["dept_id"] = dept or None
    if "secret_clearance" in raw:
        try:
            lvl = int(raw["secret_clearance"])
        except (TypeError, ValueError):
            raise HTTPException(status.HTTP_400_BAD_REQUEST, "secret_clearance 必须是整数 1~3")
        if lvl < 1 or lvl > 3:
            raise HTTPException(status.HTTP_400_BAD_REQUEST, "secret_clearance 必须是 1~3")
        new["secret_clearance"] = lvl
    # 租户配额 P7：个人每日配额覆盖。显式 null = 清除覆盖（继承平台默认）；
    # 0 = 不限制；正整数 = 上限。只影响「个人层」，与组织共享池是两层独立限制。
    for qk in ("quota_messages_per_day", "quota_searches_per_day"):
        if qk not in raw:
            continue
        qv = raw[qk]
        if qv is None:
            new[qk] = None
            continue
        try:
            qv = int(qv)
        except (TypeError, ValueError):
            raise HTTPException(status.HTTP_400_BAD_REQUEST,
                                f"{qk} 必须是整数（0=不限制，null=继承平台默认）")
        if qv < 0 or qv > 1000000:
            raise HTTPException(status.HTTP_400_BAD_REQUEST,
                                f"{qk} 必须在 0~1000000 之间（0=不限制，null=继承平台默认）")
        new[qk] = qv

    # 防止锁死：目标是当前唯一活跃管理员，且本操作会撤销其管理员/活跃身份 → 拒绝
    was_active_admin = (cur.get("role") == "admin" and cur.get("status") == "active")
    will_be_active_admin = (
        (new.get("role", cur.get("role")) == "admin")
        and (new.get("status", cur.get("status")) == "active")
    )
    if was_active_admin and not will_be_active_admin and repo.count_active_admins() <= 1:
        raise HTTPException(status.HTTP_409_CONFLICT,
                            "不能停用或降级最后一个活跃管理员（否则管理后台将无人可用）")

    changed = {}
    for k, v in new.items():
        if cur.get(k) != v:
            changed[k] = [cur.get(k), v]
    if not changed:
        return {"user": _public_user(cur), "changed": {}}
    updated = repo.update_user(user_id, new)
    diff = "; ".join(f"{k}:{old}->{val}" for k, (old, val) in changed.items())
    repo.add_audit(user_id, "user_update", target=user_id, detail=f"by=admin; {diff}")
    return {"user": _public_user(updated), "changed": changed}


# ---------------------------------------------------------------------------
# 接入方 · 应用管理（D3-4，2026-12-16）
#
# 中台的接入单位是「应用」而不是人：财务系统 / 工单机器人 / 报表服务各自一把
# mj_app_ 前缀的独立 Key。应用 Key 解析后以 owner 用户身份访问其工作区，但：
#   - 凭证独立（多把 / label / 过期 / 宽限期轮换 / 吊销 / 最后使用时间）
#   - scope 最小权限（chat/files/usage/memory；管理类接口永远不对应用开放）
#   - 应用级每日配额（第三层，叠加组织共享池；不受 owner 个人配额限制）
#   - usage.app_id / tasks.app_id 归属 → 能回答「这个应用用了哪把 Key、
#     这个月调了多少、花了多少」
# 管理接口沿用平台既有口径：X-Admin-Token（与 /v1/users 同一套运营入口），
# 全部写操作落审计（app_create / app_update / app_delete / app_key_*）。
# ---------------------------------------------------------------------------
class AppCreateIn(BaseModel):
    name: str = Field(..., min_length=1, max_length=128)
    owner_id: str = Field(..., min_length=1)
    org_id: Optional[str] = None
    description: str = Field("", max_length=256)
    scopes: str = Field(app_scope.DEFAULT_SCOPES, max_length=128)
    quota_messages_per_day: Optional[int] = None
    quota_searches_per_day: Optional[int] = None
    # D5-6 成本中心：应用月度预算（NULL=不设；action: alert/downgrade/block）
    budget_cny: Optional[float] = None
    budget_tokens: Optional[int] = None
    budget_action: Optional[str] = None


class AppUpdateIn(BaseModel):
    name: Optional[str] = None
    description: Optional[str] = None
    org_id: Optional[str] = None
    scopes: Optional[str] = None
    status: Optional[str] = None
    quota_messages_per_day: Optional[int] = None
    quota_searches_per_day: Optional[int] = None
    budget_cny: Optional[float] = None
    budget_tokens: Optional[int] = None
    budget_action: Optional[str] = None


class AppKeyCreateIn(BaseModel):
    label: str = Field("", max_length=64)
    expires_in_days: Optional[int] = None


class AppKeyRotateIn(BaseModel):
    expires_in_days: Optional[int] = None
    grace_hours: Optional[int] = None


def _admin_audit(action: str, target: str, detail: str = "") -> None:
    """管理员令牌操作的审计（actor 取任一活跃管理员，detail 注 by=admin）。"""
    actor = repo.any_active_admin_id()
    if actor:
        repo.add_audit(actor, action, target=target, detail=f"by=admin; {detail}")


def _app_key_public(row: Dict[str, Any]) -> Dict[str, Any]:
    """应用 Key 对外视图：绝不返回 key_hash / prev_key_hash（与用户 Key 同一纪律）。"""
    out = _ser(row) or {}
    out.pop("key_hash", None)
    out.pop("prev_key_hash", None)
    return out


def _app_quota_field(field: str, val: Any) -> Optional[int]:
    if val is None:
        return None
    try:
        iv = int(val)
    except (TypeError, ValueError):
        raise HTTPException(status.HTTP_400_BAD_REQUEST,
                            f"{field} 必须是整数（0=不限制，null=继承平台默认）")
    if iv < 0 or iv > 10_000_000:
        raise HTTPException(status.HTTP_400_BAD_REQUEST,
                            f"{field} 必须在 0~10000000 之间（0=不限制）")
    return iv


def _app_ttl_field(field: str, val: Optional[int]) -> Optional[int]:
    if val is None:
        return None
    try:
        iv = int(val)
    except (TypeError, ValueError):
        raise HTTPException(status.HTTP_400_BAD_REQUEST, f"{field} 必须是整数")
    if iv < 0 or iv > 3650:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, f"{field} 必须在 0~3650 之间")
    return iv


def _app_cost_view(app_id: str, since_days: int = 30) -> Dict[str, Any]:
    """应用用量与成本视图：调用次数（按 kind）+ token 按模型 + 估算成本（同 /v1/cost 口径）。"""
    since_days = max(1, min(int(since_days), 365))
    by_kind = repo.app_usage_by_kind(app_id, since_days)
    per_model = repo.app_token_usage(app_id, since_days)
    ip = settings.llm_price_input_per_million
    op = settings.llm_price_output_per_million
    has_price = ip > 0 or op > 0
    total_input = total_output = 0
    by_model = []
    for model, bucket in per_model.items():
        it, ot = bucket["input_tokens"], bucket["output_tokens"]
        total_input += it
        total_output += ot
        entry = {"model": model, "input_tokens": it, "output_tokens": ot}
        if has_price:
            entry["cost"] = round((it * ip + ot * op) / 1_000_000, 6)
        by_model.append(entry)
    total_cost = (round((total_input * ip + total_output * op) / 1_000_000, 6)
                  if has_price else None)
    return {
        "since_days": since_days,
        "calls": {"messages": int(by_kind.get("message", 0)),
                  "searches": int(by_kind.get("tool:internet_search", 0)),
                  "uploads": int(by_kind.get("upload", 0))},
        "by_kind": by_kind,
        "totals": {"input_tokens": total_input, "output_tokens": total_output,
                   "cost": total_cost},
        "by_model": by_model,
    }


def _app_list_item(row: Dict[str, Any], counts: Dict[str, int]) -> Dict[str, Any]:
    app = _ser(row) or {}
    today = repo.usage_today_app(row["id"], KINDS)
    app["keys_count"] = counts.get(row["id"], 0)
    app["today"] = {"messages": int(today["message"]),
                    "searches": int(today["tool:internet_search"])}
    return app


@app.get("/v1/apps", dependencies=[Depends(auth.require_admin)])
async def apps_list():
    """全部接入应用（含 Key 数量与今日调用量）。"""
    rows = repo.list_apps()
    counts = repo.app_key_counts()
    items = [_app_list_item(r, counts) for r in rows]
    return {"count": len(items), "apps": items,
            "scope_catalog": app_scope.SCOPE_CATALOG}


@app.post("/v1/apps", dependencies=[Depends(auth.require_admin)])
async def apps_create(body: AppCreateIn):
    """创建接入应用。owner 是应用凭证背后的业务身份（数据隔离仍按 owner 的 user_id）。"""
    owner = repo.get_user_by_id(body.owner_id)
    if owner is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "拥有者用户不存在")
    if owner.get("status") != "active":
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "拥有者用户已停用，不能作为应用 owner")
    org_id = (body.org_id or "").strip() or None
    if org_id and repo.get_org_row(org_id) is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "组织不存在")
    try:
        scopes = app_scope.normalize_scopes(body.scopes)
    except ValueError as e:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, str(e))
    qm = _app_quota_field("quota_messages_per_day", body.quota_messages_per_day)
    qs = _app_quota_field("quota_searches_per_day", body.quota_searches_per_day)
    try:
        b_cny = _budget_cny(body.budget_cny)
        b_tok = _budget_tokens(body.budget_tokens)
        b_act = _budget_action(body.budget_action) if body.budget_action is not None else "alert"
    except ValueError as e:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, str(e))
    app = repo.create_app(body.name, body.owner_id, org_id=org_id,
                          description=body.description, scopes=scopes,
                          quota_messages_per_day=qm, quota_searches_per_day=qs,
                          budget_cny=b_cny, budget_tokens=b_tok, budget_action=b_act)
    _admin_audit("app_create", app["id"],
                 f"name={app['name']} owner={body.owner_id} org={org_id or '-'} scopes={scopes}")
    return {"app": _ser(app), "quota": app_quota_state(app),
            "budget": budget_mod.app_state(app)}


@app.get("/v1/apps/{app_id}", dependencies=[Depends(auth.require_admin)])
async def apps_detail(app_id: str):
    """应用详情：信息 + Key 列表（无哈希）+ 配额快照 + 近 30 天用量/成本。"""
    try:
        app = repo.get_app_or_raise(app_id)
    except repo.NotFound:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "应用不存在")
    keys = [_app_key_public(k) for k in repo.list_app_keys(app_id)]
    return {"app": _ser(app), "keys": keys, "quota": app_quota_state(app),
            "budget": budget_mod.app_state(app),
            "usage": _app_cost_view(app_id, 30)}


@app.patch("/v1/apps/{app_id}", dependencies=[Depends(auth.require_admin)])
async def apps_update(app_id: str, body: AppUpdateIn):
    """更新应用名称/描述/归属组织/scope/启停/应用级配额（部分更新）。"""
    try:
        cur = repo.get_app_or_raise(app_id)
    except repo.NotFound:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "应用不存在")
    raw = body.model_dump(exclude_unset=True)
    if not raw:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "没有可更新的字段")
    new: Dict[str, Any] = {}
    if "name" in raw:
        nm = str(raw["name"] or "").strip()
        if not nm or len(nm) > 128:
            raise HTTPException(status.HTTP_400_BAD_REQUEST, "name 不能为空且不超过 128 字")
        new["name"] = nm
    if "description" in raw:
        new["description"] = str(raw["description"] or "").strip()[:256]
    if "org_id" in raw:
        org_id = str(raw["org_id"] or "").strip() or None
        if org_id and repo.get_org_row(org_id) is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "组织不存在")
        new["org_id"] = org_id
    if "scopes" in raw:
        try:
            new["scopes"] = app_scope.normalize_scopes(raw["scopes"] or "")
        except ValueError as e:
            raise HTTPException(status.HTTP_400_BAD_REQUEST, str(e))
    if "status" in raw:
        st = str(raw["status"] or "").strip()
        if st not in repo.APP_STATUSES:
            raise HTTPException(status.HTTP_400_BAD_REQUEST, "status 必须是 active / disabled 之一")
        new["status"] = st
    for qk in ("quota_messages_per_day", "quota_searches_per_day"):
        if qk in raw:
            new[qk] = _app_quota_field(qk, raw[qk])
    # D5-6 成本中心：月度预算（显式 null 清除预算）
    budget_parsers = {"budget_cny": _budget_cny, "budget_tokens": _budget_tokens,
                      "budget_action": _budget_action}
    for bk, parser in budget_parsers.items():
        if bk in raw:
            try:
                new[bk] = parser(raw[bk])
            except ValueError as e:
                raise HTTPException(status.HTTP_400_BAD_REQUEST, str(e))
    changed = {k: [cur.get(k), v] for k, v in new.items() if cur.get(k) != v}
    updated = repo.update_app(app_id, new) if new else cur
    if changed:
        diff = "; ".join(f"{k}:{old}->{val}" for k, (old, val) in changed.items())
        _admin_audit("app_update", app_id, diff)
    return {"app": _ser(updated), "changed": changed, "quota": app_quota_state(updated),
            "budget": budget_mod.app_state(updated)}


@app.delete("/v1/apps/{app_id}", dependencies=[Depends(auth.require_admin)])
async def apps_delete(app_id: str):
    """删除应用（同时删除其全部 Key；usage/tasks 历史账本保留 app_id 不删）。"""
    row = repo.delete_app(app_id)
    if row is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "应用不存在")
    _admin_audit("app_delete", app_id, f"name={row.get('name')} owner={row.get('owner_id')}")
    return {"status": "deleted", "app_id": app_id}


@app.post("/v1/apps/{app_id}/keys", dependencies=[Depends(auth.require_admin)])
async def apps_create_key(app_id: str, body: AppKeyCreateIn):
    """为应用签发新 Key（mj_app_ 前缀）。明文只返回这一次，库里只存哈希。"""
    try:
        app = repo.get_app_or_raise(app_id)
    except repo.NotFound:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "应用不存在")
    if app.get("status") != "active":
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "应用已停用，不能签发 Key")
    ttl = _app_ttl_field("expires_in_days", body.expires_in_days)
    res = repo.create_app_key(app_id, body.label, ttl)
    kid = res["key"]["id"]
    _admin_audit("app_key_create", app_id,
                 f"key={kid} label={body.label or '-'} expires_in_days={ttl if ttl is not None else '默认'}")
    return {"api_key": res["api_key"], "key": _app_key_public(res["key"]),
            "note": "明文只显示这一次（服务端只存哈希）"}


@app.get("/v1/apps/{app_id}/keys", dependencies=[Depends(auth.require_admin)])
async def apps_list_keys(app_id: str):
    """应用的全部 Key（仅前缀/标签/状态/过期/最后使用时间；绝无明文与哈希）。"""
    try:
        repo.get_app_or_raise(app_id)
    except repo.NotFound:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "应用不存在")
    keys = [_app_key_public(k) for k in repo.list_app_keys(app_id)]
    return {"count": len(keys), "keys": keys}


@app.post("/v1/apps/{app_id}/keys/{key_id}/rotate",
          dependencies=[Depends(auth.require_admin)])
async def apps_rotate_key(app_id: str, key_id: str, body: AppKeyRotateIn):
    """轮换应用 Key：旧 Key 进入宽限期（默认 MJ_KEY_GRACE_HOURS），宽限期后可切流。"""
    try:
        repo.get_app_or_raise(app_id)
    except repo.NotFound:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "应用不存在")
    ttl = _app_ttl_field("expires_in_days", body.expires_in_days)
    grace = body.grace_hours
    if grace is not None:
        try:
            grace = int(grace)
        except (TypeError, ValueError):
            raise HTTPException(status.HTTP_400_BAD_REQUEST, "grace_hours 必须是整数")
        if grace < 0 or grace > 8760:
            raise HTTPException(status.HTTP_400_BAD_REQUEST, "grace_hours 必须在 0~8760 之间")
    try:
        plain = repo.rotate_app_key(app_id, key_id, ttl, grace)
    except repo.NotFound:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "应用 Key 不存在")
    except ValueError as e:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, str(e))
    _admin_audit("app_key_rotate", app_id,
                 f"key={key_id} grace_hours={grace if grace is not None else '默认'}")
    return {"api_key": plain,
            "key": _app_key_public(repo.get_app_key_row(app_id, key_id) or {}),
            "note": "明文只显示这一次；旧 Key 在宽限期内仍可用，之后自动失效"}


@app.delete("/v1/apps/{app_id}/keys/{key_id}", dependencies=[Depends(auth.require_admin)])
async def apps_revoke_key(app_id: str, key_id: str):
    """吊销应用 Key（立即失效，含宽限期旧 Key；记录保留可审计）。"""
    try:
        repo.get_app_or_raise(app_id)
        row = repo.revoke_app_key(app_id, key_id)
    except repo.NotFound as e:
        raise HTTPException(status.HTTP_404_NOT_FOUND, str(e))
    _admin_audit("app_key_revoke", app_id, f"key={key_id}")
    return {"status": "revoked", "key": _app_key_public(row)}


@app.get("/v1/apps/{app_id}/usage", dependencies=[Depends(auth.require_admin)])
async def apps_usage(app_id: str, since_days: int = 30):
    """应用用量与成本：调用次数（按 kind）、token 按模型、估算成本、配额快照。"""
    try:
        app = repo.get_app_or_raise(app_id)
    except repo.NotFound:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "应用不存在")
    return {"app_id": app_id, "name": app.get("name") or "",
            "quota": app_quota_state(app),
            "budget": budget_mod.app_state(app),
            "usage": _app_cost_view(app_id, since_days)}


@app.get("/v1/budgets", dependencies=[Depends(auth.require_admin)])
async def budgets_all():
    """成本中心总览：全部已配置预算的部门/应用 + 本月用量 + 阈值状态（管理员视图）。"""
    return budget_mod.all_budget_states()


@app.get("/v1/orgs/{org_id}/budgets")
async def org_budgets(org_id: str, user: Dict = Depends(auth.current_user)):
    """组织内部门预算 + 归属该组织的应用预算（费用敏感：仅 owner/admin 可看）。"""
    try:
        _require_org_admin(org_id, user["id"])
    except repo.Forbidden:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "仅 owner/admin 可查看组织预算")
    return budget_mod.org_budget_states(org_id)


# ---------------------------------------------------------------------------
# 内容安全与 PII 双向闸门运营视图（D8-9，仅管理员）
# 策略本身走环境变量（MJ_PII_* / MJ_CONTENT_* / MJ_MODERATION_*），这里只读：
# 让管理员能确认「线上现在到底生效的是什么策略、最近拦了什么」，且不回显词表明文。
# ---------------------------------------------------------------------------
@app.get("/v1/content-gate/config", dependencies=[Depends(auth.require_admin)])
async def content_gate_config():
    from src.governance import content as content_gate
    dirs = {}
    for d in ("input", "output"):
        pol = content_gate.policy(d)
        dirs[d] = {
            "pii_action": pol["pii"],
            "blocklist_terms": len(pol["blocklist"]),
            "blocklist_action": pol["blocklist_action"],
            "moderation_enabled": pol["moderation"],
        }
    return {
        "directions": dirs,
        "moderation": {
            "enabled": bool(settings.moderation_url),
            "timeout_sec": settings.moderation_timeout,
            "fail_open": settings.moderation_fail_open,
        },
        "note": "词表明文不回显；修改策略通过环境变量 MJ_PII_* / MJ_CONTENT_* / MJ_MODERATION_*",
    }


@app.get("/v1/content-gate/audit", dependencies=[Depends(auth.require_admin)])
async def content_gate_audit(limit: int = 50):
    """最近的闸门拦截记录（content_blocked：direction / reason / hits，无原文）。"""
    rows = repo.list_audit(action="content_blocked", limit=min(max(limit, 1), 500))
    return {"count": len(rows), "items": rows}


# ---------------------------------------------------------------------------
# Prompt 资产与发布（D1-2）：版本 / 灰度 / 回滚 + 审计
#
# 为什么是「资产」：提示词改一个词就影响全量回答；放进代码=每次变更都要发版，
# 没有灰度也没有回滚。这里把每个 prompt key 变成版本化资产：
#   draft（草稿，线上不可见）→ canary（按 user 分桶 1~99%）→ production（全量）
#   archived（历史版本，可重新 promote = 回滚）
# 生效口径：写操作清本进程解析缓存即时生效，多 worker ≤ MJ_PROMPT_CACHE_TTL(5s)；
# 灰度按 user_id 确定性分桶（同一用户不会在同一会话里来回切版本）。
# 每次回答的 meta.prompt_versions 记录本轮实际用到的版本与通道，可追溯可审计。
# ---------------------------------------------------------------------------
class PromptVersionIn(BaseModel):
    content: str = Field(..., min_length=1, max_length=20000)
    note: str = Field("", max_length=256)


class PromptCanaryIn(BaseModel):
    rollout_pct: int = Field(..., ge=1, le=99)


def _prompt_audit(action: str, key: str, detail: str) -> None:
    """Prompt 发布动作落审计（与 /v1/apps 共用 _admin_audit）。"""
    _admin_audit(action, key, detail)


def _prompt_err(e: Exception) -> HTTPException:
    if isinstance(e, KeyError):
        return HTTPException(status.HTTP_404_NOT_FOUND, str(e).strip("'\""))
    return HTTPException(status.HTTP_400_BAD_REQUEST, str(e))


@app.get("/v1/prompts", dependencies=[Depends(auth.require_admin)])
async def prompts_list():
    """所有 Prompt 资产摘要：当前生产版本 / 灰度版本 / 版本数。"""
    from src.prompts import store as prompt_store
    items = prompt_store.list_assets()
    return {"count": len(items), "prompts": items}


@app.get("/v1/prompts/{key}", dependencies=[Depends(auth.require_admin)])
async def prompt_detail(key: str):
    """单个 Prompt 资产的全部版本（含正文），供管理员审阅 / 对比。"""
    from src.prompts import store as prompt_store
    try:
        return {"prompt": prompt_store.get_asset(key)}
    except KeyError as e:
        raise HTTPException(status.HTTP_404_NOT_FOUND, str(e).strip("'\""))


@app.post("/v1/prompts/{key}/versions", dependencies=[Depends(auth.require_admin)])
async def prompt_create_version(key: str, body: PromptVersionIn):
    """新建草稿版本（不影响线上，需再 promote / canary 才生效）。"""
    from src.prompts import store as prompt_store
    try:
        out = prompt_store.create_version(key, body.content, body.note, created_by="admin")
    except (KeyError, ValueError) as e:
        raise _prompt_err(e)
    _prompt_audit("prompt_create", key, f"v{out['version']} note={body.note or '-'}")
    return {"status": "created", "version": out}


@app.post("/v1/prompts/{key}/versions/{version}/promote",
          dependencies=[Depends(auth.require_admin)])
async def prompt_promote(key: str, version: int):
    """把指定版本设为生产（全量生效）；也可用于把历史版本重新提回生产（回滚）。"""
    from src.prompts import store as prompt_store
    try:
        out = prompt_store.promote_version(key, version, created_by="admin")
    except (KeyError, ValueError) as e:
        raise _prompt_err(e)
    if out.get("changed"):
        _prompt_audit("prompt_promote", key,
                      f"v{out.get('from_version')}->v{out.get('version')}")
    return {"status": "promoted", **out}


@app.post("/v1/prompts/{key}/versions/{version}/canary",
          dependencies=[Depends(auth.require_admin)])
async def prompt_canary(key: str, version: int, body: PromptCanaryIn):
    """设置灰度版本与流量比例（1~99%，按 user_id 确定性分桶）。"""
    from src.prompts import store as prompt_store
    try:
        out = prompt_store.set_canary(key, version, body.rollout_pct, created_by="admin")
    except (KeyError, ValueError) as e:
        raise _prompt_err(e)
    _prompt_audit("prompt_canary", key, f"v{out['version']} rollout={out['rollout_pct']}%")
    return {"status": "canary", **out}


@app.post("/v1/prompts/{key}/rollback", dependencies=[Depends(auth.require_admin)])
async def prompt_rollback(key: str):
    """回滚：有灰度先停灰度；否则退回上一个更早的历史版本。"""
    from src.prompts import store as prompt_store
    try:
        out = prompt_store.rollback(key, created_by="admin")
    except (KeyError, ValueError) as e:
        raise _prompt_err(e)
    detail = (f"stop_canary v{out.get('removed_canary_version')}"
              if out.get("action") == "stop_canary"
              else f"v{out.get('from_version')}->v{out.get('version')}")
    _prompt_audit("prompt_rollback", key, detail)
    return {"status": "rolled_back", **out}


# ---------------------------------------------------------------------------
# 会话
# ---------------------------------------------------------------------------
class CreateSessionIn(BaseModel):
    title: str = "新对话"
    preferred_tier: str = AUTO


class UpdateSessionIn(BaseModel):
    title: Optional[str] = None
    status: Optional[str] = None
    preferred_tier: Optional[str] = None


class SendMessageIn(BaseModel):
    # 普通发送必填；重新生成时可省略（沿用已存储的 user 消息正文）
    content: Optional[str] = Field(None, max_length=20000)
    tier: Optional[str] = None      # 手动覆盖；不传则走自动
    # 推理强度（DeepSeek effort）：low / high / max。留空 = 模型默认（high）。
    effort: Optional[str] = None
    # 模型选择（model_catalog id）；留空/auto = 按档位走系统默认
    model: Optional[str] = None
    # 显式异步。字段名用 run_async（async 是 Python 关键字），
    # 但对外接受 "async" —— 前端/文档里写 async 更符合直觉。
    run_async: bool = Field(False, alias="async")
    # 重新生成：对指定 user 消息重新作答（不重复落 user 消息，旧回答被替换）
    regenerate_of: Optional[int] = None
    # 编辑重问：把指定 user 消息改为 content 后重新作答（旧回答及后续轮次被截断）
    edit_of: Optional[int] = None

    model_config = {"populate_by_name": True}


async def _prepare_message_request(user: Dict, session_id: str, body: SendMessageIn):
    """校验会话归属 → 解析实际提问（普通/重新生成/编辑重问）→ 校验档位模型 →
    输入闸门（D8-9：PII 脱敏 / 违规词表 / 外部审核）→ 落库变更。

    顺序很重要：档位/effort/model 校验与内容闸门必须在删除旧消息之前完成，
    否则一个非法档位名或一条会被拦截的输入会把用户的历史回答删掉再报错。
    返回 (sess, tier, query, effort, model, replay_message_id, gate_in)。
    replay_message_id 为 None 表示普通发送；否则表示复用该 user 消息（不重复落库）。
    """
    try:
        sess = repo.get_session(user["id"], session_id)
    except repo.NotFound:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "会话不存在")
    except repo.Forbidden:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "无权访问该会话")

    if body.regenerate_of is not None and body.edit_of is not None:
        raise HTTPException(status.HTTP_400_BAD_REQUEST,
                            "regenerate_of 与 edit_of 不能同时指定")

    replay_id: Optional[int] = None
    edit_content: Optional[str] = None
    if body.regenerate_of is not None or body.edit_of is not None:
        is_edit = body.edit_of is not None
        replay_id = int(body.edit_of if is_edit else body.regenerate_of)
        try:
            msg = repo.get_message(user["id"], replay_id)
        except repo.NotFound:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "消息不存在")
        except repo.Forbidden:
            raise HTTPException(status.HTTP_403_FORBIDDEN, "无权操作该消息")
        if msg["session_id"] != session_id:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "消息不存在")
        if msg["role"] != "user":
            raise HTTPException(status.HTTP_400_BAD_REQUEST,
                                "只能对用户消息重新生成或编辑重问")
        if is_edit:
            query = (body.content or "").strip()
            if not query:
                raise HTTPException(status.HTTP_400_BAD_REQUEST,
                                    "编辑重问需要提供新的 content")
            edit_content = query
        else:
            query = (msg.get("content") or "").strip()
            if not query:
                raise HTTPException(status.HTTP_400_BAD_REQUEST, "原消息内容为空，无法重新生成")
    else:
        query = (body.content or "").strip()
        if not query:
            raise HTTPException(status.HTTP_400_BAD_REQUEST, "content 不能为空")

    try:
        tier = resolve_tier(body.tier, sess.get("preferred_tier", AUTO), query=query).tier
    except ValueError as e:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, str(e))

    effort = body.effort or ""
    if effort and effort not in ("low", "high", "max"):
        raise HTTPException(status.HTTP_400_BAD_REQUEST,
                            "effort 必须是 low / high / max 之一")
    model = _check_model(body.model)

    # D8-9 输入闸门：PII 脱敏 / 违规词表 / 外部内容审核。
    # 拦截（block）直接 400 且不落消息、不改历史；脱敏（mask）后的文本才是落库与调模型用的 query。
    from src.governance import content as content_gate
    gate_in = await content_gate.gate_input(query, user_id=user["id"], session_id=session_id)
    if gate_in.action == "block":
        raise HTTPException(status.HTTP_400_BAD_REQUEST,
                            detail=content_gate.block_message("input", gate_in),
                            headers={"X-Content-Gate": "blocked"})
    if gate_in.action == "mask":
        query = gate_in.text
        if edit_content is not None:
            edit_content = query

    # 校验全部通过后才做破坏性变更（编辑正文 + 截断旧回答/后续轮次）
    if replay_id is not None:
        try:
            if edit_content is not None:
                repo.update_message_content(user["id"], replay_id, edit_content)
            repo.delete_messages_after(user["id"], session_id, replay_id)
        except (repo.NotFound, repo.Forbidden) as e:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "消息不存在") from e
        except ValueError as e:
            raise HTTPException(status.HTTP_400_BAD_REQUEST, str(e)) from e

    return sess, tier, query, effort, model, replay_id, gate_in


BUDGET_ACTIONS = budget_mod.ACTIONS


def _budget_cny(val: Any) -> Optional[float]:
    if val is None:
        return None
    try:
        f = float(val)
    except (TypeError, ValueError):
        raise ValueError("budget_cny 必须是数字（清除预算传 null）")
    if not (0 < f <= 1_000_000_000):
        raise ValueError("budget_cny 必须大于 0 且不超过 1e9（清除预算传 null）")
    return round(f, 6)


def _budget_tokens(val: Any) -> Optional[int]:
    if val is None:
        return None
    try:
        iv = int(val)
    except (TypeError, ValueError):
        raise ValueError("budget_tokens 必须是整数（清除预算传 null）")
    if iv <= 0 or iv > 10 ** 13:
        raise ValueError("budget_tokens 必须大于 0 且不超过 1e13（清除预算传 null）")
    return iv


def _budget_action(val: Any) -> str:
    s = "" if val is None else str(val).strip()
    if s not in BUDGET_ACTIONS:
        raise ValueError("budget_action 必须是 alert / downgrade / block 之一")
    return s


def _apply_budget(user: Dict, tier: str, model: str, effort: str):
    """D5-6 成本中心：请求入口预算判定。

    限流/配额管「别刷爆」，预算管「这个月就这么多钱」：
      - over + block     → 429（Retry-After 到次月 1 日；X-Budget-Status/Scope），不落消息不调模型；
      - over + downgrade → 强制 direct 档 + 清空模型/推理强度（零工具 + 廉价快模型），
                           并跳过语义缓存读写（service/stream 按 context 决策处理）；
      - warn / over+alert → 不改行为，仅告警（meta.budget / 指标 / 节流日志）。
    返回 (effective_tier, effective_model, effective_effort, decision)。
    """
    dec = budget_mod.evaluate_request(user)
    if dec.get("block"):
        raise HTTPException(status.HTTP_429_TOO_MANY_REQUESTS,
                            detail=dec.get("detail") or "本月预算已用尽",
                            headers=dec.get("headers") or {})
    if dec.get("downgrade"):
        return "direct", "", "", dec
    return tier, model, effort, dec


class FeedbackIn(BaseModel):
    rating: int = Field(..., description="+1 有用 / -1 没用")
    comment: str = Field("", max_length=2000)
    reason_tag: str = Field("", max_length=64)


@app.post("/v1/sessions")
async def create_session(body: CreateSessionIn, user: Dict = Depends(auth.current_user)):
    if body.preferred_tier not in [AUTO, *ALL_TIERS]:
        raise HTTPException(status.HTTP_400_BAD_REQUEST,
                            f"preferred_tier 必须是 auto 或 {ALL_TIERS}")
    sess = repo.create_session(user["id"], body.title, body.preferred_tier)
    return {"session": _ser(sess), "thread_id": make_thread_id(user["id"], sess["id"])}


@app.get("/v1/sessions")
async def list_sessions(status_filter: Optional[str] = None,
                        user: Dict = Depends(auth.current_user)):
    return {"sessions": _ser_all(repo.list_sessions(user["id"], status_filter))}


@app.get("/v1/sessions/{session_id}")
async def get_session(session_id: str, user: Dict = Depends(auth.current_user)):
    try:
        sess = repo.get_session(user["id"], session_id)
        msgs = repo.list_messages(user["id"], session_id)
    except repo.NotFound:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "会话不存在")
    except repo.Forbidden:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "无权访问该会话")
    return {"session": _ser(sess), "messages": _ser_all(msgs),
            "thread_id": make_thread_id(user["id"], session_id)}


@app.get("/v1/sessions/{session_id}/resume")
async def resume_session(session_id: str, user: Dict = Depends(auth.current_user)):
    """会话恢复入口（P-1）：显式暴露"接续点"，让客户端能接着上次聊。

    为什么单独做一个 resume 而不是复用 get_session：
    get_session 只回产品数据（messages 表），而"能不能真的接续"取决于
    LangGraph 的图状态（checkpoint）是否还在 —— 这是另一个层。
    本接口把两层合成一个"恢复视图"，前端拿一次就知道：
      1. 历史消息（产品层，messages 表）
      2. thread_id（图层的接续键）
      3. checkpointer 类型 + 图状态是否可恢复（生产=postgres 可恢复；内存=重启即丢）
    现在（会话恢复阶段）不碰任务级 interrupt；P-3 会在这里返回 checkpoint_id
    与 interrupt_payload，实现从断点续跑。
    """
    try:
        sess = repo.get_session(user["id"], session_id)
        msgs = repo.list_messages(user["id"], session_id)
    except repo.NotFound:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "会话不存在")
    except repo.Forbidden:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "无权访问该会话")

    thread_id = make_thread_id(user["id"], session_id)
    resumable = False
    cp_kind = "unknown"
    cp_state = None
    try:
        from src.session import checkpointer
        cp_kind = checkpointer.kind()
        # 只有 postgres 才有跨重启恢复能力；内存型重启即丢，如实标注
        saver, _ = await checkpointer.get_checkpointer()
        if cp_kind.startswith("postgres"):
            resumable = True
            # 探测该 thread 是否有 checkpoint（图状态）可读
            try:
                state = await saver.aget_tuple({"configurable": {"thread_id": thread_id}})
                if state is not None:
                    cp_state = {
                        "checkpoint_id": getattr(state.config, "configurable", {}).get("checkpoint_id", ""),
                        "has_checkpoint": True,
                    }
            except Exception:   # noqa: BLE001 探测失败只影响 cp_state，不影响恢复视图
                cp_state = {"has_checkpoint": False, "probe_error": True}
    except Exception:           # noqa: BLE001 checkpointer 不可用不致命
        pass

    return {
        "session": _ser(sess),
        "messages": _ser_all(msgs),
        "thread_id": thread_id,
        "resumable": resumable,
        "checkpointer": cp_kind,
        "checkpoint_state": cp_state,
        "note": "resume 通过向 /messages 继续发消息实现；resumable=false 表示图状态会随进程重启丢失"
                "（当前 checkpointer 非 postgres）",
    }


@app.patch("/v1/sessions/{session_id}")
async def patch_session(session_id: str, body: UpdateSessionIn,
                        user: Dict = Depends(auth.current_user)):
    try:
        sess = repo.update_session(user["id"], session_id, **body.model_dump())
    except repo.NotFound:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "会话不存在")
    except repo.Forbidden:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "无权访问该会话")
    return {"session": _ser(sess)}


@app.delete("/v1/sessions/{session_id}")
async def remove_session(session_id: str, user: Dict = Depends(auth.current_user)):
    try:
        repo.delete_session(user["id"], session_id)
    except repo.NotFound:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "会话不存在")
    except repo.Forbidden:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "无权访问该会话")
    # 清理该会话的引用校验注册表：不清理会只增不减（内存慢泄漏）。
    # key 用的是 make_thread_id（citation_key），与检索时 register_urls 的键一致。
    try:
        from src.capabilities import citation_guard
        citation_guard.clear(make_thread_id(user["id"], session_id))
    except Exception:               # noqa: BLE001 清理失败不影响删除主流程
        pass
    return {"status": "deleted", "session_id": session_id}


@app.post("/v1/sessions/{session_id}/messages")
async def send_message(session_id: str, body: SendMessageIn,
                       user: Dict = Depends(rate_limit),
                       tenant: Dict = Depends(tenant_scope),
                       _quota: Dict = Depends(check_quota)):
    (sess, tier, query, effort, model, replay_id, gate_in
     ) = await _prepare_message_request(user, session_id, body)
    # D5-6 成本中心：预算守卫（block → 429；downgrade → 强制 direct + 廉价模型）
    tier, model, effort, _bdec = _apply_budget(user, tier, model, effort)
    requested_tier = "direct" if _bdec.get("downgrade") else body.tier
    org_id = tenant.get("org_id") or ""
    app_id = (user.get("_app") or {}).get("id") or ""
    from src.governance import content as content_gate

    # 何时自动转异步：research 档实测 125 秒，远超网关与浏览器超时，同步必死。
    # 手动 async=true 则任何档都能转。
    want_async = body.run_async or (tier == RESEARCH and settings.async_auto_research)
    if want_async:
        # 必须 await：少了 await 会直接把协程对象交给 FastAPI 序列化，
        # 报 ValueError: 'coroutine' object is not iterable，接口 500。
        # （这个 bug 只在"发消息走异步"这条路径上出现 —— /v1/tasks 那条路径当时写了 await 所以没暴露，
        #   说明**每条分支都要有自己的测试**，靠一条路径通过不能推断另一条也对。）
        with content_gate.bind_input(gate_in.to_meta()):
            if replay_id is not None:
                return await _dispatch_async(user, session_id, query, tier, model,
                                             reuse_user_message=True, force_new=True,
                                             org_id=org_id, app_id=app_id)
            return await _dispatch_async(user, session_id, query, tier, model,
                                         org_id=org_id, app_id=app_id)

    try:
        with budget_mod.bind_decision(_bdec.get("meta")), \
                content_gate.bind_input(gate_in.to_meta()):
            if replay_id is not None:
                res = await service.send_message(user, session_id, query, requested_tier,
                                                 effort, model,
                                                 reuse_user_message=True,
                                                 user_message_id=replay_id)
            else:
                res = await service.send_message(user, session_id, query, requested_tier,
                                                 effort, model)
    except ValueError as e:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, str(e))
    res["thread_id"] = make_thread_id(user["id"], session_id)
    return res


@app.post("/v1/sessions/{session_id}/messages/stream")
async def stream_message(session_id: str, body: SendMessageIn,
                         user: Dict = Depends(rate_limit),
                         tenant: Dict = Depends(tenant_scope),
                         _quota: Dict = Depends(check_quota)):
    """
    SSE 流式发消息（打字机效果的后端一半）。

    为什么用 SSE 而不是 WebSocket：
        这是一问一答，流是单向的（服务端 → 客户端）。WebSocket 要处理心跳、
        重连、双向状态机，成本远高于收益。SSE 直接跑在 HTTP 上，
        nginx 反向代理也不用额外配协议升级。

    为什么 POST + fetch 读流，而不是 EventSource：
        EventSource 只支持 GET，而提问内容可能很长（20000 字），
        塞进 query string 既难看又不安全。用 fetch + ReadableStream 手工解 SSE 帧即可。

    两个必须设的响应头：
        X-Accel-Buffering: no  —— 不关的话 nginx 会把流缓冲起来攒着一起发，
                                 打字机直接退化成"等半天然后整段出现"
        Cache-Control: no-cache
    """
    (sess, tier, query, effort, model, replay_id, gate_in
     ) = await _prepare_message_request(user, session_id, body)
    # D5-6 成本中心：预算守卫（与 send_message 同一口径）
    tier, model, effort, _bdec = _apply_budget(user, tier, model, effort)
    requested_tier = "direct" if _bdec.get("downgrade") else body.tier
    _bmeta = _bdec.get("meta")
    _inmeta = gate_in.to_meta()
    from src.governance import content as content_gate

    # 🔴 流式接口的 research 异步分流（与非流式 send_message 对齐）。
    # research 档实测 125s，且它的"慢"是方法论的慢（拆解→多步检索→交叉验证），
    # 不是逐 token 能缓解的 —— 流式通道若同步跑，SSE 连接会挂 125 秒且全程黑屏。
    # 所以 research 档直接转异步任务，通过 SSE 推一个 task 事件，前端转轮询。
    want_async = body.run_async or (tier == RESEARCH and settings.async_auto_research)
    if want_async:
        import json as _json
        org_id = tenant.get("org_id") or ""
        app_id = (user.get("_app") or {}).get("id") or ""
        with content_gate.bind_input(_inmeta):
            if replay_id is not None:
                resp = await _dispatch_async(user, session_id, query, tier, model,
                                             reuse_user_message=True, force_new=True,
                                             org_id=org_id, app_id=app_id)
            else:
                resp = await _dispatch_async(user, session_id, query, tier, model,
                                             org_id=org_id, app_id=app_id)
        payload = _json.loads(resp.body.decode("utf-8"))
        async def _task_stream():
            yield ("event: task\n"
                   f"data: {_json.dumps(payload, ensure_ascii=False)}\n\n")
        return StreamingResponse(
            _task_stream(),
            media_type="text/event-stream; charset=utf-8",
            headers={"X-Accel-Buffering": "no", "Cache-Control": "no-cache",
                     "Connection": "keep-alive"},
        )

    async def _gen():
        import json
        try:
            with budget_mod.bind_decision(_bmeta), content_gate.bind_input(_inmeta):
                if replay_id is not None:
                    agen = stream.send_message_stream(
                        user, session_id, query, requested_tier, effort, model,
                        reuse_user_message=True, user_message_id=replay_id)
                else:
                    agen = stream.send_message_stream(
                        user, session_id, query, requested_tier, effort, model)
                async for ev in agen:
                    ev["thread_id"] = make_thread_id(user["id"], session_id)
                    yield f"event: {ev.get('type', 'message')}\n" \
                          f"data: {json.dumps(ev, ensure_ascii=False)}\n\n"
        except Exception as e:
            # 流已经开始了就不能再改 HTTP 状态码，只能把错误作为事件推给前端
            yield f"event: error\ndata: {json.dumps({'error': f'{type(e).__name__}: {e}'}, ensure_ascii=False)}\n\n"

    return StreamingResponse(
        _gen(),
        media_type="text/event-stream; charset=utf-8",
        headers={"X-Accel-Buffering": "no", "Cache-Control": "no-cache",
                 "Connection": "keep-alive"},
    )


# ---------------------------------------------------------------------------
# 反馈（在线闭环 P0）：用户对 assistant 消息的 👍/👎
# ---------------------------------------------------------------------------
@app.post("/v1/messages/{message_id}/feedback")
async def submit_feedback(message_id: int, body: FeedbackIn,
                          user: Dict = Depends(auth.current_user)):
    if body.rating not in (1, -1):
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "rating 必须是 1 或 -1")
    try:
        fb = repo.add_feedback(user["id"], message_id, body.rating,
                               body.comment.strip(), body.reason_tag.strip())
    except repo.NotFound:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "消息不存在")
    except repo.Forbidden:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "无权评价该消息")
    return {"feedback": fb}


@app.get("/v1/feedback", dependencies=[Depends(auth.require_admin)])
async def list_feedback(limit: int = 100, rating: Optional[int] = None):
    if rating not in (None, 1, -1):
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "rating 只能是 1 / -1")
    rows = repo.list_feedback(limit=min(max(limit, 1), 500), rating=rating)
    return {"count": len(rows), "feedback": rows}


# ---------------------------------------------------------------------------
# 异步任务（P3）
# ---------------------------------------------------------------------------
class CreateTaskIn(BaseModel):
    session_id: str
    content: str = Field(..., min_length=1, max_length=20000)
    tier: Optional[str] = None
    model: Optional[str] = None


async def _dispatch_async(user: Dict, session_id: str, content: str, tier: str,
                          model: str = "",
                          reuse_user_message: bool = False,
                          force_new: bool = False,
                          org_id: str = "", app_id: str = ""):
    """
    建任务并派发。

    返回码的语义要分清：
      - 202：任务已受理但还没跑完（正常异步）
      - 200：eager 模式下任务已内联跑完，直接带结果返回（行为等价，只是没跨进程）
    两种都返回同一个 task 结构，客户端用 status 字段判断即可，不用区分模式。

    org_id：租户上下文（P7）。任务行会持久化它，Celery worker 取出后重新绑定，
    保证 research 等异步消耗仍记到租户共享池账上（ContextVar 过不了队列）。
    app_id：应用归属（D3-4），同样落任务行，worker 重启应用上下文后用量记到应用账本。
    """
    row, reused = await tasks.create(user, session_id, content, tier, model=model,
                                     force_new=force_new,
                                     reuse_user_message=reuse_user_message,
                                     org_id=org_id or None, app_id=app_id or None)
    payload = {
        "async": True,
        "reused": reused,          # True = 命中幂等键，复用了已有任务
        "task": tasks.public(row, with_result=False),
        "thread_id": make_thread_id(user["id"], session_id),
    }
    if row["status"] == "success" and row.get("result"):
        payload["result"] = row["result"]
        # 必须显式给 200：路由装饰器上写的是 202，直接 return dict 会沿用 202，
        # 客户端就分不清"还在跑"和"已经跑完了"。
        return JSONResponse(status_code=status.HTTP_200_OK, content=payload)
    if row["status"] == "failure":
        payload["error"] = row.get("error", "")
    return JSONResponse(status_code=status.HTTP_202_ACCEPTED, content=payload)


@app.post("/v1/tasks", status_code=status.HTTP_202_ACCEPTED)
async def create_task(body: CreateTaskIn, user: Dict = Depends(rate_limit),
                      tenant: Dict = Depends(tenant_scope),
                      _quota: Dict = Depends(check_quota)):
    try:
        sess = repo.get_session(user["id"], body.session_id)
    except repo.NotFound:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "会话不存在")
    except repo.Forbidden:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "无权访问该会话")
    try:
        tier = resolve_tier(body.tier, sess.get("preferred_tier", AUTO), query=body.content).tier
    except ValueError as e:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, str(e))
    model = _check_model(body.model)
    # D8-9 输入闸门：异步任务入口与同步入口同一口径（拦截不建任务，脱敏后的内容才入库/执行）
    from src.governance import content as content_gate
    gate_in = await content_gate.gate_input(body.content, user_id=user["id"],
                                            session_id=body.session_id)
    if gate_in.action == "block":
        raise HTTPException(status.HTTP_400_BAD_REQUEST,
                            detail=content_gate.block_message("input", gate_in),
                            headers={"X-Content-Gate": "blocked"})
    content = gate_in.text
    # D5-6 成本中心：异步任务同样受预算保护（block → 429；downgrade → 任务按 direct 廉价执行）
    tier, model, _effort, _bdec = _apply_budget(user, tier, model, "")
    with content_gate.bind_input(gate_in.to_meta()):
        return await _dispatch_async(user, body.session_id, content, tier, model,
                                     org_id=tenant.get("org_id") or "",
                                     app_id=(user.get("_app") or {}).get("id") or "")


@app.get("/v1/tasks")
async def list_tasks(limit: int = 50, user: Dict = Depends(auth.current_user)):
    # 列表不返回 result：一份调研报告几千字，列 50 条能把响应体撑到几 MB
    return {"tasks": [tasks.public(r, with_result=False)
                      for r in tasks.list_for(user["id"], limit)]}


@app.get("/v1/tasks/{task_id}")
async def get_task(task_id: str, user: Dict = Depends(auth.current_user)):
    try:
        row = tasks.get(user["id"], task_id)
    except repo.NotFound:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "任务不存在")
    except repo.Forbidden:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "任务不存在")
    return {"task": tasks.public(row, with_result=True)}


@app.post("/v1/tasks/{task_id}/retry")
async def retry_task(task_id: str, user: Dict = Depends(rate_limit)):
    """
    重跑一个 stalled / failure 的任务。

    存在理由（实测）：worker 整个容器没了的时候，Celery + Redis 不会把消息从
    `unacked` 里放回来（见 src/tasks/dispatch.py:retry 的说明）。
    所以"任务不丢"必须由应用层兜底 —— 这个接口就是那个兜底。
    """
    try:
        ok, row = await tasks.retry(user["id"], task_id)
    except repo.NotFound:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "任务不存在")
    except repo.Forbidden:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "任务不存在")
    if not ok:
        raise HTTPException(status.HTTP_409_CONFLICT,
                            f"当前状态 {row['status']} 不支持重跑（仅 stalled/failure 可重跑）")
    payload = {"task": tasks.public(row, with_result=False)}
    if row["status"] == "success" and row.get("result"):
        payload["result"] = row["result"]
        return JSONResponse(status_code=status.HTTP_200_OK, content=payload)
    return JSONResponse(status_code=status.HTTP_202_ACCEPTED, content=payload)


@app.delete("/v1/tasks/{task_id}")
async def cancel_task(task_id: str, user: Dict = Depends(auth.current_user)):
    try:
        res = tasks.cancel(user["id"], task_id)
    except repo.NotFound:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "任务不存在")
    except repo.Forbidden:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "任务不存在")
    if not res["ok"] and res["reason"] in ("already_finished", "eager_mode"):
        # 409 而不是 200：客户端需要知道"我没撤回来"，否则会以为已经停了
        raise HTTPException(status.HTTP_409_CONFLICT,
                            f"任务无法取消（{res['reason']}），当前状态 {res['status']}")
    repo.add_audit(user["id"], "task_cancel", target=task_id)
    return {"status": res["status"], "task_id": task_id}


# ---------------------------------------------------------------------------
# 任务中断续跑（P-3）
# ---------------------------------------------------------------------------
class ResumeTaskIn(BaseModel):
    confirmed: bool = True
    plan: Optional[List[str]] = None          # 用户修改后的子任务清单（可选）


@app.post("/v1/tasks/{task_id}/resume")
async def resume_task(task_id: str, body: ResumeTaskIn,
                      user: Dict = Depends(rate_limit)):
    """从 interrupt 断点续跑一个 interrupted 任务。

    中断语义（P-3）：research 档规划出子任务后，若配置了人工确认，
    任务会停在 interrupted 状态等用户确认。用户提交 confirmed + 可选修改后的 plan，
    任务从断点继续执行（带着确认后的规划重新派发主图）。
    """
    confirmation = {"confirmed": body.confirmed, "plan": body.plan or []}
    try:
        ok, row = await tasks.resume(user["id"], task_id, confirmation)
    except repo.NotFound:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "任务不存在")
    except repo.Forbidden:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "任务不存在")
    if not ok:
        raise HTTPException(status.HTTP_409_CONFLICT,
                            f"当前状态 {row['status']} 不支持续跑（仅 interrupted 可续跑）")
    repo.add_audit(user["id"], "task_resume", target=task_id,
                   detail=f"confirmed={body.confirmed}, plan_count={len(body.plan or [])}")
    payload = {"task": tasks.public(row, with_result=False)}
    if row["status"] == "success" and row.get("result"):
        payload["result"] = row["result"]
        return JSONResponse(status_code=status.HTTP_200_OK, content=payload)
    return JSONResponse(status_code=status.HTTP_202_ACCEPTED, content=payload)


# ---------------------------------------------------------------------------
# 文件（按用户隔离）
# ---------------------------------------------------------------------------
@app.post("/v1/sessions/{session_id}/files")
async def upload_file(session_id: str, file: UploadFile = File(...),
                      user: Dict = Depends(rate_limit),
                      _tenant: Dict = Depends(tenant_scope)):
    try:
        repo.get_session(user["id"], session_id)
    except repo.NotFound:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "会话不存在")
    except repo.Forbidden:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "无权访问该会话")

    data = await file.read()
    max_bytes = settings.max_upload_mb * 1024 * 1024
    if len(data) > max_bytes:
        raise HTTPException(status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
                            f"文件超过 {settings.max_upload_mb}MB 上限")

    directory = Path(storage_dir(settings.storage_root, user["id"], session_id))
    directory.mkdir(parents=True, exist_ok=True)
    fid = keys.new_id("file")
    # 文件名只取 basename，防止 ../../ 这类路径穿越写进存储路径。
    # 统一把反斜杠换成 `/`：Linux 上 os.path.basename 不认 Windows 分隔符
    # （浏览器/客户端传 `C:\dir\a.pdf` 时整串会被当作文件名留下）。
    safe_name = os.path.basename((file.filename or "unnamed").replace("\\", "/")) or "unnamed"
    path = directory / f"{fid}_{safe_name}"
    path.write_bytes(data)

    rec = repo.add_file(user["id"], session_id, safe_name, str(path), len(data))
    repo.add_usage(user["id"], "upload", 1, session_id=session_id)
    return {"file": _ser(rec)}


@app.get("/v1/files")
async def list_files(session_id: Optional[str] = None,
                     user: Dict = Depends(auth.current_user)):
    return {"files": _ser_all(repo.list_files(user["id"], session_id))}


@app.get("/v1/files/{file_id}/download")
async def download_file(file_id: str, user: Dict = Depends(auth.current_user)):
    try:
        rec = repo.get_file(user["id"], file_id)
    except repo.NotFound:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "文件不存在")
    except repo.Forbidden:
        # 别人的文件一律当不存在，不泄露"它确实存在"
        raise HTTPException(status.HTTP_404_NOT_FOUND, "文件不存在")
    p = Path(rec["storage_path"])
    if not p.exists():
        raise HTTPException(status.HTTP_410_GONE, "文件记录存在但磁盘上已丢失")
    return FileResponse(p, filename=rec["filename"])


@app.get("/v1/sessions/{session_id}/artifacts/{filename}")
async def download_artifact(session_id: str, filename: str,
                            user: Dict = Depends(auth.current_user)):
    """下载 write_document 生成的 Markdown 产物。

    与 /v1/files/{file_id}/download 的区别：产物不经过 files 表（没有 file_id），
    按「会话归属 + 规范化文件名」定位 —— 必须同时挡住路径穿越与上传文件冒名：
    上传文件落盘名是 f_<hex>_xxx，若允许按这个名字下载，等于绕过 files 表归属记录。
    """
    try:
        repo.get_session(user["id"], session_id)
    except repo.NotFound:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "会话不存在")
    except repo.Forbidden:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "会话不存在")
    from src.capabilities.files import _safe_filename, is_uploaded_name
    name = _safe_filename(filename)
    if name != filename or not name.endswith(".md") or is_uploaded_name(name):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "产物不存在")
    directory = Path(storage_dir(settings.storage_root, user["id"], session_id)).resolve()
    p = (directory / name).resolve()
    if p.parent != directory or not p.is_file():
        raise HTTPException(status.HTTP_404_NOT_FOUND, "产物不存在")
    return FileResponse(p, filename=name, media_type="text/markdown; charset=utf-8")


@app.delete("/v1/files/{file_id}")
async def remove_file(file_id: str, user: Dict = Depends(auth.current_user)):
    try:
        rec = repo.get_file(user["id"], file_id)
    except repo.NotFound:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "文件不存在")
    except repo.Forbidden:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "文件不存在")
    try:
        Path(rec["storage_path"]).unlink(missing_ok=True)
    except Exception:
        pass
    repo.delete_file(user["id"], file_id)
    return {"status": "deleted", "file_id": file_id}


# ---------------------------------------------------------------------------
# 用量
# ---------------------------------------------------------------------------
@app.get("/v1/usage")
async def usage(user: Dict = Depends(auth.current_user),
                tenant: Dict = Depends(tenant_scope)):
    """累计用量 + 当日配额快照（个人层 + 可选租户层 + 应用 Key 时的应用层）。"""
    summary = repo.usage_summary(user["id"])
    state = quota_state(user, tenant)
    u = state["user"]
    return {
        "user_id": user["id"],
        "summary": summary,
        "quota": {
            # 兼容旧字段：个人配额生效值（已含按用户覆盖）
            "searches_per_day": u["searches"]["limit"],
            "messages_per_day": u["messages"]["limit"],
            "source": {"messages": u["messages"]["source"],
                       "searches": u["searches"]["source"]},
            "today": {"messages": u["messages"]["used"],
                      "searches": u["searches"]["used"]},
            "user": u,
            "org": state["org"],
            # D3-4：应用 Key 调用时返回应用层配额（与个人层独立记账）
            "app": state["app"],
        },
        "note": "每日配额硬限流已生效：个人配额（按 user）+ 租户共享池（X-Org-Id 或应用绑定组织）+ "
                "应用配额（应用 Key，按 app）；0 = 不限制，NULL 配置 = 继承平台默认",
    }


@app.get("/v1/stats/overview")
async def stats_overview(days: int = 7, scope: str = "self",
                         user: Dict = Depends(auth.current_user)):
    """运营看板聚合：成功率/降级分布/P50-P95 耗时/来源覆盖率/反馈好评率/按天趋势。

    scope=self 看自己的；scope=all 看全平台（仅 role=admin，非管理员 403 不静默降级）。
    """
    if scope not in ("self", "all"):
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "scope 只能是 self / all")
    if scope == "all" and (user.get("role") or "") != "admin":
        raise HTTPException(status.HTTP_403_FORBIDDEN, "仅管理员可查看全平台运营看板")
    from src.capabilities import ops_stats
    return ops_stats.collect(user_id=None if scope == "all" else user["id"], days=days)


# ---------------------------------------------------------------------------
# 成本核算（P-4）：token 是事实，单价是配置 —— 两者分离
# ---------------------------------------------------------------------------
@app.get("/v1/cost")
async def cost(user: Dict = Depends(auth.current_user, ), since_days: int = 30):
    """按模型聚合 token 用量并换算成本。

    token 数来自 usage 表的客观记账；金额按配置单价（每百万 token 元）换算。
    未配置单价（=0）时只报 token 数，cost 为 null —— 绝不编造金额。
    """
    since_days = max(1, min(since_days, 365))
    per_model = repo.token_usage(user["id"], since_days=since_days)

    ip = settings.llm_price_input_per_million
    op = settings.llm_price_output_per_million
    has_price = ip > 0 or op > 0

    total_input = total_output = 0
    cost_by_model = []
    for model, bucket in per_model.items():
        it = bucket["input_tokens"]
        ot = bucket["output_tokens"]
        total_input += it
        total_output += ot
        entry = {"model": model, "input_tokens": it, "output_tokens": ot}
        if has_price:
            entry["cost"] = round((it * ip + ot * op) / 1_000_000, 6)
        cost_by_model.append(entry)

    total_cost = None
    if has_price:
        total_cost = round((total_input * ip + total_output * op) / 1_000_000, 6)

    return {
        "user_id": user["id"],
        "since_days": since_days,
        "prices": {
            "input_per_million": ip,
            "output_per_million": op,
            "currency": "CNY",
        },
        "totals": {
            "input_tokens": total_input,
            "output_tokens": total_output,
            "cost": total_cost,
        },
        "by_model": cost_by_model,
        "note": "未配置单价时 cost 为 null，仅报客观 token 数",
    }


# ---------------------------------------------------------------------------
# 长期记忆（P-1）：用户可见、可删 —— 隐私合规底线
# ---------------------------------------------------------------------------
@app.get("/v1/memories")
async def memories_list(user: Dict = Depends(auth.current_user),
                        scope: str = "user", limit: int = 50):
    """列出当前用户的长期记忆（scope=user）。组织级记忆 scope=org（P-4 多级租户后开放）。"""
    mems = repo.list_memories(user["id"], scope=scope, limit=max(1, min(limit, 200)))
    return {
        "user_id": user["id"],
        "scope": scope,
        "count": len(mems),
        "memories": mems,
    }


@app.delete("/v1/memories/{memory_id}")
async def memories_delete(memory_id: str, user: Dict = Depends(auth.current_user)):
    ok = repo.delete_memory(user["id"], memory_id)
    if not ok:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "记忆不存在或无权删除")
    repo.add_audit(user["id"], "memory_delete", target=memory_id)
    return {"status": "deleted", "memory_id": memory_id}


# ---------------------------------------------------------------------------
# 审计日志（P-4）
# ---------------------------------------------------------------------------
@app.get("/v1/audit")
async def audit_log(limit: int = 200, action: Optional[str] = None, all: int = 0,
                    user: Dict = Depends(auth.current_user)):
    """查询审计日志。默认只返回当前用户的记录；管理员传 all=1 可查全部用户。

    普通用户显式传 all=1 返回 403（而不是静默降成只看自己 —— 那会让调用方
    误以为看到了全部日志）。
    """
    if all:
        if (user.get("role") or "") != "admin":
            raise HTTPException(status.HTTP_403_FORBIDDEN, "仅管理员可查看全部审计日志")
        rows = repo.list_audit(user_id=None, limit=limit, action=action)
        return {"count": len(rows), "audit": rows, "scope": "all"}
    rows = repo.list_audit(user_id=user["id"], limit=limit, action=action)
    return {"count": len(rows), "audit": rows, "scope": "self"}


# ---------------------------------------------------------------------------
# 多租户（P-6）：组织 + 成员。叠加式，个人数据私有 + 组织能力显式共享。
#
# 隔离：查组织详情/成员/用量都必须先确认"当前用户是成员"，否则 403。
# 越权一律 403（不返回 404），避免"组织是否存在"的信息泄漏。
# ---------------------------------------------------------------------------
class OrgCreateIn(BaseModel):
    name: str = Field(..., min_length=1, max_length=128)


class MemberAddIn(BaseModel):
    user_id: str = Field(..., min_length=1)
    role: str = Field("member", pattern="^(admin|member)$")


class MemberUpdateIn(BaseModel):
    role: str = Field(..., pattern="^(admin|member)$")


@app.get("/v1/orgs")
async def orgs_list(user: Dict = Depends(auth.current_user)):
    """列出当前用户所属的组织（含角色）。"""
    orgs = repo.list_orgs(user["id"])
    return {"count": len(orgs), "orgs": orgs}


@app.post("/v1/orgs")
async def orgs_create(body: OrgCreateIn, user: Dict = Depends(auth.current_user)):
    """创建组织，创建者自动成为 owner。"""
    org = repo.create_org(user["id"], body.name)
    repo.add_audit(user["id"], "org_create", target=org["id"], detail=f"name={body.name}")
    return {"org": org}


@app.get("/v1/orgs/{org_id}")
async def org_detail(org_id: str, user: Dict = Depends(auth.current_user)):
    """组织详情 + 成员列表。非成员 403。"""
    try:
        org = repo.get_org(user["id"], org_id)
        members = repo.list_members(org_id)
    except repo.NotFound:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "组织不存在")
    except repo.Forbidden:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "无权访问该组织")
    return {"org": org, "members": members}


@app.delete("/v1/orgs/{org_id}")
async def org_delete(org_id: str, user: Dict = Depends(auth.current_user)):
    """删除组织。仅 owner 可删。"""
    try:
        repo.delete_org(user["id"], org_id)
    except repo.Forbidden:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "仅组织 owner 可删除组织")
    repo.add_audit(user["id"], "org_delete", target=org_id)
    return {"status": "deleted", "org_id": org_id}


@app.post("/v1/orgs/{org_id}/members")
async def org_add_member(org_id: str, body: MemberAddIn,
                         user: Dict = Depends(auth.current_user)):
    """邀请成员加入。仅 owner/admin 可操作。"""
    try:
        _require_org_admin(org_id, user["id"])
        repo.add_member(org_id, body.user_id, body.role)
    except repo.Forbidden:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "仅 owner/admin 可管理成员")
    except ValueError as e:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, str(e))
    repo.add_audit(user["id"], "org_add_member", target=org_id,
                   detail=f"member={body.user_id}, role={body.role}")
    return {"status": "added", "org_id": org_id, "user_id": body.user_id}


@app.patch("/v1/orgs/{org_id}/members/{member_id}")
async def org_update_member(org_id: str, member_id: str, body: MemberUpdateIn,
                            user: Dict = Depends(auth.current_user)):
    """改成员角色（admin/member）。仅 owner/admin 可操作；owner 不可被改。"""
    try:
        _require_org_admin(org_id, user["id"])
        repo.update_member_role(org_id, member_id, body.role)
    except repo.Forbidden as e:
        raise HTTPException(status.HTTP_403_FORBIDDEN, str(e))
    except repo.NotFound:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "成员不存在")
    except ValueError as e:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, str(e))
    repo.add_audit(user["id"], "org_update_member", target=org_id,
                   detail=f"member={member_id}, role={body.role}")
    return {"status": "updated", "org_id": org_id, "user_id": member_id, "role": body.role}


@app.delete("/v1/orgs/{org_id}/members/{member_id}")
async def org_remove_member(org_id: str, member_id: str,
                            user: Dict = Depends(auth.current_user)):
    """移除成员。仅 owner/admin 可操作；owner 不可被移除。"""
    try:
        _require_org_admin(org_id, user["id"])
        repo.remove_member(org_id, member_id)
    except repo.Forbidden as e:
        raise HTTPException(status.HTTP_403_FORBIDDEN, str(e))
    except repo.NotFound:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "成员不存在")
    repo.add_audit(user["id"], "org_remove_member", target=org_id, detail=f"member={member_id}")
    return {"status": "removed", "org_id": org_id, "user_id": member_id}


@app.get("/v1/orgs/{org_id}/usage")
async def org_usage(org_id: str, since_days: int = 30,
                    user: Dict = Depends(auth.current_user)):
    """组织级 token 用量聚合（所有成员汇总）。非成员 403。"""
    try:
        repo.get_org(user["id"], org_id)
        per_model = repo.org_token_usage(org_id, since_days=since_days)
    except repo.Forbidden:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "无权访问该组织")
    ip = settings.llm_price_input_per_million
    op = settings.llm_price_output_per_million
    has_price = ip > 0 or op > 0
    total_input = total_output = 0
    by_model = []
    for model, bucket in per_model.items():
        it, ot = bucket["input_tokens"], bucket["output_tokens"]
        total_input += it
        total_output += ot
        entry = {"model": model, "input_tokens": it, "output_tokens": ot}
        if has_price:
            entry["cost"] = round((it * ip + ot * op) / 1_000_000, 6)
        by_model.append(entry)
    total_cost = round((total_input * ip + total_output * op) / 1_000_000, 6) if has_price else None
    return {
        "org_id": org_id,
        "since_days": since_days,
        "member_count": len(repo.org_member_ids(org_id)),
        "totals": {"input_tokens": total_input, "output_tokens": total_output,
                   "cost": total_cost},
        "by_model": by_model,
    }


# ---------------------------------------------------------------------------
# 租户配额（P7）：组织级每日共享池配置 + 当日用量
#
# 语义：成员带 X-Org-Id 的请求同时消耗「个人配额」与「组织共享池」；
#   个人工作区（不带 X-Org-Id）只消耗个人配额，不进组织账。
#   配置值 NULL=继承平台默认；0=不限制；>0=每日上限；按 UTC 日界重置。
# 权限：成员可读（透明知道池子多大、还剩多少）；仅 owner/admin 可改（并落审计）。
# ---------------------------------------------------------------------------
class OrgQuotaIn(BaseModel):
    """组织配额部分更新：显式 null = 继承平台默认；0 = 不限制；正数 = 上限。"""
    quota_messages_per_day: Optional[int] = None
    quota_searches_per_day: Optional[int] = None


def _org_quota_payload(org: Dict[str, Any], role: str, include_members: bool) -> Dict[str, Any]:
    payload = org_quota_state(org)
    payload["name"] = org.get("name", "")
    payload["my_role"] = role or "member"
    payload["can_edit"] = role in ("owner", "admin")
    if include_members and payload["can_edit"]:
        # 谁在消耗共享池：仅 owner/admin 可见（普通成员只看到池子的总量）
        payload["members_today"] = repo.usage_today_org_members(org["id"], KINDS)
    return payload


@app.get("/v1/orgs/{org_id}/quota")
async def org_quota_get(org_id: str, user: Dict = Depends(auth.current_user)):
    """组织配额与今日共享池用量。组织成员可读；成员消耗明细仅 owner/admin 可见。"""
    try:
        org = repo.get_org(user["id"], org_id)
    except repo.Forbidden:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "无权访问该组织")
    except repo.NotFound:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "组织不存在")
    membership = repo.get_membership(org_id, user["id"]) or {}
    return _org_quota_payload(org, membership.get("role") or "member", include_members=True)


@app.patch("/v1/orgs/{org_id}/quota")
async def org_quota_update(org_id: str, body: OrgQuotaIn,
                           user: Dict = Depends(auth.current_user)):
    """修改组织每日共享池上限（仅 owner/admin）。显式 null=继承默认，0=不限制。"""
    try:
        _require_org_admin(org_id, user["id"])
    except repo.Forbidden:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "仅组织 owner/admin 可修改租户配额")
    cur = repo.get_org_row(org_id)
    if cur is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "组织不存在")
    raw = body.model_dump(exclude_unset=True)
    if not raw:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "没有可更新的字段")

    new: Dict[str, Any] = {}
    for qk in ("quota_messages_per_day", "quota_searches_per_day"):
        if qk not in raw:
            continue
        qv = raw[qk]
        if qv is None:
            new[qk] = None          # 清除覆盖 → 继承平台默认
            continue
        try:
            qv = int(qv)
        except (TypeError, ValueError):
            raise HTTPException(status.HTTP_400_BAD_REQUEST,
                                f"{qk} 必须是整数（0=不限制，null=继承平台默认）")
        if qv < 0 or qv > 10_000_000:
            raise HTTPException(status.HTTP_400_BAD_REQUEST,
                                f"{qk} 必须在 0~10000000 之间（0=不限制，null=继承平台默认）")
        new[qk] = qv

    changed = {k: [cur.get(k), v] for k, v in new.items() if cur.get(k) != v}
    org = repo.update_org_quota(org_id, new) if new else cur
    if changed:
        diff = "; ".join(f"{k}:{old}->{val}" for k, (old, val) in changed.items())
        repo.add_audit(user["id"], "org_quota_update", target=org_id, detail=diff)
    membership = repo.get_membership(org_id, user["id"]) or {}
    payload = _org_quota_payload(org, membership.get("role") or "admin", include_members=True)
    payload["changed"] = changed
    return payload


# ---------------------------------------------------------------------------
# 部门树（departments）：组织内部门 CRUD + 成员归部门
# ---------------------------------------------------------------------------
class DeptCreateIn(BaseModel):
    name: str = Field(..., min_length=1, max_length=128)
    parent_id: Optional[str] = None


class DeptUpdateIn(BaseModel):
    name: Optional[str] = None
    parent_id: Optional[str] = None
    # D5-6 成本中心：部门月度预算（显式 null 清除预算；action: alert/downgrade/block）
    budget_cny: Optional[float] = None
    budget_tokens: Optional[int] = None
    budget_action: Optional[str] = None


class DeptAssignIn(BaseModel):
    user_id: str = Field(..., min_length=1)


@app.get("/v1/orgs/{org_id}/departments")
async def org_departments(org_id: str, user: Dict = Depends(auth.current_user)):
    """组织部门树（按 path 先序）+ 每个部门成员数。组织成员可读。"""
    try:
        repo.get_org(user["id"], org_id)
    except repo.Forbidden:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "无权访问该组织")
    depts = repo.list_departments(org_id)
    return {"count": len(depts), "departments": depts}


@app.post("/v1/orgs/{org_id}/departments")
async def org_create_department(org_id: str, body: DeptCreateIn,
                                user: Dict = Depends(auth.current_user)):
    """新建部门（可选父部门）。仅组织 owner/admin 可操作。"""
    try:
        _require_org_admin(org_id, user["id"])
        dept = repo.create_department(org_id, body.name, body.parent_id)
    except repo.Forbidden:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "仅 owner/admin 可管理部门")
    except repo.NotFound as e:
        raise HTTPException(status.HTTP_404_NOT_FOUND, str(e))
    except ValueError as e:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, str(e))
    repo.add_audit(user["id"], "dept_create", target=dept["id"],
                   detail=f"org={org_id}, name={dept['name']}, parent={dept.get('parent_id')}")
    return {"department": dept}


@app.patch("/v1/orgs/{org_id}/departments/{dept_id}")
async def org_update_department(org_id: str, dept_id: str, body: DeptUpdateIn,
                                user: Dict = Depends(auth.current_user)):
    """改名 / 移动部门（移动会改写整棵子树的物化路径）。仅 owner/admin。"""
    raw = body.model_dump(exclude_unset=True)
    if not raw:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "没有可更新的字段")
    # D5-6 预算字段（"__unset__"=未传；None=清除预算）
    try:
        b_cny = _budget_cny(raw["budget_cny"]) if "budget_cny" in raw else "__unset__"
        b_tok = _budget_tokens(raw["budget_tokens"]) if "budget_tokens" in raw else "__unset__"
        b_act = _budget_action(raw["budget_action"]) if "budget_action" in raw else "__unset__"
    except ValueError as e:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, str(e))
    try:
        _require_org_admin(org_id, user["id"])
        dept = repo.update_department(
            org_id, dept_id,
            name=raw.get("name") if "name" in raw else None,
            parent_id=(raw["parent_id"] if "parent_id" in raw else "__unset__"),
            budget_cny=b_cny, budget_tokens=b_tok, budget_action=b_act,
        )
    except repo.Forbidden:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "仅 owner/admin 可管理部门")
    except repo.NotFound as e:
        raise HTTPException(status.HTTP_404_NOT_FOUND, str(e))
    except ValueError as e:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, str(e))
    detail = "; ".join(f"{k}={raw[k]}" for k in raw)
    repo.add_audit(user["id"], "dept_update", target=dept_id,
                   detail=f"org={org_id}; {detail}")
    return {"department": dept}


@app.delete("/v1/orgs/{org_id}/departments/{dept_id}")
async def org_delete_department(org_id: str, dept_id: str,
                                user: Dict = Depends(auth.current_user)):
    """删除部门：要求无子部门且无成员（避免把用户挂到不存在的部门）。"""
    try:
        _require_org_admin(org_id, user["id"])
        repo.delete_department(org_id, dept_id)
    except repo.Forbidden:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "仅 owner/admin 可管理部门")
    except repo.NotFound as e:
        raise HTTPException(status.HTTP_404_NOT_FOUND, str(e))
    except ValueError as e:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, str(e))
    repo.add_audit(user["id"], "dept_delete", target=dept_id, detail=f"org={org_id}")
    return {"status": "deleted", "dept_id": dept_id}


@app.post("/v1/orgs/{org_id}/departments/{dept_id}/members")
async def org_assign_department(org_id: str, dept_id: str, body: DeptAssignIn,
                                user: Dict = Depends(auth.current_user)):
    """把组织成员分配到部门（写 users.dept_id，ABAC 部门判定立即生效）。"""
    try:
        _require_org_admin(org_id, user["id"])
        u = repo.assign_user_department(org_id, dept_id, body.user_id)
    except repo.Forbidden as e:
        raise HTTPException(status.HTTP_403_FORBIDDEN, str(e))
    except repo.NotFound as e:
        raise HTTPException(status.HTTP_404_NOT_FOUND, str(e))
    except ValueError as e:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, str(e))
    repo.add_audit(user["id"], "dept_assign_member", target=dept_id,
                   detail=f"org={org_id}, member={body.user_id}")
    return {"status": "assigned", "dept_id": dept_id, "user_id": body.user_id,
            "user": _public_user(u)}


@app.delete("/v1/orgs/{org_id}/departments/{dept_id}/members/{member_id}")
async def org_remove_department_member(org_id: str, dept_id: str, member_id: str,
                                       user: Dict = Depends(auth.current_user)):
    """把成员从本部门移除（只清 dept_id，不退出组织）。"""
    try:
        _require_org_admin(org_id, user["id"])
        u = repo.remove_user_department(org_id, dept_id, member_id)
    except repo.Forbidden as e:
        raise HTTPException(status.HTTP_403_FORBIDDEN, str(e))
    except repo.NotFound as e:
        raise HTTPException(status.HTTP_404_NOT_FOUND, str(e))
    except ValueError as e:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, str(e))
    repo.add_audit(user["id"], "dept_remove_member", target=dept_id,
                   detail=f"org={org_id}, member={member_id}")
    return {"status": "removed", "dept_id": dept_id, "user_id": member_id,
            "user": _public_user(u)}


def _require_org_admin(org_id: str, user_id: str) -> None:
    """确认 user 在 org 里是 owner 或 admin；否则 Forbidden。"""
    role = repo.get_membership(org_id, user_id)
    if role is None:
        raise repo.Forbidden(f"无权访问组织: {org_id}")
    if role["role"] not in ("owner", "admin"):
        raise repo.Forbidden("仅 owner/admin 可管理成员")


# ---------------------------------------------------------------------------
# 前端
# ---------------------------------------------------------------------------
@app.get("/", include_in_schema=False)
async def index():
    # 依次回落：index_v2.html（语析布局）→ index.html（P1 旧版）
    for name in ("index_v2.html", "index.html"):
        p = WEB_DIR / name
        if p.exists():
            return FileResponse(p)
    return JSONResponse({"message": "明辨平台运行中（前端文件缺失）"})


if __name__ == "__main__":
    import uvicorn
    uvicorn.run("src.api.server:app", host=settings.host, port=settings.port, reload=False)
