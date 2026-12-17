# -*- coding: utf-8 -*-
"""内容安全与 PII 双向闸门（D8-9）。

门控（档位 / 工具白名单 / 权限）管「做不到」；这里管「不该带出去 / 不该说」：
  - **输入闸门**（请求入口，落库与调模型之前）：用户输入里的敏感个人信息
    （手机号 / 身份证号 / 银行卡号 / 邮箱 / 座机号）按策略**脱敏**或**拒绝**，
    避免原文外发到外部模型、落进 messages、进 trace 与审计；
    可配置违规词表直接拒绝；可选外部审核服务（HTTP 网关）。
  - **输出闸门**（回答返回前 / 落库前）：模型 / RAG / 记忆带出来的 PII 同理脱敏或拦截，
    违规词表命中替换为固定拒答文案；流式输出用增量缓冲保证跨 chunk 的 PII 不被拆开泄漏。

设计原则（诚实边界，可追问）：
  1. **默认零外部依赖**：PII 检测是确定性正则 + 校验位（身份证 GB 11643 校验码、
     银行卡 Luhn、身份证日期合法性），不假装是语义分类器 —— 它只认「格式上能确认」
     的号码，宁可漏掉变形写法（空格/全角/图片里的 PII）也不误伤订单号、流水号。
  2. **动作可配**：PII 支持 off / mask / block；词表命中支持 off / block。
     默认 input=mask（保护优先且不打断业务）、output=mask、词表为空（不误伤）。
  3. **外部审核可插拔**：配置 `MJ_MODERATION_URL` 后输入/输出都过审核网关
     （POST {"content": ...}，返回 OpenAI-Moderation 风格或 {"flagged": bool, "categories": [...]}），
     超时/不可用时按 `MJ_MODERATION_FAIL_OPEN` 决定放行（默认可用性优先）或拦截（合规优先）。
  4. **审计与日志绝不落原文**：只记 direction / 命中的类型计数 / reason（类别或规则名），
     原始 PII 不进 audit、不进 meta、不进日志。
"""
from __future__ import annotations

import datetime as _dt
import json
import re
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Tuple

from src.config import settings
from src.observe import metrics as _metrics
from src.observe.logging_setup import get_logger

logger = get_logger(__name__)

# ---------------------------------------------------------------------------
# PII 规则
# ---------------------------------------------------------------------------
# 说明：边界用 ASCII 字母数字（不是 \w，\w 含中文），避免把「订单号AB13812345678」
# 里的数字段当手机号误伤；同时 Chinese 文本「手机是13812345678」仍能命中（前面是汉字）。
_ID_RE = re.compile(
    r"(?<![0-9A-Za-z])"
    r"([1-9]\d{5}(?:19|20)\d{2}(?:0[1-9]|1[0-2])(?:0[1-9]|[12]\d|3[01])\d{3}[0-9Xx])"
    r"(?![0-9A-Za-z])"
)
_EMAIL_RE = re.compile(
    r"(?<![A-Za-z0-9._%+-])[A-Za-z0-9._%+-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*\.[A-Za-z]{2,}"
)
# 16~19 位数字，可带空格/连字符分组（如 6222 0212 3456 7890 127）
_BANK_RE = re.compile(r"(?<![0-9A-Za-z])(?<!\d[ -])(?:\d[ -]?){15,18}\d(?![0-9A-Za-z])")
_MOBILE_RE = re.compile(r"(?<![0-9A-Za-z])(?:\+?86[- ]?)?1[3-9]\d{9}(?![0-9A-Za-z])")
# 座机强制要求区号与号码之间的连字符，否则 10~12 位纯数字（订单号/流水号）误伤率太高
_LANDLINE_RE = re.compile(r"(?<![0-9A-Za-z])0\d{2,3}-\d{7,8}(?![0-9A-Za-z])")

_ID_WEIGHTS = (7, 9, 10, 5, 8, 4, 2, 1, 6, 3, 7, 9, 10, 5, 8, 4, 2)
_ID_CHECK = "10X98765432"

KIND_LABEL = {
    "mobile": "手机号",
    "idcard": "身份证号",
    "bankcard": "银行卡号",
    "email": "邮箱",
    "landline": "座机号",
}
KINDS = tuple(KIND_LABEL)

