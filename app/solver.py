"""旧磅单入仓判定核心。

业务背景
========
一批旧磅单在归档时，毛重与皮重按同一档距（10 / 100 / 1000 千克）四舍五入，
申报净重保留原值。入仓时要判断：每张票是否存在能还原归档读数、且满足固定
重量限制的整数毛重 / 皮重组合；再把这些组合逐一代入**导入时选定的那一版**
规则，决定该票的去向。

固定重量限制（与规则版本无关，始终生效）
----------------------------------------
* 毛重、皮重、申报净重均为 0 ~ 100000 的整数；
* 毛重 >= 皮重（因此实际净重 N = 毛重 - 皮重 也在 0 ~ 100000）。

档距还原
--------
四舍五入采用“半数向上”（round half up）。对档距 S（10 / 100 / 1000）和归档
读数 A：
* 若 A 不是 S 的整数倍，则不存在任何整数能四舍五入成 A；
* 否则整数原值范围是 [A - S/2, A + S/2 - 1]，再与 0 ~ 100000 取交。
  例如 S=1000, A=50000 -> [49500, 50499]；下界 49500 四舍五入为 50000
  （半数向上），而 50500 会进位到 51000。

逐票判定
--------
候选组合 C = {(G, T, D0) : G 可还原归档毛重, T 可还原归档皮重, G >= T,
三者均在固定限制内}，其中 D0 是归档申报净重原值。把 C 中每个组合代入所选
规则版本：
* C 为空                         -> archive_error（归档有误）；
* C 中全部组合通过               -> admitted（准入仓）；
* C 中全部组合未通过             -> rejected（退回）；
* 一部分通过、一部分未通过       -> pending（待查纸单）。

补录
----
可按票号补录纸单上的原值毛重 / 皮重（可只补一项，另一项沿用上次补录值）。
补录值必须同时满足：按档距四舍五入等于归档读数、在 0 ~ 100000 内、与另一项
（补录值或归档可还原范围）能组成 毛重 >= 皮重 的组合。任一条不满足，整次
补录退回，票的补录值和判定保持上一次结果。补录成功后，该票的候选组合按补录
值收缩，并立即用**导入时选定的规则版本**重新判定。
"""

from __future__ import annotations

from dataclasses import dataclass

MAX_W = 100000
STEPS = (10, 100, 1000)
WEIGHTS = ("gross", "tare", "declared_net", "actual_net")
WEIGHT_LABELS = {
    "gross": "毛重",
    "tare": "皮重",
    "declared_net": "申报净重",
    "actual_net": "实际净重",
}

STATUS_ADMITTED = "admitted"
STATUS_REJECTED = "rejected"
STATUS_PENDING = "pending"
STATUS_ARCHIVE_ERROR = "archive_error"
STATUS_LABELS = {
    STATUS_ADMITTED: "准入仓",
    STATUS_REJECTED: "退回",
    STATUS_PENDING: "待查纸单",
    STATUS_ARCHIVE_ERROR: "归档有误",
}


@dataclass(frozen=True)
class Rule:
    """一版规则中的单条规则。"""

    rid: str
    kind: str                    # "interval" | "diff"
    weight: str | None = None    # interval 时取 WEIGHTS 之一
    low: int | None = None
    high: int | None = None
    max_diff: int | None = None

    def validate(self) -> str | None:
        """返回错误信息；合法返回 None。"""
        if self.kind == "interval":
            if self.weight not in WEIGHTS:
                return f"规则 {self.rid} 缺少有效的重量字段"
            if self.low is None or self.high is None:
                return f"规则 {self.rid} 缺少区间上下限"
            if not (0 <= self.low <= MAX_W and 0 <= self.high <= MAX_W):
                return f"规则 {self.rid} 的区间边界必须在 0~{MAX_W}"
            if self.low > self.high:
                return f"规则 {self.rid} 的下限大于上限"
        elif self.kind == "diff":
            if self.max_diff is None or not (0 <= self.max_diff <= MAX_W):
                return f"规则 {self.rid} 的差值上限必须在 0~{MAX_W}"
        else:
            return f"规则 {self.rid} 类型非法"
        return None

    def describe(self) -> str:
        if self.kind == "interval":
            return f"{WEIGHT_LABELS[self.weight]} ∈ [{self.low}, {self.high}]"
        return f"|申报净重 − 实际净重| ≤ {self.max_diff}"

    def evaluate(self, gross: int, tare: int, declared_net: int) -> bool:
        """判定一个确定的整数组合是否通过本规则。"""
        actual_net = gross - tare
        if self.kind == "interval":
            value = {
                "gross": gross,
                "tare": tare,
                "declared_net": declared_net,
                "actual_net": actual_net,
            }[self.weight]
            return self.low <= value <= self.high
        return abs(declared_net - actual_net) <= self.max_diff


