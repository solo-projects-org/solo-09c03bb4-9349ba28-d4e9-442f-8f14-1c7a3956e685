"""Flask 应用：录入两版规则、选择一条新规则，求解并展示试跑结果。"""

import csv
import io

from flask import Flask, Response, render_template, request

from solver import (
    MAX_W,
    WEIGHTS,
    WEIGHT_LABELS,
    Rule,
    Ticket,
    solve,
)

app = Flask(__name__)

CSV_HEADER = ["gross_kg", "tare_kg", "declared_net_kg"]

# ---------- 预置样例（README 中有对应说明） ----------
PRESETS = {
    "solvable": {
        "name": "样例 A（有解，可下载）",
        "old": [
            {"kind": "interval", "weight": "gross", "low": 1000, "high": 8000},
            {"kind": "interval", "weight": "tare", "low": 0, "high": 3000},
            {"kind": "diff", "max_diff": 500},
        ],
        "new": [
            {"kind": "interval", "weight": "actual_net", "low": 100, "high": 6000},
            {"kind": "interval", "weight": "declared_net", "low": 0, "high": 5000},
            {"kind": "diff", "max_diff": 200},
        ],
        "target": 3,
    },
    "unsolvable": {
        "name": "样例 B（无解，最小阻断集 2 项）",
        "old": [
            {"kind": "interval", "weight": "declared_net", "low": 100, "high": 200},
        ],
        "new": [
            {"kind": "interval", "weight": "actual_net", "low": 100, "high": 200},
            {"kind": "diff", "max_diff": 100000},
            {"kind": "diff", "max_diff": 100},
        ],
        "target": 3,
    },
}


def _parse_int(raw: str, field_name: str, errors: list[str]) -> int | None:
    raw = (raw or "").strip()
    if raw == "":
        errors.append(f"{field_name}不能为空")
        return None
    try:
        v = int(raw)
    except ValueError:
        errors.append(f"{field_name}必须是整数，收到：{raw}")
        return None
    if not (0 <= v <= MAX_W):
        errors.append(f"{field_name}必须在 0~{MAX_W} 之间")
    return v


def _parse_rule_rows(prefix: str, errors: list[str]) -> list[Rule]:
    """解析形如 old_0_kind / old_0_weight ... 的表单行。"""
    rules: list[Rule] = []
    idx = 0
    while f"{prefix}_{idx}_kind" in request.form:
        kind = request.form.get(f"{prefix}_{idx}_kind", "")
        if kind not in ("interval", "diff"):
            break
        rid = f"{prefix[0].upper()}{idx + 1}"   # O1.. / N1..
        if kind == "interval":
            weight = request.form.get(f"{prefix}_{idx}_weight", "")
            low = _parse_int(request.form.get(f"{prefix}_{idx}_low", ""),
                             f"{rid} 下限", errors)
            high = _parse_int(request.form.get(f"{prefix}_{idx}_high", ""),
                              f"{rid} 上限", errors)
            rule = Rule(rid=rid, kind="interval", weight=weight, low=low, high=high)
        else:
            max_diff = _parse_int(request.form.get(f"{prefix}_{idx}_max_diff", ""),
                                  f"{rid} 差值上限", errors)
            rule = Rule(rid=rid, kind="diff", max_diff=max_diff)
        err = rule.validate()
        if err:
            errors.append(err)
        else:
            rules.append(rule)
        idx += 1
    return rules


def ticket_to_csv(ticket: Ticket) -> str:
    buf = io.StringIO()
    writer = csv.writer(buf, lineterminator="\n")
    writer.writerow(CSV_HEADER)
    writer.writerow([ticket.gross, ticket.tare, ticket.declared_net])
    return buf.getvalue()


def _run_rules(rules: list[Rule], ticket: Ticket) -> list[dict]:
    results = []
    for r in rules:
        ok, msg = r.evaluate(ticket)
        results.append({"rule": r, "ok": ok, "msg": msg})
    return results


@app.route("/", methods=["GET"])
def index():
    preset = request.args.get("preset", "")
    data = PRESETS.get(preset)
    return render_template("index.html", presets=PRESETS, loaded=data,
                           weight_choices=WEIGHTS,
                           weight_labels=WEIGHT_LABELS)


@app.route("/solve", methods=["POST"])
def do_solve():
    errors: list[str] = []
    old_rules = _parse_rule_rows("old", errors)
    new_rules = _parse_rule_rows("new", errors)
    target_id = request.form.get("target_id", "")

    if not new_rules:
        errors.append("新版至少需要一条规则")
    if target_id not in {r.rid for r in new_rules}:
        errors.append("请选择一条新规则作为目标规则")
    if errors:
        return render_template("index.html", presets=PRESETS, loaded=None,
                               weight_choices=WEIGHTS,
                               weight_labels=WEIGHT_LABELS, errors=errors), 400

    result = solve(old_rules, new_rules, target_id)

    if not result.solvable:
        return render_template(
            "index.html", presets=PRESETS, loaded=None,
            weight_choices=WEIGHTS, weight_labels=WEIGHT_LABELS,
            unsolvable=result,
        )

    ticket = result.ticket
    old_run = _run_rules(old_rules, ticket)
    new_run = _run_rules(new_rules, ticket)
    csv_text = ticket_to_csv(ticket)

    # 下载闸门条件：旧版全过，新版只有目标规则退回
    target_failed = next(x for x in new_run if x["rule"].rid == target_id)
    download_allowed = (
        all(x["ok"] for x in old_run)
        and target_failed["ok"] is False
        and all(x["ok"] for x in new_run if x["rule"].rid != target_id)
    )

    return render_template(
        "index.html", presets=PRESETS, loaded=None,
        weight_choices=WEIGHTS, weight_labels=WEIGHT_LABELS,
        result=result, ticket=ticket, old_run=old_run, new_run=new_run,
        csv_text=csv_text, download_allowed=download_allowed,
    )


@app.route("/download", methods=["POST"])
def download():
    """无状态下载：重新解析规则并完整复核闸门条件，通过后才下发 CSV。"""
    errors: list[str] = []
    old_rules = _parse_rule_rows("old", errors)
    new_rules = _parse_rule_rows("new", errors)
    target_id = request.form.get("target_id", "")
    if errors or target_id not in {r.rid for r in new_rules}:
        return Response("参数无效，拒绝下载", status=400)

    result = solve(old_rules, new_rules, target_id)
    if not result.solvable:
        return Response("当前规则组合无解，拒绝下载", status=409)

    ticket = result.ticket
    old_ok = all(r.evaluate(ticket)[0] for r in old_rules)
    new_results = {r.rid: r.evaluate(ticket)[0] for r in new_rules}
    gate_ok = (
        old_ok
        and new_results.get(target_id) is False
        and all(v for rid, v in new_results.items() if rid != target_id)
    )
    if not gate_ok:
        return Response("样单不满足下载闸门条件（旧版全过且新版仅目标规则退回）", status=409)

    csv_text = ticket_to_csv(ticket)
    return Response(
        csv_text,
        mimetype="text/csv",
        headers={
            "Content-Disposition":
                'attachment; filename="weighbridge_ticket_sample.csv"',
            "Content-Type": "text/csv; charset=utf-8",
        },
    )


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=8000)
