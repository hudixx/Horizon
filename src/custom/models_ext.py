"""自定义配置模型扩展：在运行时为 ProfileSettingsConfig 注入保底补齐相关配置字段。

本模块通过 Import Hook 在 `src.models` 加载完毕后自动执行，
避免直接修改上游 `src/models.py`，从而大幅降低后续合并上游代码时的冲突风险。
"""

from __future__ import annotations

from types import ModuleType
from typing import Any, Optional

from pydantic import Field
from pydantic.fields import FieldInfo

# 标记属性名，确保同一模块对象仅应用一次补丁（幂等）
_PATCHED_ATTR = "_horizon_custom_models_patched"


def patch_models_module(models_module: ModuleType) -> None:
    """为 `src.models.ProfileSettingsConfig` 动态注入 `min_items` 与 `min_score_floor` 字段。

    设计说明：
    1. 保留上游 `ConfigDict(extra="forbid")` 严格校验，未知字段仍会被拒绝。
    2. 若未来上游原生支持同名字段，则跳过覆盖，优先尊重上游定义。
    3. 注入后强制重建 `ProfileSettingsConfig`、`ProcessingConfig`、`Config` 的 Pydantic v2 核心校验器。
    """
    # 若当前模块对象已经打过补丁，直接返回保证幂等
    if getattr(models_module, _PATCHED_ATTR, False):
        return

    # 校验上游契约：确保目标模型类仍然存在，若上游改名则第一时间明确报错
    required_models = ("ProfileSettingsConfig", "ProcessingConfig", "Config")
    missing = [name for name in required_models if not hasattr(models_module, name)]
    if missing:
        raise RuntimeError(
            "自定义扩展适配失败：上游 src/models.py 缺少预期模型类 "
            f"{', '.join(missing)}，请同步更新 src/custom/models_ext.py。"
        )

    profile_settings_cls = models_module.ProfileSettingsConfig
    processing_config_cls = models_module.ProcessingConfig
    config_cls = models_module.Config

    # 定义需要补充的自定义字段：(字段名, 类型注解, Field 描述)
    custom_fields: tuple[tuple[str, Any, Any], ...] = (
        (
            # 每栏目最少保底入选条数：当达标条数不足时按高分补齐；为 None 或 0 表示不保底
            "min_items",
            Optional[int],
            Field(default=None, ge=0),
        ),
        (
            # 触发保底补齐时的最低分数底线：低于该分数的彻底无关/噪音条目不会被强行补入
            "min_score_floor",
            float,
            Field(default=0.0, ge=0, le=10),
        ),
    )

    # 记录是否有新增字段，若上游未来已原生包含全部字段则无需重建 schema
    added_any = False
    for field_name, annotation, field_spec in custom_fields:
        # 已存在同名字段时跳过，避免覆盖上游原生实现
        if field_name in profile_settings_cls.model_fields:
            continue
        # 写入类注解，保持与正常 Pydantic 模型字段元数据一致
        profile_settings_cls.__annotations__[field_name] = annotation
        # 构造 Pydantic v2 FieldInfo 并注册到 model_fields
        profile_settings_cls.model_fields[field_name] = (
            FieldInfo.from_annotated_attribute(annotation, field_spec)
        )
        added_any = True

    if added_any:
        # 必须按依赖顺序强制重建内层与外层模型的校验器与序列化器
        # 否则外层 Config.model_validate 仍会沿用旧的内联 schema（拒绝新字段）
        profile_settings_cls.model_rebuild(force=True)
        processing_config_cls.model_rebuild(force=True)
        config_cls.model_rebuild(force=True)

    # 标记已完成扩展注入
    setattr(models_module, _PATCHED_ATTR, True)
