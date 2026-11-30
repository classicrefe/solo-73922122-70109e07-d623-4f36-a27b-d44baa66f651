"""领域模型、入参校验与补片计算。

采样号约定：一律为从 0 开始的整数采样下标（0 <= s < 采样总数）。
缺样区间用半开区间 [start, end) 表示，即 start 到 end-1 号采样需要补。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from decimal import ROUND_HALF_UP, Decimal


class ValidationError(ValueError):
    """请求中的拍点或缺样记录不合法。"""


@dataclass(frozen=True)
class CuePair:
    """一对同拍采样号：主录 primary 与备录 backup 在同一时刻对齐。"""

    primary: int
    backup: int


@dataclass(frozen=True)
class Gap:
    """主录上的缺样半开区间 [start, end)。"""

    start: int
    end: int


@dataclass
class PatchPlan:
    """一次补片计算的完整结果（随当前版本记录生成）。"""

    version: int
    primary_total: int
    backup_total: int
    # 最终要写入主录的补丁：主录采样号 -> 取自备录（插值/四舍五入后）的值
    fills: dict[int, int] = field(default_factory=dict)
    # 按连续段组织的可补区间，便于归档与展示
    fill_segments: list[dict] = field(default_factory=list)
    # 主录上补不齐的区间（半开）；非空时整单退回、不得交片
    unfillable: list[dict] = field(default_factory=list)
    can_deliver: bool = False


# --------------------------------------------------------------------------- #
# 记录校验
# --------------------------------------------------------------------------- #
def validate_gaps(raw_gaps: list[dict], primary_total: int) -> list[Gap]:
    gaps: list[Gap] = []
    for i, item in enumerate(raw_gaps):
        if not isinstance(item, dict) or "start" not in item or "end" not in item:
            raise ValidationError(f"缺样区间第 {i} 项必须包含 start、end")
        start, end = item["start"], item["end"]
        if not isinstance(start, int) or not isinstance(end, int) or isinstance(start, bool) or isinstance(end, bool):
            raise ValidationError(f"缺样区间第 {i} 项的 start/end 必须为整数")
        if start < 0 or end < 0:
            raise ValidationError(f"缺样区间第 {i} 项采样号不得为负")
        if start >= end:
            raise ValidationError(f"缺样区间第 {i} 项必须满足 start < end")
        if end > primary_total:
            raise ValidationError(
                f"缺样区间第 {i} 项越界：end={end} 超过主录长度 {primary_total}"
            )
        gaps.append(Gap(start, end))

    gaps.sort(key=lambda g: (g.start, g.end))
    for prev, cur in zip(gaps, gaps[1:]):
        if cur.start < prev.end:
            raise ValidationError(
                f"缺样区间重叠：[{prev.start},{prev.end}) 与 [{cur.start},{cur.end})"
            )
    return gaps


def validate_cues(raw_cues: list[dict], primary_total: int, backup_total: int) -> list[CuePair]:
    if not isinstance(raw_cues, list) or len(raw_cues) < 2:
        raise ValidationError("至少需要两对同拍采样号")
    cues: list[CuePair] = []
    for i, item in enumerate(raw_cues):
        if not isinstance(item, dict) or "primary" not in item or "backup" not in item:
            raise ValidationError(f"拍点第 {i} 项必须包含 primary、backup")
        p, b = item["primary"], item["backup"]
        if not isinstance(p, int) or not isinstance(b, int) or isinstance(p, bool) or isinstance(b, bool):
            raise ValidationError(f"拍点第 {i} 项的 primary/backup 必须为整数")
        if not (0 <= p < primary_total):
            raise ValidationError(f"拍点第 {i} 项主录采样号 {p} 越界（主录长度 {primary_total}）")
        if not (0 <= b < backup_total):
            raise ValidationError(f"拍点第 {i} 项备录采样号 {b} 越界（备录长度 {backup_total}）")
        cues.append(CuePair(primary=p, backup=b))

    # 两边采样号都须严格递增
    for i in range(1, len(cues)):
        if cues[i].primary <= cues[i - 1].primary:
            raise ValidationError(f"主录采样号必须严格递增：第 {i} 对 {cues[i].primary} 不大于 {cues[i - 1].primary}")
        if cues[i].backup <= cues[i - 1].backup:
            raise ValidationError(f"备录采样号必须严格递增：第 {i} 对 {cues[i].backup} 不大于 {cues[i - 1].backup}")
    return cues


# --------------------------------------------------------------------------- #
# 数值工具
# --------------------------------------------------------------------------- #
def round_half_up(value: float) -> int:
    """四舍五入（ROUND_HALF_UP，半数远离零），避免 Python 内置 round 的银行家舍入。"""
    return int(Decimal(repr(value)).quantize(Decimal("1"), rounding=ROUND_HALF_UP))


def _interpolate(sample_index_float: float, backup: list[int]) -> int:
    """备录小数位置线性插值，结果四舍五入到整数采样值。"""
    lo = int(sample_index_float)  # 向下取整
    frac = sample_index_float - lo
    if frac == 0.0:
        value = float(backup[lo])
    else:
        hi = lo + 1
        value = backup[lo] * (1.0 - frac) + backup[hi] * frac
    return round_half_up(value)


# --------------------------------------------------------------------------- #
# 补片主算法
# --------------------------------------------------------------------------- #
def plan_patch(
    cues: list[CuePair],
    gaps: list[Gap],
    primary: list[int],
    backup: list[int],
    version: int,
) -> PatchPlan:
    """按相邻拍点把主录缺样位置线性换算到备录并插值补齐。

    规则：
      - 仅补主录缺样；主录其它样点保持不动（归档时只存补丁，天然只存一份）。
      - 缺样落在首尾拍点之外 -> 该区间补不齐。
      - 换算出的备录位置所需样点缺失 -> 该样点补不齐。
      - 存在任何补不齐区间时，整单退回（can_deliver=False），fills 不产出。
    """
    plan = PatchPlan(
        version=version,
        primary_total=len(primary),
        backup_total=len(backup),
    )
    if not gaps:
        plan.can_deliver = True
        return plan

    p_first, p_last = cues[0].primary, cues[-1].primary
    bad_points: set[int] = set()

    # 为每个缺样样点找相邻拍点段；首尾拍点之外直接记为补不齐
    for gap in gaps:
        for s in range(gap.start, gap.end):
            if s < p_first or s > p_last:
                bad_points.add(s)

    def find_segment(s: int) -> tuple[CuePair, CuePair] | None:
        # 拍点数通常很少，线性扫描即可；cues 已按主录采样号递增
        for i in range(len(cues) - 1):
            if cues[i].primary <= s <= cues[i + 1].primary:
                return cues[i], cues[i + 1]
        return None

    # 段内线性换算（含边界拍点本身，命中拍点时直接取对应备录样点）
    candidate_fills: dict[int, int] = {}
    for gap in gaps:
        for s in range(gap.start, gap.end):
            if s in bad_points:
                continue
            seg = find_segment(s)
            if seg is None:  # 理论上不会发生，双保险
                bad_points.add(s)
                continue
            left, right = seg
            span_p = right.primary - left.primary
            ratio = (s - left.primary) / span_p
            b_float = left.backup + (right.backup - left.backup) * ratio
            # 插值需要 floor 与 floor+1 两个备录样点；边界处 ratio=1 直接命中
            lo = int(b_float)
            hi = lo if b_float == float(lo) else lo + 1
            if lo < 0 or hi >= len(backup):
                bad_points.add(s)
                continue
            candidate_fills[s] = _interpolate(b_float, backup)

    # 把补不齐的样点合并成连续区间输出
    unfillable = _points_to_ranges(sorted(bad_points))
    plan.unfillable = unfillable
    if unfillable:
        # 整次退回：不产出任何补丁
        plan.can_deliver = False
        return plan

    # 全部可补：按缺样区间组织成连续补丁段
    fills: dict[int, int] = {}
    segments: list[dict] = []
    for gap in gaps:
        seg_fills = {s: candidate_fills[s] for s in range(gap.start, gap.end)}
        fills.update(seg_fills)
        segments.append(
            {
                "start": gap.start,
                "end": gap.end,
                "count": len(seg_fills),
                "values": [seg_fills[s] for s in range(gap.start, gap.end)],
            }
        )
    plan.fills = fills
    plan.fill_segments = segments
    plan.can_deliver = True
    return plan


def _points_to_ranges(points: list[int]) -> list[dict]:
    if not points:
        return []
    ranges: list[dict] = []
    run_start = prev = points[0]
    for s in points[1:]:
        if s == prev + 1:
            prev = s
            continue
        ranges.append({"start": run_start, "end": prev + 1, "count": prev + 1 - run_start})
        run_start = prev = s
    ranges.append({"start": run_start, "end": prev + 1, "count": prev + 1 - run_start})
    return ranges
