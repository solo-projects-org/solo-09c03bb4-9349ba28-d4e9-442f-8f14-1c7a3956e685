"""核心求解器：为指定新规则寻找可单独触发它的样单，无解时求最小阻断集。

问题模型
========
磅单三个整数变量（单位：千克，取值均在 [0, 100000]）：
    G 毛重, T 皮重, D 申报净重；实际净重 N = G - T >= 0。

两类规则：
1. interval：限定某一重量（G/T/D/N）的闭区间 [low, high]。
2. diff：限定 |D - N| <= c。

样单拒收一条规则的条件是三个互斥分支之一：
    interval 规则：N_w > high（high 分支）或 N_w < low（low 分支）
    diff 规则：    D - N >= c+1（d_minus_n_gte）或 N - D >= c+1（n_minus_d_gte）

求解：在“硬约束（固定限制）+ 旧版规则 + 其余新规则”之上叠加 R* 的某一拒收分支，
区间约束做整数闭区间交，差值约束用精确存在性判据，逐分支判定并构造见证样单。

无解时用删除法（deletion filter）求包含意义下最小的阻断集：
保留硬约束与 R* 拒收条件，逐个尝试删除候选规则，若删除后仍无解则永久删除，
否则保留。最终集合中少任一项就有解。
"""

from dataclasses import dataclass, field

MAX_W = 100000
WEIGHTS = ("gross", "tare", "declared_net", "actual_net")
WEIGHT_LABELS = {
    "gross": "毛重",
    "tare": "皮重",
    "declared_net": "申报净重",
    "actual_net": "实际净重",
}


@dataclass
class Rule:
    rid: str
    kind: str          # "interval" | "diff"
    weight: str | None = None   # interval 时取 WEIGHTS 之一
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

    def evaluate(self, ticket: "Ticket") -> tuple[bool, str]:
        """对一张磅单执行校验，返回 (是否通过, 说明)。"""
        if self.kind == "interval":
            value = ticket.value_of(self.weight)
            ok = self.low <= value <= self.high
            label = WEIGHT_LABELS[self.weight]
            if ok:
                return True, f"{label}={value} 落在 [{self.low}, {self.high}] 内"
            return False, f"{label}={value} 超出 [{self.low}, {self.high}]"
        diff = abs(ticket.declared_net - ticket.actual_net)
        ok = diff <= self.max_diff
        if ok:
            return True, f"|申报净重−实际净重|={diff} ≤ {self.max_diff}"
        return False, f"|申报净重−实际净重|={diff} > {self.max_diff}"


@dataclass
class Ticket:
    gross: int
    tare: int
    declared_net: int

    @property
    def actual_net(self) -> int:
        return self.gross - self.tare

    def value_of(self, weight: str) -> int:
        return {
            "gross": self.gross,
            "tare": self.tare,
            "declared_net": self.declared_net,
            "actual_net": self.actual_net,
        }[weight]

    def validate_hard(self) -> str | None:
        for name, v in (
            ("毛重", self.gross),
            ("皮重", self.tare),
            ("申报净重", self.declared_net),
        ):
            if not isinstance(v, int) or not (0 <= v <= MAX_W):
                return f"{name}必须是 0~{MAX_W} 的整数"
        if self.gross < self.tare:
            return "毛重必须不小于皮重"
        return None


@dataclass
class _Interval:
    lo: int
    hi: int

    def clamp(self, lo: int, hi: int) -> None:
        self.lo = max(self.lo, lo)
        self.hi = min(self.hi, hi)

    @property
    def empty(self) -> bool:
        return self.lo > self.hi


@dataclass
class _Branch:
    """R* 的一个拒收分支。"""
    branch_type: str
    weight: str | None = None
    low: int | None = None
    high: int | None = None
    max_diff: int | None = None
    label: str = ""


@dataclass
class _Constraints:
    iv: dict[str, _Interval]
    diff_c: int | None

    @classmethod
    def build(cls, rules: list[Rule]) -> "_Constraints":
        iv = {
            "gross": _Interval(0, MAX_W),
            "tare": _Interval(0, MAX_W),
            "declared_net": _Interval(0, MAX_W),
            "actual_net": _Interval(0, MAX_W),
        }
        diff_c: int | None = None
        for r in rules:
            if r.kind == "interval":
                iv[r.weight].clamp(r.low, r.high)
            else:
                diff_c = r.max_diff if diff_c is None else min(diff_c, r.max_diff)
        return cls(iv, diff_c)