PII_ACTIONS = ("off", "mask", "block")
BLOCK_ACTIONS = ("off", "block")

# 输出被拦截时替换成的固定文案（不含原文，不进入缓存）
BLOCKED_OUTPUT_TEXT = "抱歉，该回答未通过内容安全审核，已被拦截。"
# 记忆列表单条被拦截时的占位文案（不删库，仅隐藏；原文不返回）
BLOCKED_MEMORY_TEXT = "[该条记忆未通过内容安全审核，已隐藏]"


@dataclass(frozen=True)
class Finding:
    kind: str
    start: int
    end: int
    text: str


@dataclass
class GateResult:
    """一次闸门判定的结果。

    action: pass（无命中）/ mask（已脱敏）/ block（拒绝）
    hits: 命中类型 → 次数（pii: mobile/idcard/...；blocklist；moderation）
    reason: 拦截原因（不含原文，如 "pii:mobile" / "blocklist" / "moderation:hate"）
    """
    text: str = ""
    action: str = "pass"
    hits: Dict[str, int] = field(default_factory=dict)
    masked_chars: int = 0
    reason: str = ""

    def to_meta(self) -> Optional[Dict[str, Any]]:
        """写进响应 meta.safety 的摘要（pass 返回 None，不污染正常响应）。"""
        if self.action == "pass":
            return None
        d: Dict[str, Any] = {"action": self.action}
        if self.hits:
            d["hits"] = dict(self.hits)
        if self.masked_chars:
            d["masked_chars"] = self.masked_chars
        if self.reason:
            d["reason"] = self.reason
        return d


def _luhn_ok(digits: str) -> bool:
    total = 0
    for i, ch in enumerate(reversed(digits)):
        d = int(ch)
        if i % 2 == 1:
            d *= 2
            if d > 9:
                d -= 9
        total += d
    return total % 10 == 0


def _valid_id(s: str) -> bool:
    if len(s) != 18:
        return False
    try:
        _dt.date(int(s[6:10]), int(s[10:12]), int(s[12:14]))
    except ValueError:
        return False
    total = sum(int(s[i]) * _ID_WEIGHTS[i] for i in range(17))
    return s[17].upper() == _ID_CHECK[total % 11]


def scan_pii(text: str) -> List[Finding]:
    """扫描文本里的 PII（带校验位，宁漏不误伤）。返回按位置升序、互不重叠的命中列表。"""
    if not text:
        return []
    found: List[Finding] = []
    occupied: List[Tuple[int, int]] = []

    def _free(s: int, e: int) -> bool:
        return not any(s < oe and e > os_ for os_, oe in occupied)

    def _add(kind: str, s: int, e: int) -> None:
        found.append(Finding(kind, s, e, text[s:e]))
        occupied.append((s, e))

    # 身份证：18 位 + GB 11643 校验位 + 日期合法
    for m in _ID_RE.finditer(text):
        if _valid_id(m.group(1)):
            _add("idcard", m.start(), m.end())
    # 邮箱先于手机号：13812345678@qq.com 应整段按邮箱脱敏，而不是留个 @qq.com
    for m in _EMAIL_RE.finditer(text):
        if _free(m.start(), m.end()):
            _add("email", m.start(), m.end())
    # 银行卡：16~19 位 + Luhn 校验（允许空格/连字符分组）
    for m in _BANK_RE.finditer(text):
        if not _free(m.start(), m.end()):
            continue
        digits = re.sub(r"[ -]", "", m.group(0))
        if 16 <= len(digits) <= 19 and _luhn_ok(digits):
            _add("bankcard", m.start(), m.end())
    for kind, rx in (("mobile", _MOBILE_RE), ("landline", _LANDLINE_RE)):
        for m in rx.finditer(text):
            if _free(m.start(), m.end()):
                _add(kind, m.start(), m.end())
    found.sort(key=lambda f: f.start)
    return found


def _placeholder(kind: str) -> str:
    return f"[{KIND_LABEL.get(kind, kind)}已脱敏]"


