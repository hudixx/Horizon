"""独立单元测试：验证 `src/custom/` 零入侵外挂扩展的全部功能与边界行为。

本文件与上游 `tests/test_balanced_digest.py` 完全解耦，
避免后续合并上游测试改动时发生冲突。
支持通过 `pytest tests/test_custom_extensions.py` 或直接运行
`python tests/test_custom_extensions.py` 执行全部用例。
"""

from __future__ import annotations

import asyncio
import os
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from pydantic import ValidationError
from rich.console import Console

# 导入上游模型与业务类，触发 src/__init__.py 自动挂载 src/custom/ 外挂扩展
from src.ai.prompting.enrichment import artifact_prompt
from src.models import (
    AIConfig,
    CategoryGroupConfig,
    ClassificationResult,
    Config,
    ContentAnalysis,
    ContentItem,
    DigestConfig,
    ProcessingConfig,
    ProcessingResult,
    ProfileSettingsConfig,
    SourceType,
    SourcesConfig,
)
from src.orchestrator import HorizonOrchestrator
from src.processing import ProfileRegistry, selection as selection_module


def _make_item(
    item_id: str,
    score: float,
    category: str | None,
    profile: str = "tech-news",
) -> ContentItem:
    """构造测试用的已评分 ContentItem 实例。"""
    metadata = {"category": category} if category is not None else {}
    return ContentItem(
        id=item_id,
        source_type=SourceType.RSS,
        title=item_id,
        url=f"https://example.com/{item_id}",
        published_at=datetime.now(timezone.utc),
        metadata=metadata,
        profile=profile,
        processing=ProcessingResult(
            classification=ClassificationResult(
                profile=profile,
                method="source_override",
            ),
            analysis=ContentAnalysis(
                score=score,
                reason="test",
                summary=item_id,
            ),
        ),
    )


def test_profile_settings_dynamic_fields_validation_and_serialization() -> None:
    """验证动态注入的 min_items / min_score_floor 字段校验、边界约束与 extra='forbid' 均正常生效。"""
    # 1. 默认值校验
    default_settings = ProfileSettingsConfig()
    assert default_settings.min_items is None
    assert default_settings.min_score_floor == 0.0

    # 2. 通过顶层 Config.model_validate 反序列化（模拟从 config.json 加载）
    raw_config = {
        "ai": {"provider": "openai", "model": "test", "api_key_env": "TEST_API_KEY", "languages": []},
        "sources": {},
        "processing": {
            "profile_settings": {
                "finance-news": {
                    "threshold": 6.5,
                    "topic_dedup": True,
                    "min_items": 8,
                    "min_score_floor": 2.5,
                }
            }
        },
    }
    config = Config.model_validate(raw_config)
    finance = config.processing.profile_settings["finance-news"]
    assert finance.min_items == 8
    assert finance.min_score_floor == 2.5

    # 3. 序列化输出包含自定义字段
    dumped = config.model_dump(mode="json")
    assert dumped["processing"]["profile_settings"]["finance-news"]["min_items"] == 8
    assert dumped["processing"]["profile_settings"]["finance-news"]["min_score_floor"] == 2.5

    # 4. 非法边界值必须触发 ValidationError
    for invalid_kwargs in (
        {"min_items": -1},
        {"min_score_floor": -0.1},
        {"min_score_floor": 10.5},
        {"unknown_typo_field": 123},  # 验证 extra="forbid" 依然生效
    ):
        try:
            ProfileSettingsConfig(**invalid_kwargs)
        except ValidationError:
            pass
        else:
            raise AssertionError(f"预期抛出 ValidationError，但参数 {invalid_kwargs!r} 意外通过")


