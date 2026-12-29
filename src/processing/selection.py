"""Select scored items for a digest, before enrichment and publication."""

from collections import defaultdict
from collections.abc import Callable
from dataclasses import dataclass
from functools import partial

from rich.console import Console

from ..ai.analyzer import ContentAnalyzer
from ..ai.errors import AIProviderUnavailableError
from ..ai.prompting.deduplication import TOPIC_DEDUP_SYSTEM, TOPIC_DEDUP_USER
from ..ai.utils import parse_json_response
from ..models import Config, ContentItem
from ..scrapers.twitter import expand_twitter_discussions
from . import deduplication, filtering
from .filtering import BalancedDigestResult


@dataclass
class FilteringPipelineResult:
    """Counts before quotas, plus the final selection and its group statistics."""

    threshold_count: int
    topic_dedup_count: int
    balanced_digest: BalancedDigestResult
    eligible_count: int | None = None

    @property
    def items(self) -> list[ContentItem]:
        return self.balanced_digest.items

    @property
    def topic_dedup_removed(self) -> int:
        return self.threshold_count - self.topic_dedup_count

    @property
    def reanalysis_removed(self) -> int:
        if self.eligible_count is None:
            return 0
        return self.topic_dedup_count - self.eligible_count

    @property
    def balanced_digest_removed(self) -> int:
        return self.topic_dedup_count - self.reanalysis_removed - len(self.items)


