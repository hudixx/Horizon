"""自定义 Profile 提示词扩展：统一注入禁止正文泄漏内部工具引用 ID 的写作约束。

本模块在 `ProfileRegistry.load` 加载各 Profile 之后自动追加通用约束，
无需直接改动上游内置的 `profiles/finance-news/enrichment.md`、`profiles/tech-news/enrichment.md` 等文件，
从而避免合并上游提示词更新时产生文本冲突。
"""

from __future__ import annotations

from dataclasses import replace
from functools import wraps
from types import ModuleType
from typing import Any

# 标记属性名，确保同一模块对象仅应用一次补丁（幂等）
_PATCHED_ATTR = "_horizon_custom_profiles_patched"

# 用于去重检测的关键词：如果某个 Profile 的 enrichment.md 已经写明了该约束，则不重复追加
_RULE_SENTINEL = "internal tool result IDs"

# 统一追加到所有 Profile 富化提示词末尾的写作规则
NO_INLINE_TOOL_ID_RULE = (
    "Never include internal tool result IDs "
    "(such as `tool-1-1`, `(tool-2-1)`, or `（tool-3-2）`) "
    "anywhere inside the visible prose of `title` or any block content "
    "(such as `summary`, `background`, `impact`, or `community_discussion`); "
    "place cited result IDs exclusively in the structured `source_refs` field."
)


def append_no_inline_tool_id_rule(enrichment_prompt: str) -> str:
    """为富化提示词追加“禁止在可见正文中输出内部工具 ID”规则（具备幂等性）。

    Args:
        enrichment_prompt: 原始的 Profile enrichment.md 文本内容。

    Returns:
        追加规则后的提示词；若原提示词已包含该约束则原样返回。
    """
    # 若原提示词中已存在相关约束（例如自定义 Profile 已手写），则不重复拼接
    if _RULE_SENTINEL in enrichment_prompt:
        return enrichment_prompt
    # 去除尾部多余空白后另起一段追加，保证与上游任意段落格式兼容
    stripped = enrichment_prompt.rstrip()
    if not stripped:
        return NO_INLINE_TOOL_ID_RULE
    return f"{stripped}\n\n{NO_INLINE_TOOL_ID_RULE}"


def patch_profiles_module(profiles_module: ModuleType) -> None:
    """包装 `src.processing.profiles.ProfileRegistry.load`，自动为加载的 Profile 注入通用写作规则。"""
    # 若当前模块对象已经打过补丁，直接返回保证幂等
    if getattr(profiles_module, _PATCHED_ATTR, False):
        return

    # 校验上游契约：确保 ProfileRegistry 及其 load 类方法存在
    registry_cls = getattr(profiles_module, "ProfileRegistry", None)
    if registry_cls is None or not hasattr(registry_cls, "load"):
        raise RuntimeError(
            "自定义扩展适配失败：上游 src/processing/profiles.py 缺少 "
            "ProfileRegistry.load，请同步更新 src/custom/profiles_ext.py。"
        )

    # 保存上游原始的 load 方法（注意使用 __func__ 获取未绑定函数以便用 classmethod 重新封装）
    original_load_func = registry_cls.load.__func__

    @classmethod
    @wraps(original_load_func)
    def _wrapped_load(cls: type[Any], *args: Any, **kwargs: Any) -> Any:
        """先调用上游 ProfileRegistry.load 加载全部 Profile，再统一追加防工具 ID 泄漏约束。"""
        registry = original_load_func(cls, *args, **kwargs)
        # 遍历已加载的 LoadedProfile，使用 dataclasses.replace 生成带扩展规则的新冻结实例
        for profile_id, loaded in list(registry._profiles.items()):
            updated_prompt = append_no_inline_tool_id_rule(loaded.enrichment_prompt)
            if updated_prompt != loaded.enrichment_prompt:
                registry._profiles[profile_id] = replace(
                    loaded,
                    enrichment_prompt=updated_prompt,
                )
        return registry

    # 替换类上的 load 方法，覆盖所有调用方（含 ProfileRegistry.from_config）
    registry_cls.load = _wrapped_load
    # 标记已完成扩展注入
    setattr(profiles_module, _PATCHED_ATTR, True)