def test_profile_min_items_backfills_respecting_score_floor() -> None:
    """验证栏目达标条数不足时，按高分补齐至 min_items 且绝不放入低于 min_score_floor 的噪音项。"""
    config = Config(
        ai=AIConfig(provider="openai", model="test", api_key_env="TEST_API_KEY", languages=[]),
        sources=SourcesConfig(),
        digest=DigestConfig(
            max_items=20,
            group_by="profile",
            category_groups={
                "finance": CategoryGroupConfig(limit=10, categories=["finance-news"]),
            },
        ),
        processing=ProcessingConfig(
            profile_settings={
                "finance-news": ProfileSettingsConfig(
                    threshold=7.0,
                    topic_dedup=False,
                    min_items=4,
                    min_score_floor=3.0,
                ),
            }
        ),
    )
    console = Console(record=True)
    orchestrator = HorizonOrchestrator(config, SimpleNamespace(), console=console)
    # 1 条达标（8.0）、2 条未达标但高于底线（5.5、4.0）、1 条低于底线（2.0，应被拒绝）
    items = [
        _make_item("high", 8.0, "finance", profile="finance-news"),
        _make_item("mid-1", 5.5, "finance", profile="finance-news"),
        _make_item("mid-2", 4.0, "finance", profile="finance-news"),
        _make_item("noise", 2.0, "finance", profile="finance-news"),
    ]

    result = asyncio.run(orchestrator.select_digest_items(items, topic_dedup=False, log=True))

    # 期望选出 3 条（noise 因低于 min_score_floor=3.0 被排除，即使未满 4 条也不强塞）
    assert [item.id for item in result.items] == ["high", "mid-1", "mid-2"]
    # 验证日志中输出了候补池耗尽提示
    log_output = console.export_text()
    assert "backfill[initial] finance-news: +2 → 3/4 (候补池已耗尽)" in log_output


def test_profile_min_items_backfills_again_after_topic_dedup() -> None:
    """验证话题去重删掉重复条目后，会自动从未消耗候补池顺延补齐，且绝不拉回被去重淘汰的条目。"""
    config = Config(
        ai=AIConfig(provider="openai", model="test", api_key_env="TEST_API_KEY", languages=[]),
        sources=SourcesConfig(),
        digest=DigestConfig(),
        processing=ProcessingConfig(
            profile_settings={
                "tech-news": ProfileSettingsConfig(
                    threshold=7.0,
                    topic_dedup=True,
                    min_items=3,
                    min_score_floor=1.0,
                ),
            }
        ),
    )
    orchestrator = HorizonOrchestrator(config, SimpleNamespace(), console=Console(record=True))
    # 模拟 AI 去重判定索引 0 与索引 1 为同一事件，从而丢弃索引 1（"dup-2"）
    orchestrator.analyzer = AsyncMock()
    orchestrator.analyzer.client.complete.return_value = '{"duplicates": [[0, 1]]}'

    items = [
        _make_item("dup-1", 9.0, "ai", profile="tech-news"),
        _make_item("dup-2", 8.0, "ai", profile="tech-news"),
        _make_item("cand-3", 6.0, "ai", profile="tech-news"),
        _make_item("cand-4", 5.0, "ai", profile="tech-news"),
        _make_item("cand-5", 4.0, "ai", profile="tech-news"),
    ]

    result = asyncio.run(orchestrator.select_digest_items(items, topic_dedup=True, log=False))

    # 预补齐后 [dup-1, dup-2, cand-3] 进去重 -> 删掉 dup-2 -> 二次补齐拉入 cand-4 -> 最终满 3 条且不含 dup-2
    assert [item.id for item in result.items] == ["dup-1", "cand-3", "cand-4"]
    assert result.topic_dedup_removed == 1
    assert result.balanced_digest_removed == 0


def test_profile_min_items_backfills_again_after_reanalysis() -> None:
    """验证 Twitter 讨论扩展重评导致条目跌破阈值后，仍能从未消耗候补池二次补齐。"""
    config = Config(
        ai=AIConfig(provider="openai", model="test", api_key_env="TEST_API_KEY", languages=[]),
        sources=SourcesConfig(),
        digest=DigestConfig(),
        processing=ProcessingConfig(
            profile_settings={
                "tech-news": ProfileSettingsConfig(
                    threshold=7.0,
                    topic_dedup=False,
                    min_items=2,
                    min_score_floor=2.0,
                ),
            }
        ),
    )
    orchestrator = HorizonOrchestrator(config, SimpleNamespace(), console=Console(record=True))
    item_keep = _make_item("keep", 9.0, "ai", profile="tech-news")
    item_drop = _make_item("drop-after-reanalysis", 8.0, "ai", profile="tech-news")
    item_reserve = _make_item("reserve", 5.0, "ai", profile="tech-news")

    async def fake_expand(candidates, *_args, **_kwargs):
        # 模拟 item_drop 拉取到了新回复需要重评
        return [item_drop]

    async def fake_reanalyze(changed):
        # 重评后将 item_drop 分数下调至低于 threshold=7.0
        for item in changed:
            item.processing.analysis.score = 3.0

    orchestrator.analyzer = AsyncMock()
    orchestrator.analyzer.analyze_batch = AsyncMock(side_effect=fake_reanalyze)

    with patch.object(selection_module, "expand_twitter_discussions", side_effect=fake_expand):
        result = asyncio.run(
            orchestrator.select_digest_items(
                [item_keep, item_drop, item_reserve],
                topic_dedup=False,
                log=False,
            )
        )

    # item_drop 重评后不达标被过滤，自动从候补池拉入 reserve，最终稳定输出 2 条
    assert [item.id for item in result.items] == ["keep", "reserve"]


