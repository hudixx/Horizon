"""自定义筛选阶段扩展：为 DigestSelector 注入每栏目 min_items 保底补齐机制。

本模块通过 Import Hook 在 `src.processing.selection` 加载完毕后包装 `DigestSelector.select`，
无需直接修改上游 `src/processing/selection.py`：
1. 若所有 Profile 均未配置 `min_items > 0`，直接透传上游原版 `DigestSelector.select`，零额外开销。
2. 若配置了 `min_items > 0`，则完整复用上游的 `_eligible_items`、`_deduplicate_by_profile`、
   `expand_twitter_discussions`、`_reanalyze`、`balance` 等方法，并在初筛后、去重后、重评后
   三个节点按分数降序从未消耗候补池中补齐条目（严格遵守 `min_score_floor` 防噪音底线）。
"""

from __future__ import annotations

from collections import defaultdict
from functools import wraps
from types import ModuleType
from typing import Any

# 标记属性名，确保同一模块对象仅应用一次补丁（幂等）
_PATCHED_ATTR = "_horizon_custom_selection_patched"

# 明细记录类型别名：(profile_id, added_count, final_count, target_min, exhausted)
BackfillDetail = tuple[str, int, int, int, bool]


def _get_tracked_profiles(selector: Any) -> dict[str, Any]:
    """提取配置中明确开启了 `min_items > 0` 的 Profile 设置字典。"""
    profile_settings = selector.config.processing.profile_settings
    return {
        profile_id: settings
        for profile_id, settings in profile_settings.items()
        if getattr(settings, "min_items", None) and settings.min_items > 0
    }


def _build_reserve_pools(
    selector: Any,
    items: list[Any],
    consumed_ids: set[int],
    score_of: Any,
) -> dict[str, list[Any]]:
    """为配置了 `min_items` 的栏目构建按分数降序排列的未达标候补池。"""
    # 仅收集明确开启了 min_items > 0 的 Profile，未配置时直接返回空字典零开销
    tracked_profiles = _get_tracked_profiles(selector)
    if not tracked_profiles:
        return {}

    pools: dict[str, list[Any]] = defaultdict(list)
    for item in items:
        # 跳过已经入选的条目，以及缺少有效分析/评分结果的条目
        if id(item) in consumed_ids or not item.processing or not item.processing.analysis:
            continue
        profile_id = item.processing.classification.profile
        settings = tracked_profiles.get(profile_id)
        if settings is None:
            continue
        score = item.processing.analysis.score
        # 读取最低分数底线（兼容上游模型字段缺失时退回 0.0）
        score_floor = getattr(settings, "min_score_floor", 0.0)
        # 只有评分有效且不低于 min_score_floor（防噪音底线）的条目才能进入候补池
        if score is None or score < score_floor:
            continue
        pools[profile_id].append(item)

    # 每个栏目的候补池按评分从高到低排序，优先补入质量最高的内容
    for pool in pools.values():
        pool.sort(key=score_of, reverse=True)
    return pools


