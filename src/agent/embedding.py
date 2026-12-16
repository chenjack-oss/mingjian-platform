# -*- coding: utf-8 -*-
"""记忆 embedding 可插拔层：BGE-M3（dense + sparse）或 mock（本地无 torch 降级）。

## 为什么可插拔

BGE-M3 依赖 torch + FlagEmbedding（CPU 密集，加载慢），这两个只在服务器 worker 容器
里有（`requirements-rag.txt`）。本地开发/单测环境没有，硬 import 会直接崩。
所以这里做「后端探测」：
  - 有 torch + FlagEmbedding → BGE-M3（真实 dense + sparse）
  - 没有 → mock（hash 伪向量，只保证「逻辑跑通」，不保证「检索质量」）

生产（服务器）走 BGE-M3；本地测试走 mock，验证代码路径。

## 为什么 BGE-M3 而不是「轻量模型 + BM25」

BGE-M3 是「多功能」模型，一个模型同时输出：
  - dense（稠密向量，1024 维）→ 语义检索
  - sparse（词项权重，learned sparse）→ 关键词检索（效果优于传统 BM25）
所以用 BGE-M3 = 一步到位拿到「语义 + 关键词」，不用两个组件拼。

## 懒加载

BGE-M3 加载慢（数秒~几十秒）且占内存，所以首次 encode 时才加载，不在 import 时加载。
这样明辨 api 容器 import 本模块不会拖慢启动；真正调用 encode 的是 worker（异步提取）
和请求链路（检索注入），它们会触发懒加载。

## 环境变量

MJ_EMBEDDING_BACKEND：auto（默认，自动探测）/ bge-m3（强制）/ mock（强制）
BGE_M3_PATH：本地权重路径（缺省走 HuggingFace 'BAAI/bge-m3'）
"""
from __future__ import annotations

import hashlib
import os
from typing import Dict, List, Optional

from src.observe.logging_setup import get_logger

logger = get_logger(__name__)

_DIM = 1024  # BGE-M3 dense 维度
_backend: Optional[str] = None
_model = None


def _detect() -> str:
    """探测后端：强制 > 自动探测。"""
    forced = (os.getenv("MJ_EMBEDDING_BACKEND") or "auto").strip().lower()
    if forced in ("bge-m3", "bge", "bge_m3"):
        return "bge-m3"
    if forced == "mock":
        return "mock"
    # auto：有 torch + FlagEmbedding 就 bge-m3，否则 mock
    try:
        import torch  # noqa: F401
        import FlagEmbedding  # noqa: F401
        return "bge-m3"
    except ImportError:
        return "mock"


def backend() -> str:
    global _backend
    if _backend is None:
        _backend = _detect()
    return _backend


def _load_bge_m3():
    """懒加载 BGE-M3 模型（模块级单例）。加载失败返回 None，调用方降级 mock。"""
    global _model
    if _model is not None:
        return _model
    try:
        from FlagEmbedding import BGEM3FlagModel
        path = os.getenv("BGE_M3_PATH") or "BAAI/bge-m3"
        logger.info(f"[embedding] 加载 BGE-M3：{path}")
        _model = BGEM3FlagModel(path, use_fp16=False)
    except Exception as e:  # noqa: BLE001 加载失败降级 mock，不致命
        logger.warning(f"[embedding] BGE-M3 加载失败（降级 mock）: {type(e).__name__}: {e}")
        _model = None
    return _model


def _mock_dense(text: str) -> List[float]:
    """mock 稠密向量：文本 hash 展开成 1024 维伪向量。只保证逻辑跑通，无语义。"""
    h = hashlib.sha256(text.encode("utf-8")).digest()
    vec = []
    i = 0
    while len(vec) < _DIM:
        for b in h:
            vec.append(((b / 255.0) - 0.5) * 2.0)
            i += 1
            if len(vec) >= _DIM:
                break
    return vec


def _mock_sparse(text: str) -> Dict[str, float]:
    """mock 稀疏权重：按字符拆词，权重固定。只保证逻辑跑通。"""
    out: Dict[str, float] = {}
    for ch in text:
        out[ch] = out.get(ch, 0.0) + 1.0
    return out


def warm() -> bool:
    """启动预热：提前加载 BGE-M3 权重并真编码一句。

    为什么：懒加载会让**第一个真实请求**承担数秒的加载时间（线上实测首问 6s，
    热态 1s）。启动后台预热一次，用户就不需要为冷启动买单。
    失败不致命（返回 False，调用方忽略）。
    """
    if backend() != "bge-m3":
        return False
    model = _load_bge_m3()
    if model is None:
        return False
    try:
        encode_dense("预热")
        encode_sparse("预热")
        return True
    except Exception as e:  # noqa: BLE001
        logger.warning(f"[embedding] 预热失败（忽略）: {type(e).__name__}: {e}")
        return False


def encode_dense(text: str) -> List[float]:
    """稠密向量（语义检索用）。同步 CPU 密集，调用方应放到 to_thread。"""
    text = (text or "").strip()
    if not text:
        return [0.0] * _DIM
    if backend() == "bge-m3":
        model = _load_bge_m3()
        if model is not None:
            try:
                out = model.encode(
                    [text], return_dense=True, return_sparse=False,
                    return_colbert_vecs=False)
                d = out.get("dense_vecs")
                if d is not None and len(d) > 0:
                    return [float(x) for x in d[0]]
            except Exception as e:  # noqa: BLE001
                logger.warning(f"[embedding] BGE-M3 dense 编码失败（降级 mock）: {e}")
    return _mock_dense(text)


def encode_sparse(text: str) -> Dict[str, float]:
    """稀疏权重（关键词检索用）。同步 CPU 密集，调用方应放到 to_thread。"""
    text = (text or "").strip()
    if not text:
        return {}
    if backend() == "bge-m3":
        model = _load_bge_m3()
        if model is not None:
            try:
                out = model.encode(
                    [text], return_dense=False, return_sparse=True,
                    return_colbert_vecs=False)
                w = out.get("lexical_weights")
                if w is not None and len(w) > 0:
                    return {str(k): float(v) for k, v in w[0].items()}
            except Exception as e:  # noqa: BLE001
                logger.warning(f"[embedding] BGE-M3 sparse 编码失败（降级 mock）: {e}")
    return _mock_sparse(text)


def dim() -> int:
    return _DIM