def test_unconfigured_min_items_keeps_upstream_selection_behavior() -> None:
    """验证未配置 min_items 时，严格沿用上游阈值过滤逻辑，绝不补入未达标条目。"""
    config = Config(
        ai=AIConfig(provider="openai", model="test", api_key_env="TEST_API_KEY", languages=[]),
        sources=SourcesConfig(),
        digest=DigestConfig(),
        processing=ProcessingConfig(
            profile_settings={
                "tech-news": ProfileSettingsConfig(threshold=7.0, topic_dedup=False),
            }
        ),
    )
    orchestrator = HorizonOrchestrator(config, SimpleNamespace(), console=Console(record=True))
    items = [
        _make_item("high", 8.5, "ai", profile="tech-news"),
        _make_item("low", 5.0, "ai", profile="tech-news"),
    ]

    result = asyncio.run(orchestrator.select_digest_items(items, topic_dedup=False, log=False))
    assert [item.id for item in result.items] == ["high"]


def test_profiles_auto_inject_no_inline_tool_id_rule_without_duplication() -> None:
    """验证内置 Profile 自动注入防 tool-ID 泄漏规则，且自定义 Profile 不会被重复追加。"""
    repo_root = Path(__file__).resolve().parents[1]
    registry = ProfileRegistry.load(Path("profiles"), "tech-news", base_dir=repo_root)

    # 1. 上游内置的 finance-news 与 tech-news 虽未修改磁盘文件，但加载后应自动包含该约束
    for builtin_id in ("finance-news", "tech-news", "tech-blog"):
        profile = registry.get(builtin_id)
        assert "internal tool result IDs" in profile.enrichment_prompt
        # 验证最终拼装给 LLM 的完整 system prompt 也包含该约束
        full_prompt = artifact_prompt(profile)
        assert "internal tool result IDs" in full_prompt

    # 2. 自定义新增的 llm-releases 与 macro-index-news 应正常加载且不重复出现两次规则
    for custom_id in ("llm-releases", "macro-index-news"):
        profile = registry.get(custom_id)
        assert profile.enrichment_prompt.count("internal tool result IDs") == 1


def test_disable_custom_extensions_env_switch() -> None:
    """验证设置 HORIZON_DISABLE_CUSTOM_EXTENSIONS=1 时，系统完全退回纯净上游行为。"""
    repo_root = Path(__file__).resolve().parents[1]
    env = os.environ.copy()
    env["HORIZON_DISABLE_CUSTOM_EXTENSIONS"] = "1"
    # 在独立子进程中验证：禁用扩展后，上游 ProfileSettingsConfig 不含 min_items 字段
    code = (
        "from src.models import ProfileSettingsConfig; "
        "assert 'min_items' not in ProfileSettingsConfig.model_fields; "
        "assert 'min_score_floor' not in ProfileSettingsConfig.model_fields; "
        "print('PURE_UPSTREAM_OK')"
    )
    proc = subprocess.run(
        [sys.executable, "-c", code],
        cwd=str(repo_root),
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )
    assert "PURE_UPSTREAM_OK" in proc.stdout


if __name__ == "__main__":
    # 允许在未安装 pytest 的环境中直接运行全部单元测试
    test_funcs = [
        test_profile_settings_dynamic_fields_validation_and_serialization,
        test_profile_min_items_backfills_respecting_score_floor,
        test_profile_min_items_backfills_again_after_topic_dedup,
        test_profile_min_items_backfills_again_after_reanalysis,
        test_unconfigured_min_items_keeps_upstream_selection_behavior,
        test_profiles_auto_inject_no_inline_tool_id_rule_without_duplication,
        test_disable_custom_extensions_env_switch,
    ]
    for fn in test_funcs:
        fn()
        print(f"PASS: {fn.__name__}")
    print(f"\nAll {len(test_funcs)} custom extension tests passed!")
