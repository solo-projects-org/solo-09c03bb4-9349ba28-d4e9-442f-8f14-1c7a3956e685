"""旧磅单入仓校验网页应用。

导入：上传至多 1000 行的 CSV（票号唯一 + 毛重 / 皮重 / 申报净重），
      填写档距（10 / 100 / 1000），选择现有两版规则中的一版。
判定：逐票枚举可还原归档读数、且满足固定重量限制的整数组合，代入所选规则，
      得到 准入仓 / 退回 / 待查纸单 / 归档有误。
补录：按票号补录纸单毛重 / 皮重。补录与判定一起生效；补录不合法则整次退回，
      保留上一次的补录值和判定。复核沿用导入时选定的规则版本。
下载：导出当前判定下全部“准入仓”票号的 CSV。
"""

from __future__ import annotations

import csv
import io
import os
import re
import threading
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone

from flask import (
    Flask,
    Response,
    abort,
    flash,
    redirect,
    render_template,
    request,
    session,
    url_for,
)

from .solver import (
    MAX_W,
    STATUS_ADMITTED,
    STATUS_ARCHIVE_ERROR,
    STATUS_LABELS,
    STATUS_PENDING,
    STATUS_REJECTED,
    STEPS,
    ArchivedTicket,
    Judgement,
    Rule,
    admitted_ticket_ids,
    check_supplement,
    judge,
)

APP_TITLE = "旧磅单入仓校验"

# ---------- 现有两版规则 ----------
RULESETS = {
    "v1": {
        "name": "旧口径 v1（宽松）",
        "description": "毛重 ≤ 60000，皮重 ≤ 30000，|申报净重−实际净重| ≤ 2000。",
        "rules": [
            Rule("V1R1", "interval", weight="gross", low=0, high=60000),
            Rule("V1R2", "interval", weight="tare", low=0, high=30000),
            Rule("V1R3", "diff", max_diff=2000),
        ],
    },
    "v2": {
        "name": "新口径 v2（严格）",
        "description": "毛重 ≤ 55000，实际净重 ≤ 40000，|申报净重−实际净重| ≤ 500。",
        "rules": [
            Rule("V2R1", "interval", weight="gross", low=0, high=55000),
            Rule("V2R2", "interval", weight="actual_net", low=0, high=40000),
            Rule("V2R3", "diff", max_diff=500),
        ],
    },
}
DEFAULT_RULESET = "v1"

MAX_ROWS = 1000
MAX_TICKET_ID_LEN = 64

# 演示批次：档距 1000 时四种判定都会出现。
DEMO_ROWS = [
    ("T-1001", 50000, 20000, 29500),
    ("T-1002", 42000, 10000, 20000),
    ("T-1003", 30000, 10000, 20000),
    ("T-1004", 50050, 20000, 29500),
    ("T-1005", 60000, 20000, 39000),
    ("T-1006", 1000, 1000, 500),
]
DEMO_CSV_TEXT = (
    "ticket_id,gross_kg,tare_kg,declared_net_kg\n"
    + "\n".join(",".join(str(v) for v in row) for row in DEMO_ROWS)
    + "\n"
)

CSV_HEADER_ALIASES = {
    "ticket_id": {"ticket_id", "ticket", "票号", "编号", "id"},
    "gross": {"gross", "gross_kg", "毛重", "毛重kg", "毛重(kg)"},
    "tare": {"tare", "tare_kg", "皮重", "皮重kg", "皮重(kg)"},
    "declared_net": {"declared_net", "declared_net_kg", "净重", "净重kg",
                     "净重(kg)", "申报净重", "申报净重kg", "申报净重(kg)"},
}

STATUS_ORDER = (STATUS_ADMITTED, STATUS_REJECTED, STATUS_PENDING,
                STATUS_ARCHIVE_ERROR)


class CsvImportError(ValueError):
    """CSV 整体不可导入（格式 / 行数 / 重复票号等）。"""


# ---------- 批次状态 ----------
@dataclass
class TicketEntry:
    ticket_id: str
    gross: int
    tare: int
    declared_net: int
    sup_gross: int | None = None
    sup_tare: int | None = None
    judgement: Judgement | None = None
    last_error: str | None = None
    last_action: str | None = None

    @property
    def archived(self) -> ArchivedTicket:
        return ArchivedTicket(self.ticket_id, self.gross, self.tare,
                              self.declared_net)

    @property
    def status(self) -> str:
        return self.judgement.status if self.judgement else ""

    @property
    def anchor(self) -> str:
        return re.sub(r"[^A-Za-z0-9_-]", "_", self.ticket_id)


