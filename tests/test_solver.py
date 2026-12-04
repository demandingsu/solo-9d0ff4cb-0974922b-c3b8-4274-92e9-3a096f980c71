"""求解器单元测试：唯一推荐、多解不推荐、调头、摆不下诊断。"""

from app.solver import FORWARD, REVERSED, analyze, find_candidates


def test_forward_match_candidate():
    base = ["R", "G", "B", "Y"]
    cands = find_candidates(base, ["G", "B"], "S1", 0)
    assert len(cands) == 1
    assert cands[0].start == 1 and cands[0].end == 2
    assert cands[0].orientation == FORWARD


def test_reversed_match_candidate():
    # 段从记号端录 [B, G]，调头后与原串 [G, B] 吻合
    base = ["R", "G", "B", "Y"]
    cands = find_candidates(base, ["B", "G"], "S1", 0)
    assert len(cands) == 1
    assert cands[0].start == 1 and cands[0].orientation == REVERSED


def test_blocked_positions_excluded():
    base = ["R", "R", "R", "R"]
    # 位置 1 被已接珠段占用
    cands = find_candidates(base, ["R", "R"], "S1", 1 << 1)
    starts = {(c.start, c.orientation) for c in cands}
    # 可用放置：[0,1] 撞障碍排除、[1,2] 排除，只剩 [2,3]
    assert (2, FORWARD) in starts
    assert (0, FORWARD) not in starts and (1, FORWARD) not in starts


def test_multi_solution_no_recommendation():
    # 两个相同单珠段都能放两个位置 => 多解，任何一段都不一致
    base = ["R", "R", "G", "G"]
    result = analyze(base, [("S1", ["R"]), ("S2", ["R"])], blocked_mask=0)
    assert result.solvable
    assert len(result.arrangements) >= 2
    assert all(s.status == "ambiguous" for s in result.segments)


def test_forced_segment_recommended():
    # S1 只能在位置 1-2；S2 有多个候选，但完整摆法受 S1 约束
    base = ["R", "G", "G", "R", "R"]
    result = analyze(
        base, [("S1", ["G", "G"]), ("S2", ["R"])], blocked_mask=0
    )
    assert result.solvable
    s1 = next(s for s in result.segments if s.label == "S1")
    assert s1.status == "recommended"
    assert s1.recommended.start == 1 and s1.recommended.end == 2
    # S2 可在 0、3、4 多个位置，不推荐
    s2 = next(s for s in result.segments if s.label == "S2")
    assert s2.status == "ambiguous"


def test_two_arrangements_share_forced_segment():
    # S1 固定在 0；S2/S3 可交换 => S1 在所有摆法中一致，S2、S3 不一致
    base = ["R", "G", "B", "B", "B"]
    result = analyze(
        base,
        [("S1", ["R"]), ("S2", ["B"]), ("S3", ["B"])],
        blocked_mask=0,
    )
    assert result.solvable
    s1 = next(s for s in result.segments if s.label == "S1")
    assert s1.status == "recommended" and s1.recommended.start == 0
    assert all(
        s.status == "ambiguous"
        for s in result.segments
        if s.label in ("S2", "S3")
    )


def test_unplaceable_segment_reason():
    base = ["R", "G", "B"]
    result = analyze(base, [("S1", ["Y", "Y"])], blocked_mask=0)
    assert not result.solvable
    s1 = result.segments[0]
    assert s1.status == "unplaceable" and s1.candidate_count == 0
    assert result.reason_codes and result.reason_codes[0]["code"] == "no_match"


def test_pair_conflict_diagnosed():
    # 两个双珠段都只能覆盖同一对位置，无法同时放下
    base = ["R", "R", "G"]
    result = analyze(
        base, [("S1", ["R", "R"]), ("S2", ["R", "R"])], blocked_mask=0
    )
    assert not result.solvable
    codes = {c["code"] for c in result.reason_codes}
    assert "pair_conflict" in codes


def test_segment_longer_than_base():
    base = ["R", "G"]
    result = analyze(base, [("S1", ["R", "G", "B"])], blocked_mask=0)
    assert not result.solvable
    assert result.segments[0].status == "unplaceable"


