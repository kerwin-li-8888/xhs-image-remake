# -*- coding: utf-8 -*-
"""adapters/__init__.py — 生图适配器注册表与按名加载。"""
from __future__ import annotations

from typing import Dict, List, Type

from .ark_seedream import ArkSeedreamAdapter
from .base import AdapterError, BaseAdapter
from .mock import MockAdapter

ADAPTER_REGISTRY: Dict[str, Type[BaseAdapter]] = {
    "mock": MockAdapter,
    "ark_seedream": ArkSeedreamAdapter,
    "seedream": ArkSeedreamAdapter,
}


def list_adapters() -> List[str]:
    return sorted(ADAPTER_REGISTRY.keys())


def get_adapter(name: str, **kwargs) -> BaseAdapter:
    key = (name or "").strip().lower()
    cls = ADAPTER_REGISTRY.get(key)
    if cls is None:
        raise AdapterError(
            f"未知生图适配器: {name!r}（已注册: {', '.join(list_adapters())}）",
            "config",
        )
    return cls(**kwargs)