def mask_pii(text: str, findings: Optional[List[Finding]] = None
             ) -> Tuple[str, Dict[str, int], int]:
    """把命中的 PII 替换为占位符。返回 (脱敏文本, 类型计数, 被替换原文字符数)。"""
    fs = scan_pii(text) if findings is None else findings
    if not fs:
        return text, {}, 0
    out: List[str] = []
    pos = 0
    hits: Dict[str, int] = {}
    chars = 0
    for f in fs:
        if f.start < pos:          # 理论上不会发生（scan 已去重叠），防御性跳过
            continue
        out.append(text[pos:f.start])
        out.append(_placeholder(f.kind))
        hits[f.kind] = hits.get(f.kind, 0) + 1
        chars += f.end - f.start
        pos = f.end
    out.append(text[pos:])
    return "".join(out), hits, chars


# ---------------------------------------------------------------------------
# 策略与判定
# ---------------------------------------------------------------------------
def _norm_pii(v: Any) -> str:
    s = str(v or "").strip().lower()
    return s if s in PII_ACTIONS else "mask"


def _norm_block(v: Any) -> str:
    s = str(v or "").strip().lower()
    return s if s in BLOCK_ACTIONS else "block"


def blocklist_terms() -> List[str]:
    """解析 MJ_CONTENT_BLOCKLIST（中英文逗号/换行分隔，大小写不敏感，去重）。"""
    raw = settings.content_blocklist or ""
    parts = re.split(r"[,，\n\r]+", raw)
    seen = set()
    out: List[str] = []
    for p in parts:
        t = p.strip()
        if t and t.lower() not in seen:
            seen.add(t.lower())
            out.append(t)
    return out


def policy(direction: str) -> Dict[str, Any]:
    """取某方向的当前策略（每次现读 settings，改 env/单测 monkeypatch 立即生效）。"""
    if direction == "input":
        pii, blk = _norm_pii(settings.pii_input_action), _norm_block(settings.content_input_action)
    else:
        pii, blk = _norm_pii(settings.pii_output_action), _norm_block(settings.content_output_action)
    return {
        "pii": pii,
        "blocklist": blocklist_terms(),
        "blocklist_action": blk,
        "moderation": bool(settings.moderation_url),
    }


def find_blocklist(text: str, terms: Optional[List[str]] = None) -> List[str]:
    """返回文本命中的词表项（大小写不敏感子串匹配）。"""
    if not text:
        return []
    ts = blocklist_terms() if terms is None else terms
    low = text.lower()
    return [t for t in ts if t.lower() in low]


def gate_local(text: str, direction: str = "input") -> GateResult:
    """本地规则判定（纯函数，不调外部服务、不记指标）。"""
    text = text or ""
    if not text.strip():
        return GateResult(text=text)
    pol = policy(direction)
    # 1) 违规词表（优先级最高：命中即拦截，不再做脱敏）
    if pol["blocklist"] and pol["blocklist_action"] == "block":
        hits_terms = find_blocklist(text, pol["blocklist"])
        if hits_terms:
            return GateResult(text=text, action="block", hits={"blocklist": len(hits_terms)},
                              reason="blocklist")
    # 2) PII
    action = pol["pii"]
    if action != "off":
        fs = scan_pii(text)
        if fs:
            counts: Dict[str, int] = {}
            for f in fs:
                counts[f.kind] = counts.get(f.kind, 0) + 1
            if action == "block":
                return GateResult(text=text, action="block", hits=counts, masked_chars=0,
                                  reason="pii:" + ",".join(sorted(counts)))
            masked, mhits, chars = mask_pii(text, fs)
            return GateResult(text=masked, action="mask", hits=mhits,
                              masked_chars=chars, reason="")
    return GateResult(text=text)