@dataclass(frozen=True)
class ArchivedTicket:
    """一张归档磅单：票号、归档毛重、归档皮重、申报净重（保留原值）。"""

    ticket_id: str
    gross: int
    tare: int
    declared_net: int


def round_half_up(value: int, step: int) -> int:
    """按档距四舍五入（半数向上）。"""
    if step not in STEPS:
        raise ValueError(f"档距必须是 {STEPS} 之一")
    return (value + step // 2) // step * step


def raw_value_range(archived: int, step: int) -> tuple[int, int] | None:
    """归档读数 A 对应的整数原值闭区间；A 不是档距整数倍时返回 None。"""
    if step not in STEPS:
        raise ValueError(f"档距必须是 {STEPS} 之一")
    if archived % step != 0:
        return None
    half = step // 2
    return max(0, archived - half), min(MAX_W, archived + half - 1)


def _count_candidates(g_lo: int, g_hi: int, t_lo: int, t_hi: int) -> int:
    """候选取值内满足 毛重>=皮重 的整数组合数（毛重区间宽度不超过档距）。"""
    if g_lo > g_hi or t_lo > t_hi or g_hi < t_lo:
        return 0
    total = 0
    for g in range(g_lo, g_hi + 1):
        hi = min(t_hi, g)
        if hi >= t_lo:
            total += hi - t_lo + 1
    return total


def _rule_bounds(rule: Rule, declared_net: int):
    """把一条规则化为一组 (毛重, 皮重, 实际净重) 上下界；申报净重恒定不满足时返回 None。"""
    g = (0, MAX_W)
    t = (0, MAX_W)
    n = (0, MAX_W)
    if rule.kind == "interval":
        if rule.weight == "gross":
            g = (rule.low, rule.high)
        elif rule.weight == "tare":
            t = (rule.low, rule.high)
        elif rule.weight == "actual_net":
            n = (rule.low, rule.high)
        else:  # declared_net：对一张票是常量
            if not (rule.low <= declared_net <= rule.high):
                return None
    else:
        n = (max(0, declared_net - rule.max_diff),
             min(MAX_W, declared_net + rule.max_diff))
    return g[0], g[1], t[0], t[1], n[0], n[1]


def _count_passing(g_lo: int, g_hi: int, t_lo: int, t_hi: int,
                   declared_net: int, rules: list[Rule]) -> int:
    """候选组合中能同时通过全部规则的数量。"""
    b_g_lo, b_g_hi = 0, MAX_W
    b_t_lo, b_t_hi = 0, MAX_W
    b_n_lo, b_n_hi = 0, MAX_W
    for rule in rules:
        bounds = _rule_bounds(rule, declared_net)
        if bounds is None:
            return 0
        b_g_lo = max(b_g_lo, bounds[0])
        b_g_hi = min(b_g_hi, bounds[1])
        b_t_lo = max(b_t_lo, bounds[2])
        b_t_hi = min(b_t_hi, bounds[3])
        b_n_lo = max(b_n_lo, bounds[4])
        b_n_hi = min(b_n_hi, bounds[5])
    g_lo = max(g_lo, b_g_lo)
    g_hi = min(g_hi, b_g_hi)
    t_lo = max(t_lo, b_t_lo)
    t_hi = min(t_hi, b_t_hi)
    if g_lo > g_hi or t_lo > t_hi or b_n_lo > b_n_hi:
        return 0
    total = 0
    for g in range(g_lo, g_hi + 1):
        lo = max(t_lo, g - b_n_hi)
        hi = min(t_hi, g - b_n_lo)
        if hi >= lo:
            total += hi - lo + 1
    return total


@dataclass(frozen=True)
class Judgement:
    status: str
    reason: str
    candidate_count: int
    pass_count: int
    gross_range: tuple[int, int] | None
    tare_range: tuple[int, int] | None
    blocking_rule_ids: tuple[str, ...] = ()


def _archive_error_reason(ticket: ArchivedTicket, step: int,
                          gross_range, tare_range) -> str:
    if gross_range is None:
        return (f"归档毛重 {ticket.gross} 千克不是档距 {step} 的整数倍，"
                f"不存在能四舍五入得到它的整数原值。")
    if tare_range is None:
        return (f"归档皮重 {ticket.tare} 千克不是档距 {step} 的整数倍，"
                f"不存在能四舍五入得到它的整数原值。")
    return (f"归档毛重 {ticket.gross}（可还原 {gross_range[0]}~{gross_range[1]}）、"
            f"皮重 {ticket.tare}（可还原 {tare_range[0]}~{tare_range[1]}）"
            f"在毛重 ≥ 皮重的固定限制下没有任何整数组合。")


def judge(ticket: ArchivedTicket, step: int, rules: list[Rule],
          sup_gross: int | None = None, sup_tare: int | None = None) -> Judgement:
    """逐票判定。

    sup_gross / sup_tare 是已经过 check_supplement 校验的补录原值；
    为 None 表示该侧仍使用归档可还原范围。
    """
    if sup_gross is not None:
        gross_range: tuple[int, int] | None = (sup_gross, sup_gross)
    else:
        gross_range = raw_value_range(ticket.gross, step)
    if sup_tare is not None:
        tare_range: tuple[int, int] | None = (sup_tare, sup_tare)
    else:
        tare_range = raw_value_range(ticket.tare, step)

    if gross_range is None or tare_range is None:
        return Judgement(STATUS_ARCHIVE_ERROR,
                         _archive_error_reason(ticket, step, gross_range, tare_range),
                         0, 0, gross_range, tare_range)

    g_lo, g_hi = gross_range
    t_lo, t_hi = tare_range
    candidate_count = _count_candidates(g_lo, g_hi, t_lo, t_hi)
    if candidate_count == 0:
        return Judgement(STATUS_ARCHIVE_ERROR,
                         _archive_error_reason(ticket, step, gross_range, tare_range),
                         0, 0, gross_range, tare_range)

    pass_count = _count_passing(g_lo, g_hi, t_lo, t_hi,
                                ticket.declared_net, rules)

    if pass_count == candidate_count:
        return Judgement(
            STATUS_ADMITTED,
            f"{candidate_count} 个候选整数组合全部通过所选版本的 {len(rules)} 条规则。",
            candidate_count, pass_count, gross_range, tare_range,
        )
    if pass_count == 0:
        blocking = tuple(
            r.rid for r in rules
            if _count_passing(g_lo, g_hi, t_lo, t_hi,
                              ticket.declared_net, [r]) == 0
        )
        if blocking:
            detail = "其中规则 " + "、".join(blocking) + " 单独看也无任何候选组合能通过。"
        else:
            detail = "各规则单独都有候选组合能通过，但没有组合能同时通过全部规则。"
        return Judgement(
            STATUS_REJECTED,
            f"{candidate_count} 个候选整数组合全部未通过所选规则；{detail}",
            candidate_count, pass_count, gross_range, tare_range, blocking,
        )
    return Judgement(
        STATUS_PENDING,
        f"{candidate_count} 个候选整数组合中有 {pass_count} 个通过、"
        f"{candidate_count - pass_count} 个未通过，需核对纸单。",
        candidate_count, pass_count, gross_range, tare_range,
    )


def check_supplement(ticket: ArchivedTicket, step: int,
                     current_gross: int | None, current_tare: int | None,
                     new_gross: int | None, new_tare: int | None) -> str | None:
    """校验一次补录；合法返回 None，否则返回退回原因。

    new_gross / new_tare 为本次提交的补录值（None 表示该侧不提交）。
    current_* 是此前已生效的补录值：已补原值必须继续成立，同一项不允许改成
    不同的值，否则这次补录整次退回、保留上次结果。
    """
    if new_gross is None and new_tare is None:
        return "请至少填写毛重或皮重一项后再补录。"

    for label, value, current in (
        ("毛重", new_gross, current_gross),
        ("皮重", new_tare, current_tare),
    ):
        if value is not None and current is not None and value != current:
            return (f"该票{label}已补录为 {current} 千克，本次提交 {value} 千克"
                    f"与已补原值不一致，本次补录已退回，保留上次结果。")

    for label, value, archived in (
        ("毛重", new_gross, ticket.gross),
        ("皮重", new_tare, ticket.tare),
    ):
        if value is None:
            continue
        if not isinstance(value, int) or not (0 <= value <= MAX_W):
            return f"补录{label}必须是 0~{MAX_W} 的整数。"
        rounded = round_half_up(value, step)
        if rounded != archived:
            return (f"补录{label} {value} 千克按档距 {step} 四舍五入为 {rounded}，"
                    f"与归档读数 {archived} 不一致，本次补录已退回。")

    gross = new_gross if new_gross is not None else current_gross
    tare = new_tare if new_tare is not None else current_tare
    gross_range = (gross, gross) if gross is not None else raw_value_range(ticket.gross, step)
    tare_range = (tare, tare) if tare is not None else raw_value_range(ticket.tare, step)
    if (gross_range is None or tare_range is None
            or _count_candidates(*gross_range, *tare_range) == 0):
        return ("补录后毛重、皮重无法同时满足归档读数、已补原值和"
                "毛重 ≥ 皮重的固定限制，本次补录已退回，保留上次结果。")
    return None


def admitted_ticket_ids(tickets: list[tuple[ArchivedTicket, Judgement]]) -> list[str]:
    return [ticket.ticket_id for ticket, judgement in tickets
            if judgement.status == STATUS_ADMITTED]