@dataclass
class Workspace:
    ws_id: str
    step: int
    ruleset_key: str
    ruleset_name: str
    rules: list[Rule]
    entries: list[TicketEntry]
    created_at: str
    version: int = 1
    lock: threading.Lock = field(default_factory=threading.Lock, repr=False)

    def summary(self) -> dict[str, int]:
        counts = {s: 0 for s in STATUS_ORDER}
        for e in self.entries:
            counts[e.status] = counts.get(e.status, 0) + 1
        return counts

    @property
    def admitted(self) -> list[TicketEntry]:
        return [e for e in self.entries if e.status == STATUS_ADMITTED]


_STORE: dict[str, Workspace] = {}
_STORE_LOCK = threading.Lock()


def _now() -> str:
    return datetime.now(timezone.utc).astimezone().strftime("%Y-%m-%d %H:%M:%S")


def _put_workspace(ws: Workspace) -> None:
    with _STORE_LOCK:
        _STORE[ws.ws_id] = ws


def _get_workspace() -> Workspace | None:
    ws_id = session.get("ws_id")
    if not ws_id:
        return None
    with _STORE_LOCK:
        return _STORE.get(ws_id)


def _drop_workspace() -> None:
    ws_id = session.pop("ws_id", None)
    if ws_id:
        with _STORE_LOCK:
            _STORE.pop(ws_id, None)


def create_app() -> Flask:
    app = Flask(__name__)
    app.config.update(
        SECRET_KEY=os.environ.get("SECRET_KEY", "dev-only-change-me"),
        MAX_CONTENT_LENGTH=4 * 1024 * 1024,
    )
    _register_routes(app)
    return app




# ---------- CSV 解析 ----------
def _canonical_header(cell: str) -> str | None:
    key = (cell or "").strip().lower().replace(" ", "")
    for field_name, aliases in CSV_HEADER_ALIASES.items():
        if key in aliases:
            return field_name
    return None


_INT_RE = re.compile(r"^[+-]?\d+$")


def _parse_weight(raw: str, row_label: str, column_label: str) -> int:
    text = (raw or "").strip()
    if not _INT_RE.match(text):
        raise CsvImportError(
            f"{row_label}的{column_label}不是整数：{raw!r}。重量必须为整数千克。")
    value = int(text)
    if not (0 <= value <= MAX_W):
        raise CsvImportError(
            f"{row_label}的{column_label}为 {value}，超出固定限制 0~{MAX_W}。")
    return value


def parse_csv(raw_bytes: bytes) -> list[ArchivedTicket]:
    """解析上传 CSV；任何整体性问题都抛 CsvImportError。"""
    if not raw_bytes or not raw_bytes.strip():
        raise CsvImportError("上传的 CSV 为空。")
    try:
        text = raw_bytes.decode("utf-8-sig")
    except UnicodeDecodeError:
        raise CsvImportError("CSV 必须是 UTF-8 编码。")

    try:
        rows = list(csv.reader(io.StringIO(text)))
    except csv.Error as exc:
        raise CsvImportError(f"CSV 解析失败：{exc}")

    rows = [(idx, row) for idx, row in enumerate(rows, start=1)
            if any((cell or "").strip() for cell in row)]
    if not rows:
        raise CsvImportError("CSV 中没有数据行。")

    first_idx, first_row = rows[0]
    header_map = {_canonical_header(cell): pos
                  for pos, cell in enumerate(first_row)
                  if _canonical_header(cell)}
    if header_map:
        missing = [name for name in CSV_HEADER_ALIASES if name not in header_map]
        if missing:
            raise CsvImportError(
                "CSV 表头缺少列：" + "、".join(missing)
                + "。需要票号和三项重量（毛重 / 皮重 / 申报净重）。")
        if len(header_map) != len(first_row):
            raise CsvImportError("CSV 表头存在无法识别的列。")
        data_rows = rows[1:]
        positions = header_map
    else:
        data_rows = rows
        positions = {"ticket_id": 0, "gross": 1, "tare": 2, "declared_net": 3}
        for idx, row in data_rows:
            if len(row) != 4:
                raise CsvImportError(
                    f"第 {idx} 行有 {len(row)} 列，应为 4 列"
                    "（票号, 毛重, 皮重, 申报净重）。")

    if len(data_rows) > MAX_ROWS:
        raise CsvImportError(
            f"CSV 有 {len(data_rows)} 行数据，超过单次导入上限 {MAX_ROWS} 行。")
    if not data_rows:
        raise CsvImportError("CSV 中没有数据行。")

    tickets: list[ArchivedTicket] = []
    seen: dict[str, int] = {}
    for idx, row in data_rows:
        row_label = f"第 {idx} 行"
        width = max(positions.values()) + 1
        if len(row) < width:
            raise CsvImportError(
                f"{row_label}只有 {len(row)} 列，缺少票号或重量列。")
        if len(row) != len(first_row):
            raise CsvImportError(
                f"{row_label}有 {len(row)} 列，与表头 {len(first_row)} 列不一致。")

        ticket_id = (row[positions["ticket_id"]] or "").strip()
        if not ticket_id:
            raise CsvImportError(f"{row_label}的票号为空。")
        if len(ticket_id) > MAX_TICKET_ID_LEN:
            raise CsvImportError(
                f"{row_label}的票号超过 {MAX_TICKET_ID_LEN} 个字符。")
        if any(ord(ch) < 32 for ch in ticket_id):
            raise CsvImportError(f"{row_label}的票号含有控制字符。")
        if ticket_id in seen:
            raise CsvImportError(
                f"票号 {ticket_id!r} 重复（第 {seen[ticket_id]} 行与"
                f"第 {idx} 行）。票号必须唯一。")
        seen[ticket_id] = idx

        gross = _parse_weight(row[positions["gross"]], row_label, "毛重")
        tare = _parse_weight(row[positions["tare"]], row_label, "皮重")
        declared = _parse_weight(row[positions["declared_net"]], row_label,
                                 "申报净重")
        tickets.append(ArchivedTicket(ticket_id, gross, tare, declared))
    return tickets