def _backfill_minimums(
    selector: Any,
    current_items: list[Any],
    reserve_by_profile: dict[str, list[Any]],
    consumed_ids: set[int],
) -> tuple[list[Any], list[BackfillDetail]]:
    """按栏目检查数量，对不足 `min_items` 的栏目从未消耗候补池按高分顺延补齐。

    Args:
        selector: 上游 `DigestSelector` 实例。
        current_items: 当前候选条目列表。
        reserve_by_profile: 各栏目按分数降序排列的候补池（会被原地弹出消耗）。
        consumed_ids: 已经进入过候选池（含被去重淘汰）的对象 `id()` 集合，避免重复拉回。

    Returns:
        (added, details) 二元组：
        - added: 本轮新增补齐的条目列表。
        - details: 日志明细列表，元素为 `(profile_id, added_count, final_count, target_min, exhausted)`。
    """
    profile_settings = selector.config.processing.profile_settings
    # 统计当前候选列表中各栏目已有条数
    counts: dict[str, int] = defaultdict(int)
    for item in current_items:
        if item.processing:
            counts[item.processing.classification.profile] += 1

    added: list[Any] = []
    details: list[BackfillDetail] = []
    for profile_id, settings in profile_settings.items():
        target_min = getattr(settings, "min_items", None)
        # 未配置保底或当前条数已经达标的栏目直接跳过
        if not target_min or counts[profile_id] >= target_min:
            continue

        needed = target_min - counts[profile_id]
        pool = reserve_by_profile.get(profile_id, [])
        picked_for_profile = 0
        # 从候补池头部依次弹出最高分且尚未消耗的条目
        while needed > 0 and pool:
            candidate = pool.pop(0)
            if id(candidate) in consumed_ids:
                continue
            consumed_ids.add(id(candidate))
            added.append(candidate)
            counts[profile_id] += 1
            picked_for_profile += 1
            needed -= 1

        # 仅在确实补入条目或候补池耗尽仍未达标时记录明细，便于在日志中观察各栏目供给情况
        exhausted = counts[profile_id] < target_min
        if picked_for_profile > 0 or exhausted:
            details.append(
                (profile_id, picked_for_profile, counts[profile_id], target_min, exhausted)
            )

    return added, details


def _log_backfill(
    selector: Any,
    details: list[BackfillDetail],
    *,
    stage: str,
) -> None:
    """在终端输出清晰的保底补齐日志，方便排查某个栏目是否因信源不足未满额。"""
    if not details:
        return
    for profile_id, added_count, final_count, target_min, exhausted in details:
        suffix = " (候补池已耗尽)" if exhausted else ""
        selector.console.print(
            f"      {selector.icons['detail']} backfill[{stage}] {profile_id}: "
            f"+{added_count} → {final_count}/{target_min}{suffix}",
            markup=False,
        )
    selector.console.print("")