def _gross_tare_n_range(g: _Interval, t: _Interval) -> tuple[int, int]:
    """给定 G、T 的整数区间（含 G>=T 的硬性要求），N=G-T 的可达范围。"""
    n_lo = max(0, g.lo - t.hi)
    n_hi = min(MAX_W, g.hi - t.lo)
    return n_lo, n_hi


def feasible_branch(rules: list[Rule], branch: _Branch) -> Ticket | None:
    """判定在给定规则集 + 某拒收分支下是否存在合法样单；存在则返回一张见证磅单。

    统一模型：固定 D 后，每个差值约束给出 N=G-T 的一个整数允许窗口，
    各窗口与 N 自身区间的交非空即可行（线性约束在整数盒上的精确存在性）：
      |D-N| <= c        ->  N ∈ [d-c, d+c]
      D - N >= c+1      ->  N <= d-c-1
      N - D >= c+1      ->  N >= d+c+1
    最后由独立复核兜底。
    """
    cs = _Constraints.build(rules)
    iv, diff_c = cs.iv, cs.diff_c

    # 1) interval 型分支直接收紧对应重量区间
    if branch.branch_type == "interval_high":
        iv[branch.weight].clamp(branch.high + 1, MAX_W)   # w > high
    elif branch.branch_type == "interval_low":
        iv[branch.weight].clamp(0, branch.low - 1)        # w < low

    if any(i.empty for i in iv.values()):
        return None

    # 2) N 必须能由 G-T 在 G>=T 下达到
    n_lo_gt, n_hi_gt = _gross_tare_n_range(iv["gross"], iv["tare"])
    iv["actual_net"].clamp(n_lo_gt, n_hi_gt)
    if iv["actual_net"].empty:
        return None

    d_iv, n_iv = iv["declared_net"], iv["actual_net"]

    def window_for(d: int) -> _Interval | None:
        """给定 D=d 时，全部差值约束允许的 N 窗口；与 N 区间交空则返回 None。"""
        lo, hi = n_iv.lo, n_iv.hi
        if diff_c is not None:
            lo = max(lo, d - diff_c)
            hi = min(hi, d + diff_c)
        if branch.branch_type == "d_minus_n_gte":
            hi = min(hi, d - branch.max_diff - 1)
        elif branch.branch_type == "n_minus_d_gte":
            lo = max(lo, d + branch.max_diff + 1)
        if lo > hi:
            return None
        return _Interval(lo, hi)

    # 3) 把窗口非空条件整理为 d 的整数闭区间交，O(1) 求可行 d：
    #    通用窗口下界 L(d)=max(n_lo, d-c0, d+kb)，上界 H(d)=min(n_hi, d+c0, d-ka)
    #    其中 c0=diff_c（无则忽略），ka=拒收 D-N 阈值，kb=拒收 N-D 阈值。
    d_lo, d_hi = d_iv.lo, d_iv.hi

    def shrink(d_lo: int, d_hi: int) -> tuple[int, int] | None:
        lo, hi = d_lo, d_hi
        # n_lo <= d + c0   -> d >= n_lo - c0
        # n_lo <= d - ka   -> d >= n_lo + ka
        # d - c0 <= n_hi   -> d <= n_hi + c0
        # d + kb <= n_hi   -> d <= n_hi - kb
        if diff_c is not None:
            lo = max(lo, n_iv.lo - diff_c)
            hi = min(hi, n_iv.hi + diff_c)
        if branch.branch_type == "d_minus_n_gte":
            lo = max(lo, n_iv.lo + branch.max_diff + 1)
        if branch.branch_type == "n_minus_d_gte":
            hi = min(hi, n_iv.hi - branch.max_diff - 1)
        return (lo, hi) if lo <= hi else None

    feasible_d = shrink(d_lo, d_hi)
    if feasible_d is None:
        return None
    d = feasible_d[0]
    win = window_for(d)
    if win is None:
        # 理论上不会发生（代数判据与窗口等价），保险起见再试另一端
        d = feasible_d[1]
        win = window_for(d)
        if win is None:
            return None
    n = win.lo

    # 4) 由 N 构造 G/T：T ∈ [t_lo,t_hi] ∩ [g_lo-n, g_hi-n]
    g_iv, t_iv = iv["gross"], iv["tare"]
    t_lo2 = max(t_iv.lo, g_iv.lo - n)
    t_hi2 = min(t_iv.hi, g_iv.hi - n)
    if t_lo2 > t_hi2:
        return None
    t = t_lo2
    g = t + n

    ticket = Ticket(gross=g, tare=t, declared_net=d)
    # 5) 独立复核：硬约束、全部规则通过、分支拒收条件成立
    if ticket.validate_hard() is not None:
        return None
    for r in rules:
        ok, _ = r.evaluate(ticket)
        if not ok:
            return None
    if not _branch_holds(ticket, branch):
        return None
    return ticket