# ---------- 批次构建 / 复核 ----------
def _build_workspace(step: int, ruleset_key: str,
                     tickets: list[ArchivedTicket]) -> Workspace:
    ruleset = RULESETS[ruleset_key]
    entries: list[TicketEntry] = []
    for ticket in tickets:
        entry = TicketEntry(ticket.ticket_id, ticket.gross, ticket.tare,
                            ticket.declared_net)
        entry.judgement = judge(ticket, step, ruleset["rules"])
        entries.append(entry)
    return Workspace(
        ws_id=uuid.uuid4().hex,
        step=step,
        ruleset_key=ruleset_key,
        ruleset_name=ruleset["name"],
        rules=list(ruleset["rules"]),
        entries=entries,
        created_at=_now(),
    )


def _rejudge(ws: Workspace, entry: TicketEntry) -> None:
    entry.judgement = judge(entry.archived, ws.step, ws.rules,
                            entry.sup_gross, entry.sup_tare)
    ws.version += 1


def _parse_step(raw: str) -> int | None:
    try:
        value = int((raw or "").strip())
    except ValueError:
        return None
    return value if value in STEPS else None


def _render_index(errors: list[str] | None = None, status: int = 200):
    return render_template(
        "index.html",
        title=APP_TITLE,
        rulesets=RULESETS,
        steps=STEPS,
        max_rows=MAX_ROWS,
        default_ruleset=DEFAULT_RULESET,
        demo_ruleset="v2",
        errors=errors or [],
    ), status