class DigestSelector:
    def __init__(
        self,
        config: Config,
        console: Console,
        icons: dict[str, str],
        get_analyzer: Callable[[], ContentAnalyzer],
    ):
        self.config = config
        self.console = console
        self.icons = icons
        # Filtering an already-scored batch need not initialize an AI client.
        self._get_analyzer = get_analyzer

    async def select(
        self,
        items: list[ContentItem],
        *,
        threshold: float | None = None,
        topic_dedup: bool = True,
        expand_discussions: bool = True,
        apply_balance: bool = True,
        log: bool = True,
    ) -> FilteringPipelineResult:
        # 1. 初筛：按各 Profile 配置的 threshold 选出达标条目（已按分数降序排列）
        candidates = self._eligible_items(items, threshold)
        # 记录已经进入过候选池（含后续可能被去重淘汰）的对象内存 ID，防止二次补齐时重复拉回
        consumed_ids: set[int] = {id(item) for item in candidates}

        # 2. 构建每个 Profile 的未达标候补池（仅收录有效评分且不低于 min_score_floor 的条目）
        reserve_by_profile = self._build_reserve_pools(items, consumed_ids)

        # 3. 去重前预补齐：对配置了 min_items 的栏目，先按分数从高到低补足到 min_items，再统一参与话题去重
        pre_backfilled, pre_details = self._backfill_minimums(
            candidates,
            reserve_by_profile,
            consumed_ids,
        )
        if pre_backfilled:
            candidates = sorted(
                [*candidates, *pre_backfilled],
                key=filtering.score_of,
                reverse=True,
            )

        threshold_count = len(candidates)
        if log:
            self.console.print(
                f"{self.icons['filter']} Selected {threshold_count} items with profile filters\n"
            )
            self._log_backfill(pre_details, stage="initial")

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
            post_backfilled, post_details = self._backfill_minimums(
                candidates,
                reserve_by_profile,
                consumed_ids,
            )
            if post_backfilled:
                candidates = sorted(
                    [*candidates, *post_backfilled],
                    key=filtering.score_of,
                    reverse=True,
                )
                # 同步递增计数，保持 topic_dedup_removed 与 balanced_digest_removed 统计口径准确非负
                threshold_count += len(post_backfilled)
                dedup_count += len(post_backfilled)
                if log:
                    self._log_backfill(post_details, stage="post-dedup")

        # 6. Twitter 回复扩展与重评（如有启用）
        if expand_discussions:
            changed = await expand_twitter_discussions(
                candidates, self.config.sources.twitter,
                icons=self.icons, log=self.console.print if log else None,
            )
            if changed:
                await self._reanalyze(changed, log=log)
                # Scores can change both eligibility and the order in which quotas fill.
                candidates = self._eligible_items(candidates, threshold)
                # 重评后若跌破保底条数，再次补齐以保证各栏目数量稳定
                if reserve_by_profile:
                    re_backfilled, re_details = self._backfill_minimums(
                        candidates,
                        reserve_by_profile,
                        consumed_ids,
                    )
                    if re_backfilled:
                        candidates = sorted(
                            [*candidates, *re_backfilled],
                            key=filtering.score_of,
                            reverse=True,
                        )
                        if log:
                            self._log_backfill(re_details, stage="post-reanalysis")

        # 7. 最终配额均衡（受 digest.max_items 与 category_groups 约束）
        balanced = (
            self.balance(candidates, presorted=True, log=log)
            if apply_balance else BalancedDigestResult(items=candidates)
        )
        return FilteringPipelineResult(
            threshold_count=threshold_count,
            topic_dedup_count=dedup_count,
            eligible_count=len(candidates) if expand_discussions else None,
            balanced_digest=balanced,
        )

    def _build_reserve_pools(
        self,
        items: list[ContentItem],
        consumed_ids: set[int],
    ) -> dict[str, list[ContentItem]]:
        """为配置了 min_items 的栏目构建按分数降序排列的未达标候补池。"""
        # 仅收集明确开启了 min_items > 0 的 Profile，未配置时直接返回空字典零开销
        profile_settings = self.config.processing.profile_settings
        tracked_profiles = {
            profile_id: settings
            for profile_id, settings in profile_settings.items()
            if settings.min_items and settings.min_items > 0
        }
        if not tracked_profiles:
            return {}

        pools: dict[str, list[ContentItem]] = defaultdict(list)
        for item in items:
            # 跳过已经入选的条目，以及缺少有效分析/评分结果的条目
            if id(item) in consumed_ids or not item.processing or not item.processing.analysis:
                continue
            profile_id = item.processing.classification.profile
            settings = tracked_profiles.get(profile_id)
            if settings is None:
                continue
            score = item.processing.analysis.score
            # 只有评分有效且不低于 min_score_floor（防噪音底线）的条目才能进入候补池
            if score is None or score < settings.min_score_floor:
                continue
            pools[profile_id].append(item)

        # 每个栏目的候补池按评分从高到低排序，优先补入质量最高的内容
        for pool in pools.values():
            pool.sort(key=filtering.score_of, reverse=True)
        return pools

    def _backfill_minimums(
        self,
        current_items: list[ContentItem],
        reserve_by_profile: dict[str, list[ContentItem]],
        consumed_ids: set[int],
    ) -> tuple[list[ContentItem], list[tuple[str, int, int, int, bool]]]:
        """按栏目检查数量，对不足 min_items 的栏目从未消耗候补池按高分顺延补齐。

        Returns:
            added: 本轮新增补齐的条目列表
            details: 日志明细列表，元素为 (profile_id, added_count, final_count, target_min, exhausted)
        """
        profile_settings = self.config.processing.profile_settings
        # 统计当前候选列表中各栏目已有条数
        counts: dict[str, int] = defaultdict(int)
        for item in current_items:
            if item.processing:
                counts[item.processing.classification.profile] += 1

        added: list[ContentItem] = []
        details: list[tuple[str, int, int, int, bool]] = []
        for profile_id, settings in profile_settings.items():
            target_min = settings.min_items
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

            # 仅在确实补入条目或候选池耗尽仍未达标时记录明细，便于用户在日志中观察各栏目供给情况
            exhausted = counts[profile_id] < target_min
            if picked_for_profile > 0 or exhausted:
                details.append(
                    (profile_id, picked_for_profile, counts[profile_id], target_min, exhausted)
                )

        return added, details

    def _log_backfill(
        self,
        details: list[tuple[str, int, int, int, bool]],
        *,
        stage: str,
    ) -> None:
        """在终端输出清晰的保底补齐日志，方便排查某个栏目是否因信源不足未满额。"""
        if not details:
            return
        for profile_id, added_count, final_count, target_min, exhausted in details:
            suffix = " (候补池已耗尽)" if exhausted else ""
            self.console.print(
                f"      {self.icons['detail']} backfill[{stage}] {profile_id}: "
                f"+{added_count} → {final_count}/{target_min}{suffix}",
                markup=False,
            )
        self.console.print("")

    def passes_profile_filter(self, item: ContentItem, threshold: float | None = None) -> bool:
        if not item.processing or not item.processing.analysis:
            return False
        if threshold is None:
            profile = item.processing.classification.profile
            settings = self.config.processing.profile_settings.get(profile)
            threshold = settings.threshold if settings else None
        score = item.processing.analysis.score
        return threshold is None or (score is not None and score >= threshold)

    def _eligible_items(self, items: list[ContentItem], threshold: float | None) -> list[ContentItem]:
        return sorted(
            (item for item in items if self.passes_profile_filter(item, threshold)),
            key=filtering.score_of,
            reverse=True,
        )

    async def _deduplicate_by_profile(self, items: list[ContentItem], *, log: bool) -> list[ContentItem]:
        groups: dict[str, list[ContentItem]] = defaultdict(list)
        for item in items:
            groups[item.processing.classification.profile].append(item)

        # Merges retain the original objects; item.id can be shared across profiles.
        kept: set[int] = set()
        for profile, group in groups.items():
            settings = self.config.processing.profile_settings.get(profile)
            if settings is None or settings.topic_dedup:
                group = await self.merge_topic_duplicates(group, log=log)
            kept.update(map(id, group))
        return [item for item in items if id(item) in kept]

    async def merge_topic_duplicates(
        self, items: list[ContentItem], *, log: bool = True
    ) -> list[ContentItem]:
        """Ask the model for topic groups; keep the originals on a recoverable failure."""
        if len(items) < 2:
            return items

        items_text = deduplication.format_topic_items(items)
        try:
            response = await self._get_analyzer().client.complete(
                system=TOPIC_DEDUP_SYSTEM,
                user=TOPIC_DEDUP_USER.format(items=items_text),
            )
            result = parse_json_response(response)
        except AIProviderUnavailableError:
            raise
        except Exception as exc:
            if log:
                self.console.print(f"  dedup: AI call failed ({exc}), skipping", style="yellow", markup=False)
            return items

        if result is None:
            if log:
                self.console.print("[yellow]  dedup: could not parse AI response, skipping[/yellow]")
            return items
        groups = result.get("duplicates")
        if not groups:
            return items
        return deduplication.merge_topic_groups(items, groups, log=self.console.print if log else None)

    async def _reanalyze(self, changed: list[ContentItem], *, log: bool) -> None:
        if log:
            self.console.print(f"   Re-analyzing {len(changed)} Twitter items with reply context...\n")
        previous = [item.processing.analysis for item in changed]
        await self._get_analyzer().analyze_batch(changed)
        for item, analysis in zip(changed, previous):
            # A failed retry must not discard the first pass's valid score.
            if item.processing.analysis.score is None:
                item.processing.analysis = analysis

    def balance(
        self, items: list[ContentItem], *, presorted: bool = False, log: bool = True
    ) -> BalancedDigestResult:
        digest = self.config.digest
        warn = partial(self.console.print, style="yellow", markup=False) if log else None
        result = filtering.apply_balanced_digest(items, digest, presorted=presorted, warn=warn)
        if not log or not result.enabled:
            return result

        self.console.print(
            f"{self.icons['balance']} Balanced digest selected {len(result.items)}/{len(items)} items"
        )
        for key, limit in result.group_limits.items():
            count = result.group_counts.get(key, 0)
            if not count and limit is None:
                continue
            group = digest.category_groups.get(key)
            label = group.name if group and group.name else key
            self.console.print(f"      {self.icons['detail']} {label}: {count}/{limit or 'unlimited'}", markup=False)
        self.console.print("")
        return result