def block_message(direction: str, res: GateResult, label: str = "输入") -> str:
    """把拦截结果翻译成给调用方的可读说明（绝不回显原文/命中词）。

    label：主体称谓（默认「输入」；反馈备注等入口可传「反馈备注」）。
    """
    if res.reason.startswith("pii"):
        labels = "、".join(KIND_LABEL.get(k, k) for k in sorted(res.hits))
        if direction == "input":
            return (f"{label}包含敏感个人信息（{labels}），按当前内容安全策略拒绝处理；"
                    f"可先自行脱敏后重试")
        return "回答包含敏感个人信息，按当前内容安全策略已拦截"
    if res.reason == "blocklist":
        return f"{label}命中内容安全策略（违规词表），已被拦截"
    if res.reason.startswith("moderation"):
        return f"{label}未通过外部内容审核，已被拦截"
    if res.reason == "moderation_unavailable":
        return "外部内容审核服务不可用，按合规策略（fail-closed）已拦截，请稍后重试"
    return f"{label}未通过内容安全策略"


# ---------------------------------------------------------------------------
# 外部审核（可选）
# ---------------------------------------------------------------------------
# 仅单测注入 httpx.MockTransport；生产为 None（走真实网络）
_MODERATION_TRANSPORT = None


def parse_moderation(data: Any) -> Tuple[bool, List[str]]:
    """解析审核响应：兼容 {"flagged", "categories"} 与 OpenAI Moderation 的 results[0]。"""
    flagged = False
    cats_raw: Any = []
    if isinstance(data, dict):
        results = data.get("results")
        if isinstance(results, list) and results and isinstance(results[0], dict):
            flagged = bool(results[0].get("flagged"))
            cats_raw = results[0].get("categories") or {}
        else:
            flagged = bool(data.get("flagged"))
            cats_raw = data.get("categories") or []
    if isinstance(cats_raw, dict):
        cats = [str(k) for k, v in cats_raw.items() if v]
    elif isinstance(cats_raw, (list, tuple)):
        cats = [str(x) for x in cats_raw]
    else:
        cats = []
    return flagged, cats


async def moderate(text: str) -> Optional[Dict[str, Any]]:
    """调外部审核网关；未配置 URL 返回 None；网络/解析失败返回 {"error": True,...}。"""
    url = settings.moderation_url
    if not url:
        return None
    import httpx
    headers = {"Content-Type": "application/json"}
    if settings.moderation_api_key:
        headers["Authorization"] = f"Bearer {settings.moderation_api_key}"
    try:
        async with httpx.AsyncClient(timeout=settings.moderation_timeout,
                                     transport=_MODERATION_TRANSPORT) as cli:
            resp = await cli.post(url, json={"content": text}, headers=headers)
            resp.raise_for_status()
            data = resp.json()
    except Exception as e:      # noqa: BLE001 外部审核故障按策略降级，不拖垮主链路
        logger.warning(f"[content_gate] 外部审核不可用: {type(e).__name__}: {e}")
        return {"flagged": False, "categories": [], "error": True}
    flagged, cats = parse_moderation(data)
    return {"flagged": flagged, "categories": cats, "error": False}


# ---------------------------------------------------------------------------
# 观察：指标 + 审计（永不落原文）
# ---------------------------------------------------------------------------
def observe(direction: str, res: Optional[GateResult], user_id: str = "",
            session_id: str = "") -> None:
    """记录闸门动作：Prometheus 指标（direction×action×kind）+ 拦截审计。"""
    if res is None or res.action == "pass":
        return
    for kind, n in (res.hits or {}).items():
        try:
            _metrics.record_content_gate(direction, res.action, kind, int(n or 1))
        except Exception:       # noqa: BLE001 监控是旁路
            pass
    if res.action == "block":
        try:
            from src.db import repo
            repo.add_audit(
                user_id or "", "content_blocked",
                target=session_id or None,
                detail=(f"direction={direction}; reason={res.reason or 'blocked'}; "
                        f"hits={json.dumps(res.hits, ensure_ascii=False, sort_keys=True)}"),
            )
        except Exception:       # noqa: BLE001 审计是旁路
            pass