def patch_selection_module(selection_module: ModuleType) -> None:
    """包装 `src.processing.selection.DigestSelector.select`，注入每栏目保底补齐能力。"""
    # 若当前模块对象已经打过补丁，直接返回保证幂等
    if getattr(selection_module, _PATCHED_ATTR, False):
        return

    # 校验上游契约：若未来上游大改 DigestSelector 内部接口，立即给出明确中文提示
    selector_cls = getattr(selection_module, "DigestSelector", None)
    required_methods = (
        "select",
        "_eligible_items",
        "_deduplicate_by_profile",
        "_reanalyze",
        "balance",
    )
    if selector_cls is None or any(not hasattr(selector_cls, name) for name in required_methods):
        raise RuntimeError(
            "自定义扩展适配失败：上游 src/processing/selection.py 的 DigestSelector "
            "接口已发生变化，请检查并更新 src/custom/selection_ext.py。"
        )

    # 保存上游原版 select 方法，便于未启用 min_items 时零开销透传
    original_select = selector_cls.select

    @wraps(original_select)
    async def _select_with_backfill(
        self: Any,
        items: list[Any],
        *,
        threshold: float | None = None,
        topic_dedup: bool = True,
        expand_discussions: bool = True,
        apply_balance: bool = True,
        log: bool = True,
    ) -> Any:
        # 若所有栏目均未启用 min_items 保底，直接透传执行上游原版逻辑
        if not _get_tracked_profiles(self):
            return await original_select(
                self,
                items,
                threshold=threshold,
                topic_dedup=topic_dedup,
                expand_discussions=expand_discussions,
                apply_balance=apply_balance,
                log=log,
            )

        # 动态从上游模块对象读取辅助类与函数，保证对测试 monkeypatch 完全透明兼容
        score_of = selection_module.filtering.score_of
        expand_twitter_discussions = selection_module.expand_twitter_discussions
        balanced_result_cls = selection_module.BalancedDigestResult
        pipeline_result_cls = selection_module.FilteringPipelineResult

        # 1. 初筛：按各 Profile 配置的 threshold 选出达标条目（已按分数降序排列）
        candidates = self._eligible_items(items, threshold)
        # 记录已经进入过候选池（含后续可能被去重淘汰）的对象内存 ID，防止二次补齐时重复拉回
        consumed_ids: set[int] = {id(item) for item in candidates}

        # 2. 构建每个 Profile 的未达标候补池（仅收录有效评分且不低于 min_score_floor 的条目）
        reserve_by_profile = _build_reserve_pools(self, items, consumed_ids, score_of)

        # 3. 去重前预补齐：对配置了 min_items 的栏目，先按分数从高到低补足到 min_items，再统一参与话题去重
        pre_backfilled, pre_details = _backfill_minimums(
            self,
            candidates,
            reserve_by_profile,
            consumed_ids,
        )
        if pre_backfilled:
            candidates = sorted(
                [*candidates, *pre_backfilled],
                key=score_of,
                reverse=True,
            )

        threshold_count = len(candidates)
        if log:
            self.console.print(
                f"{self.icons['filter']} Selected {threshold_count} items with profile filters\n"
            )
            _log_backfill(self, pre_details, stage="initial")

        # 4. 同主题去重：按 Profile 合并报道同一事件的重复条目
        if topic_dedup:
            candidates = await self._deduplicate_by_profile(candidates, log=log)
        dedup_count = len(candidates)
        if log and dedup_count < threshold_count:
            self.console.print(
                f"{self.icons['cleanup']} Removed {threshold_count - dedup_count} topic duplicates "
                f"→ {dedup_count} unique items\n"
            )

        # 5. 去重后二次补齐：如果某栏目因去重删掉重复项导致跌破 min_items，则从未消耗候补池顺延补齐
        if topic_dedup and reserve_by_profile:
            post_backfilled, post_details = _backfill_minimums(
                self,
                candidates,
                reserve_by_profile,
                consumed_ids,
            )
            if post_backfilled:
                candidates = sorted(
                    [*candidates, *post_backfilled],
                    key=score_of,
                    reverse=True,
                )
                # 同步递增计数，保持 topic_dedup_removed 与 balanced_digest_removed 统计口径准确非负
                threshold_count += len(post_backfilled)
                dedup_count += len(post_backfilled)
                if log:
                    _log_backfill(self, post_details, stage="post-dedup")

        # 6. Twitter 回复扩展与重评（如有启用）
        if expand_discussions:
            changed = await expand_twitter_discussions(
                candidates,
                self.config.sources.twitter,
                icons=self.icons,
                log=self.console.print if log else None,
            )
            if changed:
                await self._reanalyze(changed, log=log)
                # 分数变化可能同时影响条目达标资格与配额排序
                candidates = self._eligible_items(candidates, threshold)
                # 重评后若跌破保底条数，再次补齐以保证各栏目数量稳定
                if reserve_by_profile:
                    re_backfilled, re_details = _backfill_minimums(
                        self,
                        candidates,
                        reserve_by_profile,
                        consumed_ids,
                    )
                    if re_backfilled:
                        candidates = sorted(
                            [*candidates, *re_backfilled],
                            key=score_of,
                            reverse=True,
                        )
                        if log:
                            _log_backfill(self, re_details, stage="post-reanalysis")

        # 7. 最终配额均衡（受 digest.max_items 与 category_groups 约束）
        balanced = (
            self.balance(candidates, presorted=True, log=log)
            if apply_balance
            else balanced_result_cls(items=candidates)
        )
        return pipeline_result_cls(
            threshold_count=threshold_count,
            topic_dedup_count=dedup_count,
            eligible_count=len(candidates) if expand_discussions else None,
            balanced_digest=balanced,
        )

    # 将增强后的 select 方法挂载到上游 DigestSelector 类上
    selector_cls.select = _select_with_backfill
    # 标记已完成扩展注入
    setattr(selection_module, _PATCHED_ATTR, True)