def _branch_holds(ticket: Ticket, branch: _Branch) -> bool:
    if branch.branch_type == "interval_high":
        return ticket.value_of(branch.weight) > branch.high
    if branch.branch_type == "interval_low":
        return ticket.value_of(branch.weight) < branch.low
    if branch.branch_type == "d_minus_n_gte":
        return ticket.declared_net - ticket.actual_net >= branch.max_diff + 1
    if branch.branch_type == "n_minus_d_gte":
        return ticket.actual_net - ticket.declared_net >= branch.max_diff + 1
    return False


def _branches_of(rule: Rule) -> list[_Branch]:
    if rule.kind == "interval":
        return [
            _Branch("interval_high", weight=rule.weight, high=rule.high,
                    label=f"{WEIGHT_LABELS[rule.weight]} > {rule.high}"),
            _Branch("interval_low", weight=rule.weight, low=rule.low,
                    label=f"{WEIGHT_LABELS[rule.weight]} < {rule.low}"),
        ]
    return [
        _Branch("d_minus_n_gte", max_diff=rule.max_diff,
                label=f"申报净重 − 实际净重 ≥ {rule.max_diff + 1}"),
        _Branch("n_minus_d_gte", max_diff=rule.max_diff,
                label=f"实际净重 − 申报净重 ≥ {rule.max_diff + 1}"),
    ]


@dataclass
class SolveResult:
    solvable: bool
    ticket: Ticket | None = None
    branch: _Branch | None = None
    target: Rule | None = None
    core: list[Rule] = field(default_factory=list)
    note: str = ""


def solve(old_rules: list[Rule], new_rules: list[Rule], target_id: str,
          fixed_rules: list[Rule] | None = None) -> SolveResult:
    """主入口：为 target_id 指定的新规则寻找能单独触发它的样单。

    fixed_rules 与重量硬限制同等对待：始终生效、不参与阻断集的删除过程。
    """
    target = next((r for r in new_rules if r.rid == target_id), None)
    if target is None:
        raise ValueError("所选新规则不存在")

    fixed_rules = fixed_rules or []
    fixed_ids = {r.rid for r in fixed_rules}
    base_rules = fixed_rules + old_rules + [
        r for r in new_rules if r.rid != target_id
    ]

    for branch in _branches_of(target):
        ticket = feasible_branch(base_rules, branch)
        if ticket is not None:
            return SolveResult(True, ticket=ticket, branch=branch, target=target)

    # 无解：删除法求包含意义下最小阻断集（fixed_rules 不可删除）
    candidates = [r for r in base_rules if r.rid not in fixed_ids]
    core: list[Rule] = []
    for r in list(candidates):
        rest = fixed_rules + [x for x in candidates if x.rid != r.rid]
        still_unsat = all(
            feasible_branch(rest, b) is None for b in _branches_of(target)
        )
        if still_unsat:
            candidates = [x for x in candidates if x.rid != r.rid]
        else:
            core.append(r)

    # 复核最小性：少任一项必须有解（固定限制仍保留）
    for r in core:
        rest = fixed_rules + [x for x in core if x.rid != r.rid]
        if all(feasible_branch(rest, b) is None for b in _branches_of(target)):
            raise RuntimeError(f"阻断集最小性复核失败: {r.rid}")

    if not core:
        note = "所选规则的拒收条件在重量固定限制下本身不可能出现，无需其它规则即可阻断所有样单。"
    else:
        note = ("保留重量固定限制与所选规则拒收条件，以下规则已足以挡住所有样单；"
                "少任一项即有解。")
    return SolveResult(False, target=target, core=core, note=note)