def test_palindrome_segment_dedup_to_one_placement():
    # 回文段正反向珠序相同，同一起始位置只保留一个放置 => 唯一物理摆法可推荐
    base = ["R", "G", "G", "R", "B"]
    result = analyze(base, [("S1", ["R", "G", "G", "R"])], blocked_mask=0)
    assert result.solvable
    s1 = result.segments[0]
    assert s1.candidate_count == 1
    assert s1.status == "recommended"
    assert s1.recommended.start == 0


def test_non_palindrome_two_positions_ambiguous():
    # 非回文段在多个位置都能整段吻合（含调头）=> 位置不一致，不推荐
    base = ["R", "G", "R", "G", "B"]
    result = analyze(base, [("S1", ["R", "G"])], blocked_mask=0)
    assert result.solvable
    s1 = result.segments[0]
    assert s1.candidate_count >= 2
    assert s1.status == "ambiguous"


def test_reversed_orientation_distinct_from_forward():
    # 非回文段：正向与调头命中不同起始位置时作为两个朝向不同的候选
    base = ["A", "B", "C", "B", "A"]
    cands = find_candidates(base, ["A", "B"], "S1", 0)
    # 正向 [A,B] 命中 0；调头后比较 [B,A] 命中 3
    orientations = {(c.start, c.orientation) for c in cands}
    assert (0, FORWARD) in orientations
    assert (3, REVERSED) in orientations


def test_truncated_enumeration_never_recommends():
    # 80 个同色位置 + 8 个同色单珠 => 摆法组合爆炸触发截断；
    # 截断后即使某段在已枚举摆法中只出现一种放置，也不能推荐
    base = ["R"] * 80
    result = analyze(base, [(f"Q{i}", ["R"]) for i in range(8)], blocked_mask=0)
    assert result.solvable
    assert result.arrangements_truncated
    assert all(s.status == "ambiguous" for s in result.segments)


def test_connected_segments_are_blockers():
    # 位置 0-1 被已接珠段占用，待接段只能在剩余位置找吻合
    base = ["R", "R", "G", "G", "B"]
    blocked = (1 << 0) | (1 << 1)
    result = analyze(base, [("S1", ["G", "G"])], blocked_mask=blocked)
    assert result.solvable
    s1 = result.segments[0]
    assert s1.status == "recommended"
    assert s1.recommended.start == 2
    assert result.blocked_mask == blocked


def test_brute_force_equivalence():
    # 随机用例：求解器结论必须与暴力枚举全部不重叠组合的结论一致
    import random

    rng = random.Random(42)
    palette = ["R", "G", "B"]
    for _ in range(60):
        n = rng.randint(3, 10)
        base = [rng.choice(palette) for _ in range(n)]
        seg_count = rng.randint(1, 4)
        segs = []
        for i in range(seg_count):
            L = rng.randint(1, min(3, n))
            segs.append((f"S{i}", [rng.choice(palette) for _ in range(L)]))
        result = analyze(base, segs, blocked_mask=0)

        # 独立暴力枚举：直接在原串每个位置试两种朝向，再做笛卡尔积过滤
        def raw_candidates(colors):
            L = len(colors)
            out = []
            for start in range(0, n - L + 1):
                for ori in (FORWARD, REVERSED):
                    seq = colors if ori == FORWARD else list(reversed(colors))
                    if all(base[start + k] == seq[k] for k in range(L)):
                        out.append((start, ori))
            # 回文段同位置两朝向物理等价，去重为 forward
            dedup = {}
            for start, ori in out:
                dedup.setdefault(start, (start, FORWARD))
            return list(dedup.values())

        brute_cands = [raw_candidates(colors) for _, colors in segs]
        brute_solutions = []

        def combine(idx, used_mask, picks):
            if idx == len(brute_cands):
                brute_solutions.append(tuple(picks))
                return
            for start, ori in brute_cands[idx]:
                mask = sum(1 << k for k in range(start, start + len(segs[idx][1])))
                if mask & used_mask == 0:
                    picks.append((start, ori))
                    combine(idx + 1, used_mask | mask, picks)
                    picks.pop()

        combine(0, 0, [])
        assert result.solvable == bool(brute_solutions)
        if not brute_solutions:
            continue
        for i, _ in enumerate(segs):
            distinct = {sol[i] for sol in brute_solutions}
            got = result.segments[i]
            if len(distinct) == 1:
                assert got.status == "recommended"
                assert (
                    got.recommended.start,
                    got.recommended.orientation,
                ) in distinct
            else:
                assert got.status == "ambiguous"