async def _gate(text: str, direction: str, *, user_id: str = "",
                session_id: str = "") -> GateResult:
    res = gate_local(text, direction)
    # 外部审核：只在本地已脱敏后的文本上调用（不把原始 PII 再发给第三方），
    # 本地已拦截（词表 / PII=block）则不再调用。
    if res.action != "block" and settings.moderation_url and res.text.strip():
        mod = await moderate(res.text)
        if mod is not None:
            if mod.get("flagged"):
                hits = dict(res.hits)
                hits["moderation"] = 1
                res = GateResult(
                    text=res.text, action="block", hits=hits,
                    masked_chars=res.masked_chars,
                    reason="moderation:" + (",".join(mod.get("categories") or []) or "flagged"))
            elif mod.get("error"):
                if not settings.moderation_fail_open:
                    hits = dict(res.hits)
                    hits["moderation"] = 1
                    res = GateResult(text=res.text, action="block", hits=hits,
                                     masked_chars=res.masked_chars,
                                     reason="moderation_unavailable")
                else:
                    # fail-open：放行并留一条 error 指标，便于告警「审核服务挂了」
                    try:
                        _metrics.record_content_gate(direction, "error", "moderation")
                    except Exception:   # noqa: BLE001
                        pass
    observe(direction, res, user_id=user_id, session_id=session_id)
    return res


def gate_sync(text: str, direction: str = "output", *, user_id: str = "",
              session_id: str = "") -> GateResult:
    """同步边界用的闸门（只跑本地确定性规则 + 留痕，不调外部审核）。

    用于同步上下文：上传文件读取成文本、记忆列表/记忆写入/提示词注入、
    反馈备注等 —— 这些路径不能 await 外部审核网关（会阻塞事件循环或拖慢
    纯函数调用），但 PII 脱敏 / 词表拦截的本地规则必须与主链路同一口径。
    需要外部审核的入口（聊天/任务/反馈提交）走 `gate_input` / `gate_output`。
    """
    res = gate_local(text, direction)
    observe(direction, res, user_id=user_id, session_id=session_id)
    return res


async def gate_input(text: str, *, user_id: str = "", session_id: str = "") -> GateResult:
    """输入闸门（请求入口调用）。"""
    return await _gate(text, "input", user_id=user_id, session_id=session_id)


async def gate_output(text: str, *, user_id: str = "", session_id: str = "") -> GateResult:
    """输出闸门（回答返回/落库前调用）。"""
    return await _gate(text, "output", user_id=user_id, session_id=session_id)


# ---------------------------------------------------------------------------
# 请求上下文传递（把输入闸门结果带进 service / stream 的 meta.safety）
# ---------------------------------------------------------------------------
_INPUT_CTX: ContextVar[Optional[Dict[str, Any]]] = ContextVar("mj_content_input", default=None)


@contextmanager
def bind_input(meta: Optional[Dict[str, Any]]):
    """绑定输入闸门摘要（ContextVar，异步任务跨进程后不会带过去 —— 已知边界）。"""
    tok = _INPUT_CTX.set(meta or None)
    try:
        yield
    finally:
        _INPUT_CTX.reset(tok)


def current_input() -> Optional[Dict[str, Any]]:
    return _INPUT_CTX.get()


def meta_for(gate_out: Optional[GateResult] = None) -> Optional[Dict[str, Any]]:
    """汇总 meta.safety：input（当前上下文里的）+ output（本次输出闸门）。"""
    safety: Dict[str, Any] = {}
    inp = current_input()
    if inp:
        safety["input"] = inp
    if gate_out is not None:
        out = gate_out.to_meta()
        if out:
            safety["output"] = out
    return safety or None


