"""项链复串求解核心。

问题模型
--------
原串珠色 ``base`` 按“扣头 -> 尾端”顺序给出，位置编号 0..N-1。
每个珠段从“记号端”起录珠色，可整段调头：

* ``forward``（正向）：记号端在左，段内第 k 颗落在 start+k；
* ``reversed``（调头）：记号端在右，段内第 k 颗落在 start+L-1-k。

“整段吻合”要求珠段作为连续子串与原串完全同色；各珠段占用的位置互不重叠。

可行摆法 = 让全部待接珠段同时放下、互不重叠的一组放置（已接珠段视为固定障碍）。
只有在**所有**可行摆法中“位置与朝向都一致”的珠段才被推荐；多解且结论不一致的
珠段一律不推荐。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Optional

# 枚举完整摆法的数量上限与搜索节点上限（N<=80、段数<=8 时通常远不会触顶）
MAX_ARRANGEMENTS = 10_000
SAT_NODE_BUDGET = 200_000

FORWARD = "forward"
REVERSED = "reversed"


@dataclass(frozen=True)
class Placement:
    """一个珠段的一种具体放置。"""

    segment_label: str
    start: int  # 段左端（较小的原串位置）
    end: int  # 段右端（含）
    orientation: str  # forward | reversed
    mask: int  # 占用位置的位掩码，bit i 表示原串位置 i

    @property
    def positions(self) -> list[int]:
        return [i for i in range(self.start, self.end + 1)]


@dataclass
class SegmentAnalysis:
    label: str
    bead_count: int
    candidate_count: int
    candidates: list[Placement]
    status: str  # recommended | ambiguous | unplaceable
    reason: str
    recommended: Optional[Placement] = None


@dataclass
class AnalysisResult:
    base_length: int
    blocked_mask: int
    solvable: bool
    arrangements: list[list[Placement]]
    arrangements_truncated: bool
    node_budget_exhausted: bool
    segments: list[SegmentAnalysis]
    reason_codes: list[dict] = field(default_factory=list)
    summary: str = ""


# --------------------------------------------------------------------------- #
# 子串匹配：找出珠段在原串上的全部合法放置
# --------------------------------------------------------------------------- #
def _iter_matches(seq: list[str], pattern: list[str]) -> list[int]:
    """返回 pattern 在 seq 中所有精确匹配的起始下标。"""
    n, m = len(seq), len(pattern)
    if m == 0 or m > n:
        return []
    starts: list[int] = []
    last = n - m
    for start in range(last + 1):
        for k in range(m):
            if seq[start + k] != pattern[k]:
                break
        else:
            starts.append(start)
    return starts


def find_candidates(
    base: list[str],
    colors: list[str],
    label: str,
    blocked_mask: int,
) -> list[Placement]:
    """找出珠段在原串上所有整段吻合且不与障碍重叠的放置（含两种朝向）。

    回文段（正序 == 逆序）调头后珠序完全相同，记号端朝向在物理上不可区分，
    因此同一起始位置的 forward/reversed 两个候选去重为一个 forward 放置，
    避免把“同一物理摆法”误判成朝向不一致。
    """
    length = len(colors)
    out: list[Placement] = []
    seen_starts: set[int] = set()

    # 正向：记号端在左
    for start in _iter_matches(base, colors):
        mask = sum(1 << i for i in range(start, start + length))
        if mask & blocked_mask == 0 and start not in seen_starts:
            seen_starts.add(start)
            out.append(
                Placement(label, start, start + length - 1, FORWARD, mask)
            )

    # 调头：记号端在右，比较的是逆序段；回文段会与正向命中同一起始位置，跳过
    reversed_colors = list(reversed(colors))
    if reversed_colors != colors:
        for start in _iter_matches(base, reversed_colors):
            mask = sum(1 << i for i in range(start, start + length))
            if mask & blocked_mask == 0 and start not in seen_starts:
                seen_starts.add(start)
                out.append(
                    Placement(label, start, start + length - 1, REVERSED, mask)
                )

    out.sort(key=lambda p: (p.start, p.orientation))
    return out


# --------------------------------------------------------------------------- #
# 回溯：枚举完整摆法 / 可行性判定（MRV + 位掩码）
# --------------------------------------------------------------------------- #
def _solve(
    cand_lists: list[list[Placement]],
    occupied: int,
    *,
    cap: int,
    node_budget: int,
) -> tuple[list[list[Placement]], bool, bool]:
    """回溯搜索全部完整摆法（MRV + 位掩码）。

    返回 (摆法列表, 是否达到 cap 截断, 是否耗尽节点预算)。
    摆法按 cand_lists 的段顺序返回。
    """
    n = len(cand_lists)
    chosen: list[Optional[Placement]] = [None] * n
    solutions: list[list[Placement]] = []
    truncated = False
    exhausted = False
    state = {"nodes": 0}

    def dfs(remaining: list[int], used_mask: int) -> None:
        nonlocal truncated, exhausted
        if len(solutions) >= cap:
            truncated = True
            return
        state["nodes"] += 1
        if state["nodes"] > node_budget:
            exhausted = True
            return
        if not remaining:
            solutions.append([p for p in chosen if p is not None])
            return

        # MRV：候选最少的段优先
        pick_pos = min(range(len(remaining)), key=lambda k: len(cand_lists[remaining[k]]))
        idx = remaining.pop(pick_pos)

        for cand in cand_lists[idx]:
            if cand.mask & used_mask:
                continue
            chosen[idx] = cand
            dfs(remaining, used_mask | cand.mask)
            chosen[idx] = None
            if len(solutions) >= cap:
                truncated = True
                break
            if exhausted:
                break

        remaining.insert(pick_pos, idx)

    dfs(list(range(n)), occupied)
    return solutions, truncated, exhausted


# --------------------------------------------------------------------------- #
# 不可行原因诊断
# --------------------------------------------------------------------------- #
def _diagnose(
    labels: list[str],
    cand_lists: list[list[Placement]],
    blocked_mask: int,
) -> tuple[list[dict], str]:
    codes: list[dict] = []

    # 1) 零候选：珠色对不上 / 比原串还长 / 只能落在已接位置
    hard: list[str] = []
    for label, cands in zip(labels, cand_lists):
        if not cands:
            hard.append(label)
    if hard:
        for label in hard:
            codes.append(
                {
                    "code": "no_match",
                    "segment": label,
                    "message": f"珠段 {label} 没有任何整段吻合且不与已接珠段重叠的位置",
                }
            )
        text = "；".join(c["message"] for c in codes)
        return codes, f"摆不下：{text}。"

    # 2) 成对互斥：两个珠段各自能放下，但任意放置都互相挤占
    n = len(labels)
    pairs: list[tuple[int, int]] = []
    for i in range(n):
        for j in range(i + 1, n):
            conflict = True
            for ci in cand_lists[i]:
                for cj in cand_lists[j]:
                    if ci.mask & cj.mask == 0:
                        conflict = False
                        break
                if not conflict:
                    break
            if conflict:
                pairs.append((i, j))
    for i, j in pairs:
        codes.append(
            {
                "code": "pair_conflict",
                "segments": [labels[i], labels[j]],
                "message": f"珠段 {labels[i]} 与 {labels[j]} 的所有摆法都互相重叠，无法同时放下",
            }
        )
    if codes:
        text = "；".join(c["message"] for c in codes)
        return codes, f"摆不下：{text}。"

    # 3) 兜底
    return (
        [{"code": "unsat", "message": "全部珠段无法同时互不重叠地放入原串"}],
        "摆不下：各珠段虽有候选位置，但不存在让所有珠段同时放下的互不重叠摆法。",
    )


# --------------------------------------------------------------------------- #
# 综合分析
# --------------------------------------------------------------------------- #
def analyze(
    base: list[str],
    segments: list[tuple[str, list[str]]],
    blocked_mask: int = 0,
) -> AnalysisResult:
    """对一组待接珠段做完整分析。

    ``segments`` 为 (编号, 记号端起的珠色) 列表；``blocked_mask`` 为已接珠段
    固定占用的位置。
    """
    labels = [label for label, _ in segments]
    cand_lists = [
        find_candidates(base, colors, label, blocked_mask)
        for label, colors in segments
    ]

    any_empty = any(not c for c in cand_lists)
    if not any_empty:
        arrangements, truncated, exhausted = _solve(
            cand_lists,
            blocked_mask,
            cap=MAX_ARRANGEMENTS,
            node_budget=SAT_NODE_BUDGET,
        )
    else:
        arrangements, truncated, exhausted = [], False, False
    solvable = bool(arrangements)
    reason_codes: list[dict] = []
    summary = ""

    analyses: list[SegmentAnalysis] = []

    if not solvable:
        if exhausted:
            reason_codes = [
                {
                    "code": "search_budget_exhausted",
                    "message": (
                        f"搜索节点超过预算 {SAT_NODE_BUDGET} 仍未找到可行摆法，"
                        "无法在限定时间内判定，请更正珠色或减少珠段后重试"
                    ),
                }
            ]
            summary = "摆不下：搜索预算耗尽且未找到可行摆法。"
        else:
            reason_codes, summary = _diagnose(labels, cand_lists, blocked_mask)
        for label, cands in zip(labels, cand_lists):
            if not cands:
                analyses.append(
                    SegmentAnalysis(
                        label=label,
                        bead_count=next(
                            len(c) for lb, c in segments if lb == label
                        ),
                        candidate_count=0,
                        candidates=[],
                        status="unplaceable",
                        reason="没有任何整段吻合且不与已接珠段重叠的位置",
                    )
                )
            else:
                analyses.append(
                    SegmentAnalysis(
                        label=label,
                        bead_count=next(
                            len(c) for lb, c in segments if lb == label
                        ),
                        candidate_count=len(cands),
                        candidates=cands,
                        status="ambiguous",
                        reason="当前工单不存在全部珠段都能放下的摆法，需先更正或移除无解珠段",
                    )
                )
        return AnalysisResult(
            base_length=len(base),
            blocked_mask=blocked_mask,
            solvable=False,
            arrangements=[],
            arrangements_truncated=truncated,
            node_budget_exhausted=exhausted,
            segments=analyses,
            reason_codes=reason_codes,
            summary=summary,
        )

    # 可行：一次枚举全部完整摆法，按候选聚合判定每段是否在所有摆法中一致。
    # 若摆法数被截断（组合爆炸），则对“候选数 > 已枚举摆法数”的段直接判
    # ambiguous——不同摆法数不可能少于该段的不同放置数，必有不一致。
    used: list[dict[Placement, int]] = [dict() for _ in labels]
    for arrangement in arrangements:
        for idx, placement in enumerate(arrangement):
            used[idx][placement] = used[idx].get(placement, 0) + 1

    arrangement_total = len(arrangements)
    incomplete = truncated or exhausted
    for idx, ((label, colors), cands) in enumerate(zip(segments, cand_lists)):
        viable = list(used[idx].keys())
        if len(viable) == 1 and not incomplete:
            # 已枚举全部摆法且该段只有一种放置 => 所有摆法中位置/朝向一致
            analyses.append(
                SegmentAnalysis(
                    label=label,
                    bead_count=len(colors),
                    candidate_count=len(cands),
                    candidates=cands,
                    status="recommended",
                    reason="在所有可行摆法中位置和朝向均一致",
                    recommended=viable[0],
                )
            )
        else:
            if incomplete:
                cause = (
                    f"可行摆法过多（已枚举 {arrangement_total} 种后截断）"
                    if truncated
                    else f"搜索达到节点预算（已枚举 {arrangement_total} 种摆法）"
                )
                reason = (
                    f"{cause}，无法保证该段在所有摆法中位置和朝向一致，暂不推荐"
                )
            else:
                reason = (
                    f"存在 {len(viable)} 种可进入完整摆法的放置，"
                    "不同摆法中位置或朝向不一致，暂不推荐"
                )
            analyses.append(
                SegmentAnalysis(
                    label=label,
                    bead_count=len(colors),
                    candidate_count=len(cands),
                    candidates=cands,
                    status="ambiguous",
                    reason=reason,
                )
            )

    recommended = [a for a in analyses if a.status == "recommended"]
    if recommended:
        names = "、".join(a.label for a in recommended)
        summary = f"可按当前推荐登记接回：{names}。"
    else:
        summary = "存在多种可行摆法，但没有珠段在所有摆法中位置和朝向都一致，暂无可推荐珠段。"
    if truncated:
        summary += f"（可行摆法超过 {MAX_ARRANGEMENTS} 种，仅展示前 {MAX_ARRANGEMENTS} 种）"
    elif exhausted:
        summary += "（搜索达到节点预算，摆法枚举不完整，推荐按保守策略不给出）"

    return AnalysisResult(
        base_length=len(base),
        blocked_mask=blocked_mask,
        solvable=True,
        arrangements=arrangements,
        arrangements_truncated=truncated,
        node_budget_exhausted=exhausted,
        segments=analyses,
        reason_codes=[],
        summary=summary,
    )
