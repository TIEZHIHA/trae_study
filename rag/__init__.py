# -*- coding: utf-8 -*-
"""方案 B：RAG 检索问答（Qdrant + Ollama embedding，SQLite 元数据与降级镜像）。"""
from .pipeline import answer, status, summary

__all__ = ["answer", "status", "summary"]