# ---------------------------------------------------------------------------
# 流式输出增量脱敏
# ---------------------------------------------------------------------------
class StreamMasker:
    """流式输出的增量 PII 脱敏器。

    为什么需要流式脱敏而不是逐 chunk 正则：手机号/身份证可能被模型拆在两个 token
    里（"138" + "12345678"），逐 chunk 匹配两边都看不出完整号码，最后原样流给了浏览器。

    做法（按「未结束的 ASCII token」而不是固定长度窗口）：
      所有 PII 都由 ASCII 字符构成（数字 / 字母 / 邮箱符号 / 连字符），且落在一个连续
      token 内（跨空格分组的银行卡与 "+86 " 前缀按「数字+分隔+数字」合并成同一个待定串）。
      所以只需要**扣住末尾这个还没结束的 token**，等分隔符（中文/标点/换行/普通空格）
      到齐后再扫描并脱敏，然后把前面已确定的部分发出去。
      - 中文内容立即流式发出（汉字本身就是分隔符），不牺牲打字机体验；
      - 英文单词只延迟到词尾；长邮箱/长号码延迟到 token 结束（宁可多等也不劈开）；
      - 流真正的末尾由调用方 flush() 补发。

    已知边界：只处理 PII 脱敏（mask）。若输出侧配了 block（词表拦截 / PII=block /
    外部审核），调用方必须走整段缓冲模式（stream_requires_buffering()），因为已发出的
    token 无法收回。
    """

    def __init__(self) -> None:
        self._buf = ""
        self.hits: Dict[str, int] = {}
        self.masked_chars = 0
        self.masked = False

    @staticmethod
    def _is_tok(ch: str) -> bool:
        # PII 的字符集：数字 / 字母 / 邮箱符号（与邮箱正则的 local/domain 字符集一致）。
        # 不含空格：普通英文单词只在词尾前被短暂扣住，不会把整句都拖住。
        return ch.isascii() and (ch.isalnum() or ch in "@._%+-")

    @classmethod
    def _unfinished_start(cls, buf: str) -> int:
        """返回「尾部尚未结束的候选 token」起点；没有则返回 len(buf)（全部可发）。"""
        n = len(buf)
        if n == 0:
            return 0
        i = n
        # 末尾是空格/连字符且前面紧邻数字：可能是银行卡分组 / +86 前缀 / 区号连字符的中间态
        if buf[i - 1] in " -":
            j = i - 1
            while j > 0 and buf[j - 1] in " -":
                j -= 1
            if j > 0 and buf[j - 1].isdigit():
                i = j
            else:
                return n
        if i == 0 or not cls._is_tok(buf[i - 1]):
            return n
        j = i
        while j > 0 and cls._is_tok(buf[j - 1]):
            j -= 1
        # 跨空格/连字符分组的数字（6222 0212 3456 ...）：向左吞并相邻数字组，
        # 否则前几组会以「未命中」状态先流出去
        while (j >= 2 and buf[j - 1] in " -" and buf[j - 2].isdigit()
               and buf[j].isdigit()):
            k = j - 2
            while k > 0 and buf[k - 1].isdigit():
                k -= 1
            j = k
        return j

    def _mask(self, text: str) -> str:
        masked, hits, chars = mask_pii(text)
        if hits:
            self.masked = True
            for k, n in hits.items():
                self.hits[k] = self.hits.get(k, 0) + n
            self.masked_chars += chars
        return masked

    def feed(self, delta: str) -> str:
        """喂入模型增量文本，返回可以安全发出的（已脱敏）前缀（可能为空串）。"""
        if delta:
            self._buf += delta
        cut = self._unfinished_start(self._buf)
        if cut <= 0:
            return ""
        # 防御性：任何已识别的 PII 匹配都不跨切点（虽然 token 边界已保证）
        for f in scan_pii(self._buf):
            if f.start < cut < f.end:
                cut = f.start
        if cut <= 0:
            return ""
        prefix, self._buf = self._buf[:cut], self._buf[cut:]
        return self._mask(prefix)

    def flush(self) -> str:
        """流结束：把扣住的尾部脱敏后发出。"""
        buf, self._buf = self._buf, ""
        return self._mask(buf) if buf else ""

    def result(self) -> GateResult:
        if not self.masked:
            return GateResult()
        return GateResult(text="", action="mask", hits=dict(self.hits),
                          masked_chars=self.masked_chars, reason="")


def stream_requires_buffering() -> bool:
    """流式输出是否需要整段缓冲（先审完再发）。

    只有「纯 PII 脱敏」可以边流边脱敏；任何需要拦截（block）的策略 —— 输出词表
    拦截、PII=block、外部审核 —— 都必须先看完整段再决定，因为已发出的 token 收不回。
    """
    pol = policy("output")
    if pol["moderation"]:
        return True
    if pol["pii"] == "block":
        return True
    if pol["blocklist"] and pol["blocklist_action"] == "block":
        return True
    return False


def output_pii_masks() -> bool:
    """输出侧是否处于「只做 PII 脱敏」的流式可增量模式。"""
    return policy("output")["pii"] == "mask"
