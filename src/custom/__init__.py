"""Horizon 本地自定义扩展包统一入口。

设计目标：
- 将本仓库 Fork 后的个性化增强集中收敛在独立目录 `src/custom/` 下，
  保持上游核心源码（`src/models.py`、`src/processing/selection.py`、`src/processing/profiles.py`、
  内置 `profiles/*/enrichment.md` 等）零改动，最大限度减少后续同步上游代码时的合并冲突。
- 支持通过环境变量 `HORIZON_DISABLE_CUSTOM_EXTENSIONS=1` 一键禁用全部自定义扩展，
  方便排查或对比上游纯净行为。
"""

from __future__ import annotations

import os

from .hooks import register_module_patches
from .models_ext import patch_models_module
from .profiles_ext import patch_profiles_module
from .selection_ext import patch_selection_module

# 禁用自定义扩展的环境变量开关值集合
_TRUTHY_DISABLE_VALUES = frozenset({"1", "true", "yes", "on"})

# 需要延迟挂载补丁的上游模块映射表
_TARGET_MODULE_PATCHES = {
    "src.models": patch_models_module,
    "src.processing.profiles": patch_profiles_module,
    "src.processing.selection": patch_selection_module,
}


def is_custom_extensions_disabled() -> bool:
    """检查用户是否通过环境变量显式禁用了自定义扩展。"""
    raw = os.environ.get("HORIZON_DISABLE_CUSTOM_EXTENSIONS", "").strip().lower()
    return raw in _TRUTHY_DISABLE_VALUES


def install_custom_extensions() -> None:
    """注册全部本地自定义扩展（幂等，可安全重复调用）。"""
    # 若用户设置了禁用环境变量，则跳过全部外挂扩展，退回纯净上游行为
    if is_custom_extensions_disabled():
        return
    register_module_patches(_TARGET_MODULE_PATCHES)