def _register_routes(flask_app: Flask) -> None:

    @flask_app.get("/healthz")
    def healthz():
        return Response("ok", mimetype="text/plain")

    @flask_app.get("/")
    def index():
        ws = _get_workspace()
        if ws is not None:
            return redirect(url_for("workspace"))
        return _render_index()

    @flask_app.post("/import")
    def import_csv():
        step = _parse_step(request.form.get("step", ""))
        ruleset_key = request.form.get("ruleset", "")
        if step is None:
            return _render_index([f"档距必须是 {STEPS} 之一。"], 400)
        if ruleset_key not in RULESETS:
            return _render_index(["请选择现有两版规则中的一版。"], 400)
        upload = request.files.get("csv_file")
        if upload is None or not upload.filename:
            return _render_index(["请选择要上传的 CSV 文件。"], 400)
        try:
            tickets = parse_csv(upload.read())
        except CsvImportError as exc:
            return _render_index([str(exc)], 400)

        _drop_workspace()
        ws = _build_workspace(step, ruleset_key, tickets)
        _put_workspace(ws)
        session["ws_id"] = ws.ws_id
        flash(f"已导入 {len(tickets)} 票，档距 {step} 千克，"
              f"规则版本：{ws.ruleset_name}。", "success")
        return redirect(url_for("workspace"))

    @flask_app.post("/demo")
    def load_demo():
        ruleset_key = request.form.get("ruleset", DEFAULT_RULESET)
        if ruleset_key not in RULESETS:
            return _render_index(["请选择现有两版规则中的一版。"], 400)
        tickets = [ArchivedTicket(*row) for row in DEMO_ROWS]
        _drop_workspace()
        ws = _build_workspace(1000, ruleset_key, tickets)
        _put_workspace(ws)
        session["ws_id"] = ws.ws_id
        flash(f"已载入演示批次（6 票，档距 1000 千克，规则版本："
              f"{ws.ruleset_name}）。", "success")
        return redirect(url_for("workspace"))

    @flask_app.get("/sample.csv")
    def sample_csv():
        return Response(
            DEMO_CSV_TEXT,
            mimetype="text/csv",
            headers={"Content-Disposition":
                     'attachment; filename="weighbridge_demo.csv"'},
        )

    @flask_app.get("/workspace")
    def workspace():
        ws = _get_workspace()
        if ws is None:
            return redirect(url_for("index"))
        return render_template(
            "workspace.html",
            title=APP_TITLE,
            ws=ws,
            summary=ws.summary(),
            status_order=STATUS_ORDER,
            status_labels=STATUS_LABELS,
            admitted_count=len(ws.admitted),
        )

    @flask_app.post("/supplement")
    def supplement():
        ws = _get_workspace()
        if ws is None:
            return redirect(url_for("index"))
        ticket_id = (request.form.get("ticket_id") or "").strip()
        entry = next((e for e in ws.entries if e.ticket_id == ticket_id), None)
        if entry is None:
            abort(404)

        with ws.lock:
            raw_gross = (request.form.get("gross") or "").strip()
            raw_tare = (request.form.get("tare") or "").strip()
            new_gross, gross_error = _parse_supplement_value(raw_gross, "毛重")
            new_tare, tare_error = _parse_supplement_value(raw_tare, "皮重")
            if gross_error or tare_error:
                # 整次补录退回，补录值与判定都保持上一次结果
                entry.last_error = gross_error or tare_error
                entry.last_action = None
                return redirect(url_for("workspace") + f"#ticket-{entry.anchor}")

            reason = check_supplement(
                entry.archived, ws.step, entry.sup_gross, entry.sup_tare,
                new_gross, new_tare,
            )
            if reason is not None:
                entry.last_error = reason
                entry.last_action = None
                return redirect(url_for("workspace") + f"#ticket-{entry.anchor}")

            if new_gross is not None:
                entry.sup_gross = new_gross
            if new_tare is not None:
                entry.sup_tare = new_tare
            entry.last_error = None
            entry.last_action = "补录已生效，判定已按导入时选定的规则版本重新计算。"
            _rejudge(ws, entry)
        flash(f"票号 {entry.ticket_id} 的补录已生效。", "success")
        return redirect(url_for("workspace") + f"#ticket-{entry.anchor}")

    @flask_app.get("/admitted.csv")
    def download_admitted():
        ws = _get_workspace()
        if ws is None:
            return Response("没有可下载的导入批次。", status=404,
                            mimetype="text/plain")
        with ws.lock:
            ids = admitted_ticket_ids([(e.archived, e.judgement)
                                       for e in ws.entries])
            version = ws.version
        buf = io.StringIO()
        writer = csv.writer(buf, lineterminator="\n")
        writer.writerow(["ticket_id"])
        for ticket_id in ids:
            writer.writerow([ticket_id])
        filename = f"admitted_tickets_{ws.ws_id[:8]}.csv"
        return Response(
            buf.getvalue(),
            mimetype="text/csv",
            headers={
                "Content-Disposition": f'attachment; filename="{filename}"',
                "Cache-Control": "no-store",
                "X-Result-Version": str(version),
            },
        )

    @flask_app.post("/reset")
    def reset():
        _drop_workspace()
        flash("已结束当前批次，可以导入新的一批磅单。", "success")
        return redirect(url_for("index"))


def _parse_supplement_value(raw: str, label: str) -> tuple[int | None, str | None]:
    """空串表示该侧不改；否则返回 (整数, None) 或 (None, 错误信息)。"""
    if raw == "":
        return None, None
    if not _INT_RE.match(raw):
        return None, (f"补录{label}必须是整数千克，收到：{raw!r}。"
                      f"本次补录已退回。")
    value = int(raw)
    if not (0 <= value <= MAX_W):
        return None, (f"补录{label}为 {value}，超出固定限制 0~{MAX_W}。"
                      f"本次补录已退回。")
    return value, None


def _anchor(entry: TicketEntry) -> str:
    return entry.anchor


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=8000)


app = create_app()
