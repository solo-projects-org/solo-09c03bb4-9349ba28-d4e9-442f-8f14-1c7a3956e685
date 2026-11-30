"""旧磅单入仓校验：单元、Web 路由与暴力枚举交叉验证。

运行（仓库根目录）：python -m unittest -v app.test_app
"""

from __future__ import annotations

import csv
import io
import random
import unittest

from app.app import CsvImportError, DEMO_CSV_TEXT, RULESETS, app, parse_csv
from app.solver import (
    MAX_W,
    STATUS_ADMITTED,
    STATUS_ARCHIVE_ERROR,
    STATUS_PENDING,
    STATUS_REJECTED,
    STEPS,
    ArchivedTicket,
    Rule,
    check_supplement,
    judge,
    raw_value_range,
    round_half_up,
)


def interval(rid, weight, low, high):
    return Rule(rid, "interval", weight=weight, low=low, high=high)


def diff(rid, c):
    return Rule(rid, "diff", max_diff=c)


class StepRoundingTests(unittest.TestCase):
    def test_half_up(self):
        self.assertEqual(round_half_up(499, 1000), 0)
        self.assertEqual(round_half_up(500, 1000), 1000)
        self.assertEqual(round_half_up(49500, 1000), 50000)
        self.assertEqual(round_half_up(50499, 1000), 50000)
        self.assertEqual(round_half_up(50500, 1000), 51000)
        self.assertEqual(round_half_up(5, 10), 10)
        self.assertEqual(round_half_up(4, 10), 0)

    def test_invalid_step(self):
        for bad in (0, 1, 25, 5000):
            with self.assertRaises(ValueError):
                round_half_up(10, bad)

    def test_range_roundtrip_all_steps(self):
        for step in STEPS:
            for multiple in range(0, MAX_W + 1, step):
                rng = raw_value_range(multiple, step)
                self.assertIsNotNone(rng)
                lo, hi = rng
                self.assertEqual(round_half_up(lo, step), multiple)
                self.assertEqual(round_half_up(hi, step), multiple)
                if lo > 0:
                    self.assertNotEqual(round_half_up(lo - 1, step), multiple)
                if hi < MAX_W:
                    self.assertNotEqual(round_half_up(hi + 1, step), multiple)

    def test_non_multiple_has_no_preimage(self):
        for step in STEPS:
            self.assertIsNone(raw_value_range(step // 2, step))
            self.assertIsNone(raw_value_range(step + step // 2, step))

    def test_clamped_at_domain_edges(self):
        self.assertEqual(raw_value_range(0, 1000), (0, 499))
        self.assertEqual(raw_value_range(MAX_W, 1000), (MAX_W - 500, MAX_W))
        self.assertEqual(raw_value_range(0, 10), (0, 4))


class JudgementTests(unittest.TestCase):
    def test_archive_error_non_multiple(self):
        t = ArchivedTicket("X", 50050, 20000, 29500)
        j = judge(t, 1000, RULESETS["v2"]["rules"])
        self.assertEqual(j.status, STATUS_ARCHIVE_ERROR)
        self.assertEqual(j.candidate_count, 0)

    def test_archive_error_gross_below_tare(self):
        # 归档毛重 0 只能还原到 0~499，皮重 1000 只能还原到 500~1499
        t = ArchivedTicket("X", 0, 1000, 0)
        j = judge(t, 1000, RULESETS["v1"]["rules"])
        self.assertEqual(j.status, STATUS_ARCHIVE_ERROR)
        self.assertIn("毛重 ≥ 皮重", j.reason)

    def test_all_pass_is_admitted(self):
        t = ArchivedTicket("X", 1000, 1000, 500)
        j = judge(t, 1000, RULESETS["v2"]["rules"])
        self.assertEqual(j.status, STATUS_ADMITTED)
        self.assertEqual(j.candidate_count, j.pass_count)
        self.assertGreater(j.candidate_count, 0)

    def test_all_fail_is_rejected(self):
        t = ArchivedTicket("X", 60000, 20000, 39000)
        j = judge(t, 1000, RULESETS["v2"]["rules"])
        self.assertEqual(j.status, STATUS_REJECTED)
        self.assertEqual(j.pass_count, 0)
        self.assertEqual(j.blocking_rule_ids, ("V2R1",))

    def test_mixed_is_pending(self):
        t = ArchivedTicket("X", 50000, 20000, 29500)
        j = judge(t, 1000, RULESETS["v2"]["rules"])
        self.assertEqual(j.status, STATUS_PENDING)
        self.assertGreater(j.pass_count, 0)
        self.assertLess(j.pass_count, j.candidate_count)

    def test_ruleset_version_matters(self):
        t = ArchivedTicket("X", 50000, 20000, 29500)
        self.assertEqual(judge(t, 1000, RULESETS["v1"]["rules"]).status,
                         STATUS_ADMITTED)
        self.assertEqual(judge(t, 1000, RULESETS["v2"]["rules"]).status,
                         STATUS_PENDING)

    def test_declared_net_rule_constant(self):
        t = ArchivedTicket("X", 50000, 20000, 29500)
        rules = [interval("R", "declared_net", 0, 20000)]
        j = judge(t, 1000, rules)
        self.assertEqual(j.status, STATUS_REJECTED)
        self.assertEqual(j.pass_count, 0)
        self.assertEqual(j.blocking_rule_ids, ("R",))


class JudgeBruteForce(unittest.TestCase):
    """档距 10（候选 ≤ 100 个组合）下穷举，与判定计数交叉验证。"""

    def test_random_judgements(self):
        rng = random.Random(20261130)
        seen = set()
        for _ in range(300):
            gross = rng.randrange(0, 60) * 10
            tare = rng.randrange(0, 60) * 10
            declared = rng.randrange(0, 80) * 5
            rules = []
            for i in range(rng.randint(0, 3)):
                if rng.random() < 0.6:
                    rules.append(interval(
                        f"R{i}", rng.choice(("gross", "tare",
                                             "declared_net", "actual_net")),
                        rng.randint(0, 40), rng.randint(0, 120)))
                    if rules[-1].low > rules[-1].high:
                        rules[-1] = Rule(rules[-1].rid, "interval",
                                         weight=rules[-1].weight,
                                         low=rules[-1].high,
                                         high=rules[-1].low)
                else:
                    rules.append(diff(f"R{i}", rng.randint(0, 80)))

            t = ArchivedTicket("X", gross, tare, declared)
            j = judge(t, 10, rules)

            g_rng = raw_value_range(gross, 10)
            t_rng = raw_value_range(tare, 10)
            candidates = []
            if g_rng and t_rng:
                for g in range(g_rng[0], g_rng[1] + 1):
                    for tt in range(t_rng[0], t_rng[1] + 1):
                        if g >= tt:
                            candidates.append((g, tt))
            expect_pass = sum(
                1 for g, tt in candidates
                if all(r.evaluate(g, tt, declared) for r in rules)
            )

            self.assertEqual(j.candidate_count, len(candidates),
                             (t, rules, j))
            self.assertEqual(j.pass_count, expect_pass, (t, rules, j))
            if not candidates:
                expected = STATUS_ARCHIVE_ERROR
            elif expect_pass == len(candidates):
                expected = STATUS_ADMITTED
            elif expect_pass == 0:
                expected = STATUS_REJECTED
            else:
                expected = STATUS_PENDING
            self.assertEqual(j.status, expected, (t, rules, j))
            seen.add(expected)
        self.assertIn(STATUS_ADMITTED, seen)
        self.assertIn(STATUS_REJECTED, seen)
        self.assertIn(STATUS_ARCHIVE_ERROR, seen)

    def test_pending_is_mixed(self):
        # 毛重归档 100 -> 可还原 95~104；规则只让毛重 <= 99 通过
        t = ArchivedTicket("X", 100, 100, 0)
        j = judge(t, 10, [interval("R", "gross", 0, 99)])
        self.assertEqual(j.status, STATUS_PENDING)
        # 毛重、皮重各 10 个可还原值，满足毛重 ≥ 皮重的组合 10+9+…+1 = 55
        self.assertEqual(j.candidate_count, 55)
        # 其中毛重 95~99 的 1+2+3+4+5 = 15 个通过
        self.assertEqual(j.pass_count, 15)


class SupplementRules(unittest.TestCase):
    def setUp(self):
        self.t = ArchivedTicket("X", 1000, 1000, 500)

    def test_none_filled(self):
        self.assertIsNotNone(check_supplement(self.t, 1000, None, None,
                                              None, None))

    def test_gross_outside_archive_band(self):
        self.assertIsNotNone(check_supplement(self.t, 1000, None, None,
                                              1500, None))
        self.assertIsNone(check_supplement(self.t, 1000, None, None,
                                           1499, None))

    def test_non_integer_not_reachable_here(self):
        # 非整数在 Web 层解析时拦截；此函数只接收 int / None
        self.assertIsNotNone(check_supplement(self.t, 10, None, None,
                                              1005, None))

    def test_conflict_with_existing_supplement(self):
        # 已补毛重 500，再补皮重 1499 会违反毛重 >= 皮重
        self.assertIsNotNone(check_supplement(self.t, 1000, 500, None,
                                              None, 1499))
        # 只补皮重 500 仍可行
        self.assertIsNone(check_supplement(self.t, 1000, 500, None, None, 500))

    def test_same_field_cannot_be_changed(self):
        # 已补毛重 500：提交相同值 500 幂等通过；提交 800 与已补原值冲突
        self.assertIsNone(check_supplement(self.t, 1000, 500, None, 500, None))
        reason = check_supplement(self.t, 1000, 500, None, 800, None)
        self.assertIsNotNone(reason)
        self.assertIn("已补原值", reason)
        # 未补录的一侧仍可补
        # 皮重 500~1499 都能还原归档 1000
        self.assertIsNone(check_supplement(self.t, 1000, None, None, None, 800))

    def test_both_supplied_one_side_bad(self):
        reason = check_supplement(self.t, 1000, None, None, 1000, 1001)
        self.assertIsNotNone(reason)


def _csv_bytes(rows, header="ticket_id,gross_kg,tare_kg,declared_net_kg"):
    buf = io.StringIO()
    w = csv.writer(buf, lineterminator="\n")
    if header:
        w.writerow(header.split(","))
    for row in rows:
        w.writerow(row)
    return buf.getvalue().encode("utf-8")


class CsvParsingTests(unittest.TestCase):
    def test_header_and_rows(self):
        rows = parse_csv(_csv_bytes([("A", 1000, 500, 500),
                                     ("B", 2000, 1000, 900)]))
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0], ArchivedTicket("A", 1000, 500, 500))

    def test_chinese_header(self):
        rows = parse_csv(_csv_bytes([("A", 1000, 500, 500)],
                                    header="票号,毛重,皮重,申报净重"))
        self.assertEqual(rows[0].declared_net, 500)

    def test_no_header(self):
        rows = parse_csv(_csv_bytes([("A", 1000, 500, 500)], header=None))
        self.assertEqual(rows[0].ticket_id, "A")

    def test_utf8_bom(self):
        data = b"\xef\xbb\xbf" + _csv_bytes([("A", 1000, 500, 500)])
        self.assertEqual(len(parse_csv(data)), 1)

    def test_duplicate_ticket_id(self):
        with self.assertRaises(CsvImportError) as ctx:
            parse_csv(_csv_bytes([("A", 1000, 500, 500),
                                  ("A", 2000, 1000, 900)]))
        self.assertIn("重复", str(ctx.exception))

    def test_missing_column(self):
        with self.assertRaises(CsvImportError):
            parse_csv(_csv_bytes([("A", 1000, 500)],
                                 header="ticket_id,gross_kg,tare_kg"))

    def test_row_too_wide(self):
        with self.assertRaises(CsvImportError):
            parse_csv(_csv_bytes([("A", 1000, 500, 500, 1)]))

    def test_non_integer_weight(self):
        with self.assertRaises(CsvImportError):
            parse_csv(_csv_bytes([("A", "1000.5", 500, 500)]))

    def test_out_of_range_weight(self):
        with self.assertRaises(CsvImportError):
            parse_csv(_csv_bytes([("A", 100001, 500, 500)]))
        with self.assertRaises(CsvImportError):
            parse_csv(_csv_bytes([("A", -1, 500, 500)]))

    def test_empty_ids_and_files(self):
        with self.assertRaises(CsvImportError):
            parse_csv(_csv_bytes([("", 1000, 500, 500)]))
        with self.assertRaises(CsvImportError):
            parse_csv(b"")
        with self.assertRaises(CsvImportError):
            parse_csv("ticket_id,gross_kg,tare_kg,declared_net_kg\n"
                      .encode("utf-8"))

    def test_non_utf8(self):
        with self.assertRaises(CsvImportError):
            parse_csv("票号,毛重,皮重,净重\nA,1,2,3\n".encode("gbk"))

    def test_row_limit_boundary(self):
        ok_rows = [(f"T{i}", 1000, 500, 500) for i in range(1000)]
        self.assertEqual(len(parse_csv(_csv_bytes(ok_rows))), 1000)
        too_many = ok_rows + [("T1000", 1000, 500, 500)]
        with self.assertRaises(CsvImportError) as ctx:
            parse_csv(_csv_bytes(too_many))
        self.assertIn("1000", str(ctx.exception))

    def test_demo_csv_is_valid(self):
        rows = parse_csv(DEMO_CSV_TEXT.encode("utf-8"))
        self.assertEqual(len(rows), 6)
        self.assertEqual([r.ticket_id for r in rows],
                         [f"T-100{i}" for i in range(1, 7)])


class WebFlowTests(unittest.TestCase):
    def setUp(self):
        app.testing = True
        self.client = app.test_client()

    def _import(self, rows, step="1000", ruleset="v2"):
        return self.client.post(
            "/import",
            data={"step": step, "ruleset": ruleset,
                  "csv_file": (io.BytesIO(_csv_bytes(rows)), "tickets.csv")},
            content_type="multipart/form-data",
            follow_redirects=True,
        )

    def _demo(self, ruleset="v2"):
        return self.client.post("/demo", data={"ruleset": ruleset},
                                follow_redirects=True)

    def _status_of(self, ticket_id):
        resp = self.client.get("/workspace")
        self.assertEqual(resp.status_code, 200)
        body = resp.get_data(as_text=True)
        marker = f'id="ticket-{ticket_id}"'
        idx = body.index(marker)
        row = body[idx:body.index("</tr>", idx)]
        found = [status for status in
                 ("admitted", "rejected", "pending", "archive_error")
                 if f'badge-{status}"' in row]
        self.assertEqual(len(found), 1, f"票号 {ticket_id} 判定徽标有误: {found}")
        return found[0]

    def _download_ids(self):
        resp = self.client.get("/admitted.csv")
        self.assertEqual(resp.status_code, 200)
        rows = list(csv.reader(io.StringIO(resp.get_data(as_text=True))))
        self.assertEqual(rows[0], ["ticket_id"])
        return [r[0] for r in rows[1:]]

    def test_pages_render(self):
        self.assertEqual(self.client.get("/").status_code, 200)
        self.assertEqual(self.client.get("/healthz").status_code, 200)
        sample = self.client.get("/sample.csv")
        self.assertEqual(sample.status_code, 200)
        self.assertIn("text/csv", sample.headers["Content-Type"])

    def test_demo_shows_four_statuses(self):
        resp = self._demo("v2")
        body = resp.get_data(as_text=True)
        for label in ("准入仓", "退回", "待查纸单", "归档有误"):
            self.assertIn(label, body)
        self.assertEqual(self._status_of("T-1006"), "admitted")
        self.assertEqual(self._status_of("T-1001"), "pending")
        self.assertEqual(self._status_of("T-1002"), "rejected")
        self.assertEqual(self._status_of("T-1004"), "archive_error")

    def test_ruleset_fixed_at_import(self):
        self._demo("v1")
        body = self.client.get("/workspace").get_data(as_text=True)
        self.assertIn("旧口径 v1（宽松）", body)
        self.assertNotIn("新口径 v2（严格）", body)
        self.assertEqual(self._status_of("T-1001"), "admitted")

    def test_supplement_promotes_and_updates_download(self):
        self._demo("v2")
        self.assertEqual(self._download_ids(), ["T-1006"])

        resp = self.client.post(
            "/supplement",
            data={"ticket_id": "T-1001", "gross": "50000", "tare": "20000"},
            follow_redirects=True,
        )
        self.assertEqual(resp.status_code, 200)
        self.assertIn("补录已生效", resp.get_data(as_text=True))
        self.assertEqual(self._status_of("T-1001"), "admitted")
        self.assertEqual(self._download_ids(), ["T-1001", "T-1006"])

    def test_invalid_supplement_keeps_last_result(self):
        self._demo("v2")
        self.client.post("/supplement",
                         data={"ticket_id": "T-1001", "gross": "50000",
                               "tare": "20000"})
        # 归档毛重 50000 的档距 1000 还原带是 49500~50499；51000 会被舍入成 51000
        resp = self.client.post(
            "/supplement",
            data={"ticket_id": "T-1001", "gross": "51000", "tare": ""},
            follow_redirects=True,
        )
        body = resp.get_data(as_text=True)
        self.assertIn("补录已退回", body)
        self.assertEqual(self._status_of("T-1001"), "admitted")
        # 已生效的补录值仍然保留
        self.assertIn("补 50000", body)

    def test_supplement_conflict_with_previous_value(self):
        self._demo("v2")
        # T-1006：归档毛重/皮重 1000，带 500~1499
        self.client.post("/supplement",
                         data={"ticket_id": "T-1006", "gross": "500",
                               "tare": "500"})
        # 已补毛重 500，再补皮重 1499 会违反毛重 >= 皮重
        resp = self.client.post(
            "/supplement",
            data={"ticket_id": "T-1006", "gross": "500", "tare": "1499"},
            follow_redirects=True,
        )
        self.assertIn("补录已退回", resp.get_data(as_text=True))
        self.assertEqual(self._status_of("T-1006"), "admitted")
        self.assertEqual(self._download_ids(), ["T-1006"])

    def test_supplement_cannot_overwrite_previous_value(self):
        self._demo("v2")
        self.client.post("/supplement",
                         data={"ticket_id": "T-1001", "gross": "50000",
                               "tare": "20000"})
        # 50000 与 49999 都能还原归档 50000，但不得覆盖已补原值
        resp = self.client.post(
            "/supplement",
            data={"ticket_id": "T-1001", "gross": "49999", "tare": ""},
            follow_redirects=True,
        )
        body = resp.get_data(as_text=True)
        self.assertIn("与已补原值不一致", body)
        self.assertIn("补 50000", body)
        self.assertEqual(self._status_of("T-1001"), "admitted")

    def test_idempotent_resubmit(self):
        self._demo("v2")
        for _ in range(2):
            self.client.post("/supplement",
                             data={"ticket_id": "T-1001", "gross": "50000",
                                   "tare": "20000"})
        self.assertEqual(self._status_of("T-1001"), "admitted")
        self.assertEqual(self._download_ids(), ["T-1001", "T-1006"])

    def test_supplement_unknown_ticket_404(self):
        self._demo("v2")
        resp = self.client.post("/supplement",
                                data={"ticket_id": "NOPE", "gross": "1000"})
        self.assertEqual(resp.status_code, 404)

    def test_archive_error_ticket_cannot_be_supplemented_into_admission(self):
        self._demo("v2")
        resp = self.client.post(
            "/supplement",
            data={"ticket_id": "T-1004", "gross": "50000", "tare": "20000"},
            follow_redirects=True,
        )
        self.assertIn("补录已退回", resp.get_data(as_text=True))
        self.assertEqual(self._status_of("T-1004"), "archive_error")

    def test_import_rejects_bad_inputs(self):
        rows = [("A", 1000, 500, 500)]
        self.assertEqual(self._import(rows, step="25").status_code, 400)
        self.assertEqual(self._import(rows, ruleset="v9").status_code, 400)
        self.assertEqual(self._import([]).status_code, 400)
        self.assertEqual(
            self._import([("A", 1000, 500, 500), ("A", 1, 1, 1)]).status_code,
            400)

    def test_import_persists_and_redirects(self):
        resp = self._import([("A", 1000, 1000, 500)], ruleset="v1")
        self.assertEqual(resp.status_code, 200)
        self.assertIn("已导入 1 票", resp.get_data(as_text=True))
        self.assertEqual(self._status_of("A"), "admitted")
        self.assertEqual(self._download_ids(), ["A"])

    def test_download_without_workspace(self):
        self.assertEqual(self.client.get("/admitted.csv").status_code, 404)

    def test_reset(self):
        self._demo("v2")
        self.client.post("/reset")
        self.assertEqual(self.client.get("/admitted.csv").status_code, 404)
        self.assertEqual(self.client.get("/workspace").status_code, 302)

    def test_second_import_replaces_batch(self):
        self._import([("A", 1000, 1000, 500)])
        self._import([("B", 1000, 1000, 500)])
        self.assertEqual(self._download_ids(), ["B"])
        body = self.client.get("/workspace").get_data(as_text=True)
        self.assertIn('id="ticket-B"', body)
        self.assertNotIn('id="ticket-A"', body)


if __name__ == "__main__":
    unittest.main(verbosity=2)
