#!/usr/bin/env python3
"""
weekly_reconcile_mail.py - weekly dashboard e-mail: cells ACTIVE in the vendor dump but NOT on the web.
The mail is a compact dashboard only (numbers, progress, 8-week trend, breakdowns) with a button to the
"Đối soát Cell" page; it carries NO cell list and NO attachment. It does not recompute anything: it reads the
result the daily job already stored (cell_reconcile_runs / cell_reconcile_items, direction 'missing_in_web',
LATEST SUCCESSFUL run per tech), so it always matches the dashboard.

    python weekly_reconcile_mail.py                  # build + send
    python weekly_reconcile_mail.py --dry-run        # write ./mail_preview/preview.html, send nothing
    python weekly_reconcile_mail.py --to me@x.vn     # override recipients (testing)
    python weekly_reconcile_mail.py --skip-if-empty  # stay silent when nothing is missing
    python weekly_reconcile_mail.py --smtp-debug     # print the SMTP conversation

Cron (Monday 08:00, after the daily reconcile job has finished):
    0 8 * * 1  cd /opt/sitelink/backend && ./venv/bin/python weekly_reconcile_mail.py --skip-if-empty >> /var/log/sitelink_weekly_mail.log 2>&1

Environment (all optional - defaults below):
    DATABASE_URL, SMTP_SERVER, SMTP_PORT, SENDER_EMAIL, SMTP_USER, SMTP_PASSWORD, MAIL_TO, MAIL_CC,
    SITELINK_WEB_URL, SITELINK_RECONCILE_PATH, MAIL_WIDTH (default "100%"; e.g. "900" or "900px" for a fixed width)
Config file: weekly_reconcile_mail.env next to this script (KEY=VALUE, chmod 600) is read automatically.
Exit code: 0 = sent / skipped on purpose, 1 = failed (so cron / monitoring can notice).
"""
from __future__ import annotations

import argparse
import logging
import os
import smtplib
import sys
import time
from collections import Counter, defaultdict
from datetime import date, datetime, timedelta, timezone
from email.message import EmailMessage
from email.utils import formataddr
from html import escape as e
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import psycopg2
import psycopg2.extras

log = logging.getLogger("weekly_reconcile_mail")


def _load_env_file(path: Path) -> None:
    """Load KEY=VALUE lines (quotes optional, '#' inside a value is kept) without overriding real env vars."""
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return
    for raw in lines:
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, val = (x.strip() for x in line.split("=", 1))
        if len(val) >= 2 and val[0] == val[-1] and val[0] in "'\"":
            val = val[1:-1]
        os.environ.setdefault(key, val)


_load_env_file(Path(os.environ.get("WEEKLY_MAIL_ENV") or Path(__file__).with_name("weekly_reconcile_mail.env")))

# ── configuration ────────────────────────────────────────────────────────────
DATABASE_URL = os.environ.get("DATABASE_URL", "postgresql://sitelink:sitelink_pass@localhost:5432/sitelink_db")
SMTP_SERVER = os.environ.get("SMTP_SERVER", "10.3.7.94")
SMTP_PORT = int(os.environ.get("SMTP_PORT", "25"))
SENDER_EMAIL = os.environ.get("SENDER_EMAIL", "vhkt.vt.tt1@mobifone.vn")
SENDER_PASSWORD = os.environ.get("SMTP_PASSWORD", "Vhkt##vt@@")
SMTP_USER = os.environ.get("SMTP_USER", SENDER_EMAIL)
SENDER_NAME = "SiteLink"


def _emails(env: str, default: str) -> List[str]:
    return [x.strip() for x in os.environ.get(env, default).split(",") if x.strip()]


TO_EMAILS = _emails("MAIL_TO", "tuh.vt.tt1@mobifone.vn")
CC_EMAILS = _emails("MAIL_CC", "thuy.cao@mobifone.vn")      # duplicates of TO are dropped automatically
WEB_URL = os.environ.get("SITELINK_WEB_URL", "http://10.30.24.169:8081/sitelink/")
RECONCILE_PATH = os.environ.get("SITELINK_RECONCILE_PATH", "reconcile")

# Width of the report inside the mail body: "100%" = fill the whole body (default), or e.g. "900" / "900px".
_w = os.environ.get("MAIL_WIDTH", "100%").strip().lower().replace("px", "") or "100%"
MAIL_WIDTH_ATTR = _w                                    # for the HTML width="" attribute
MAIL_WIDTH_CSS = _w if _w.endswith("%") else _w + "px"  # for style="width:"

TECHS = ("3g", "4g", "5g")
STALE_HOURS = 36        # same threshold as the dashboard banner
WINDOW_DAYS = 7         # "this week"
NEW_DAYS = 7            # age bucket: new
OLD_DAYS = 30           # age bucket: long standing
TREND_WEEKS = 8         # points in the trend chart (one per week)
TOP_PROVINCES = 10
TOP_VENDORS = 8
TECH_COLOR = {"3g": "#1677ff", "4g": "#52c41a", "5g": "#722ed1"}
NAVY, RED, GREEN, AMBER, GREY = "#1f4e79", "#cf1322", "#389e0d", "#d48806", "#8c8c8c"

# ── data access (read-only) ──────────────────────────────────────────────────
RUN_SQL = """SELECT id, run_date, finished_at, dump_active, web_total, missing_in_web
             FROM cell_reconcile_runs WHERE tech = %s AND status = 'ok' ORDER BY id DESC LIMIT 1"""
LAST_SQL = "SELECT status, error, started_at FROM cell_reconcile_runs WHERE tech = %s ORDER BY id DESC LIMIT 1"
HIST_SQL = """SELECT run_date, missing_in_web, new_missing_in_web AS new, resolved_missing_in_web AS resolved
              FROM cell_reconcile_runs WHERE tech = %s AND status = 'ok' AND run_date >= %s ORDER BY id"""
AGE_SQL = """SELECT COUNT(*) FILTER (WHERE first_seen IS NULL OR first_seen > %(d7)s) AS young,
                    COUNT(*) FILTER (WHERE first_seen <= %(d7)s AND first_seen > %(d30)s) AS mid,
                    COUNT(*) FILTER (WHERE first_seen <= %(d30)s) AS old
             FROM cell_reconcile_items WHERE run_id = %(r)s AND direction = 'missing_in_web'"""
GROUP_SQL = """SELECT COALESCE(NULLIF(TRIM({col}), ''), %(unk)s) AS k, COUNT(*) AS n
               FROM cell_reconcile_items WHERE run_id = %(r)s AND direction = 'missing_in_web' GROUP BY 1"""


def load_tech(cur, tech: str) -> Dict[str, Any]:
    out: Dict[str, Any] = {"run": None, "last_error": None, "new": 0, "resolved": 0, "baseline": None,
                           "history": [], "ages": (0, 0, 0), "provinces": {}, "vendors": {}}
    cur.execute(RUN_SQL, (tech,))
    run = cur.fetchone()
    cur.execute(LAST_SQL, (tech,))
    last = cur.fetchone()
    if last and last["status"] != "ok":
        out["last_error"] = last
    if not run:
        return out
    out["run"] = run
    rd = date.fromisoformat(run["run_date"])
    cutoff = (rd - timedelta(days=WINDOW_DAYS)).isoformat()
    cur.execute(HIST_SQL, (tech, (rd - timedelta(days=TREND_WEEKS * 7 + 7)).isoformat()))
    rows = cur.fetchall()
    out["history"] = [(r["run_date"], int(r["missing_in_web"] or 0)) for r in rows]
    out["new"] = sum(int(r["new"] or 0) for r in rows if r["run_date"] > cutoff)
    out["resolved"] = sum(int(r["resolved"] or 0) for r in rows if r["run_date"] > cutoff)
    base = [int(r["missing_in_web"] or 0) for r in rows if r["run_date"] <= cutoff]
    out["baseline"] = base[-1] if base else None
    cur.execute(AGE_SQL, {"r": run["id"], "d7": (rd - timedelta(days=NEW_DAYS)).isoformat(),
                          "d30": (rd - timedelta(days=OLD_DAYS)).isoformat()})
    a = cur.fetchone()
    out["ages"] = (int(a["young"]), int(a["mid"]), int(a["old"]))
    for key, col, unk in (("provinces", "tinh", "(Chưa xác định)"), ("vendors", "vendor", "(Không rõ)")):
        cur.execute(GROUP_SQL.format(col=col), {"r": run["id"], "unk": unk})
        out[key] = {r["k"]: int(r["n"]) for r in cur.fetchall()}
    return out


def load_all() -> Dict[str, Dict[str, Any]]:
    conn = psycopg2.connect(DATABASE_URL, connect_timeout=10)
    try:
        conn.set_session(readonly=True, autocommit=True)
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            return {t: load_tech(cur, t) for t in TECHS}
    finally:
        conn.close()


# ── aggregation (pure functions - easy to test) ──────────────────────────────
def build_trend(data: Dict[str, Dict[str, Any]], anchor: date) -> List[tuple]:
    """One point per week ending at `anchor`: total missing_in_web of all techs as of that day."""
    live = [t for t in TECHS if data[t]["run"]]
    points = []
    for k in range(TREND_WEEKS - 1, -1, -1):
        day = anchor - timedelta(days=7 * k)
        total, ok = 0, True
        for t in live:
            val = None
            for rd, n in data[t]["history"]:
                if rd <= day.isoformat():
                    val = n
            if val is None:
                ok = False
                break
            total += val
        if ok:
            points.append((day, total))
    return points


def summarise(data: Dict[str, Dict[str, Any]], now: datetime) -> Dict[str, Any]:
    techs: Dict[str, Optional[Dict[str, Any]]] = {}
    prov: Dict[str, Counter] = defaultdict(Counter)
    vend: Dict[str, Counter] = defaultdict(Counter)
    alerts: List[str] = []
    finished: List[datetime] = []
    for t in TECHS:
        d, run = data[t], data[t]["run"]
        if d["last_error"]:
            alerts.append("Lần đối soát gần nhất của %s bị lỗi – số liệu bên dưới là của lần chạy thành công trước đó." % t.upper())
        if not run:
            alerts.append("Chưa có dữ liệu đối soát cho %s." % t.upper())
            techs[t] = None
            continue
        if run["finished_at"]:
            finished.append(run["finished_at"])
        total, active = int(run["missing_in_web"] or 0), int(run["dump_active"] or 0)
        techs[t] = {
            "total": total, "active": active, "new": d["new"], "resolved": d["resolved"],
            "delta": (total - d["baseline"]) if d["baseline"] is not None else None,
            "coverage": (active - total) / active * 100 if active > 0 else None,
            "run_date": run["run_date"],
        }
        for k, n in d["provinces"].items():
            prov[k][t] += n
        for k, n in d["vendors"].items():
            vend[k][t] += n
    live = [v for v in techs.values() if v]
    if finished:
        oldest = min(finished)
        if oldest.tzinfo is None:
            oldest = oldest.replace(tzinfo=timezone.utc)
        if now.astimezone(timezone.utc) - oldest > timedelta(hours=STALE_HOURS):
            alerts.append("Dữ liệu đối soát đã cũ hơn %d giờ (cập nhật lần cuối: %s). Kiểm tra job chạy hằng ngày."
                          % (STALE_HOURS, oldest.astimezone().strftime("%d/%m/%Y %H:%M")))

    def rank(counters, top):
        rows = [(k, {t: c.get(t, 0) for t in TECHS}, sum(c.values())) for k, c in counters.items()]
        return sorted(rows, key=lambda r: (-r[2], r[0]))[:top]

    deltas = [v["delta"] for v in live]
    active_sum = sum(v["active"] for v in live)
    total = sum(v["total"] for v in live)
    run_date = max((v["run_date"] for v in live), default=None)
    ages = [sum(data[t]["ages"][i] for t in TECHS if data[t]["run"]) for i in range(3)]
    return {
        "techs": techs, "has_data": bool(live), "alerts": alerts, "total": total,
        "new": sum(v["new"] for v in live), "resolved": sum(v["resolved"] for v in live),
        "delta": sum(deltas) if live and all(x is not None for x in deltas) else None,
        "coverage": (active_sum - total) / active_sum * 100 if active_sum > 0 else None,
        "run_date": run_date, "ages": ages,
        "provinces": rank(prov, TOP_PROVINCES), "n_provinces": len(prov), "vendors": rank(vend, TOP_VENDORS),
        "trend": build_trend(data, date.fromisoformat(run_date)) if run_date else [],
    }


# ── formatting helpers ───────────────────────────────────────────────────────
def fnum(n: Any) -> str:
    return "{:,}".format(int(n or 0)).replace(",", ".")


def fdelta(n: Optional[int]) -> str:
    if n is None:
        return "–"
    return "+" + fnum(n) if n > 0 else ("−" + fnum(-n) if n < 0 else "0")


def fpct(x: Optional[float]) -> str:
    return "–" if x is None else ("%.1f%%" % x).replace(".", ",")


def dcolor(n: Optional[int]) -> str:      # more missing cells = worse
    return GREY if not n else (RED if n > 0 else GREEN)


def cov_color(x: Optional[float]) -> str:  # thresholds of the dashboard
    return GREY if x is None else (GREEN if x >= 99 else AMBER if x >= 95 else RED)


def fdate(iso: Optional[str]) -> str:
    try:
        return date.fromisoformat(iso).strftime("%d/%m/%Y")
    except Exception:
        return iso or "–"


def link() -> str:
    """Direct link to the 'Đối soát Cell' page."""
    return WEB_URL.rstrip("/") + "/" + RECONCILE_PATH.strip("/") if RECONCILE_PATH else WEB_URL


def web_root() -> str:
    """Link to the SiteLink web (e.g. http://10.30.24.169:8081/sitelink) - highlighted in the intro."""
    return WEB_URL.rstrip("/")


def week_range(S: Dict[str, Any], now: datetime) -> Tuple[date, date]:
    """The 7-day window the report covers, ending at the reconcile date (or today when there is no data)."""
    end = date.fromisoformat(S["run_date"]) if S.get("run_date") else now.date()
    return end - timedelta(days=WINDOW_DAYS - 1), end


def week_label(S: Dict[str, Any], now: datetime) -> str:
    start, end = week_range(S, now)
    return f"{start.strftime('%d/%m/%Y')} – {end.strftime('%d/%m/%Y')}"


def make_subject(S: Dict[str, Any], now: datetime) -> str:
    subject = ("[SiteLink][CẢNH BÁO DỮ LIỆU]Báo cáo tuần số cell active trong dump chưa nhập lên web tuần "
               + week_label(S, now))
    if not S["has_data"]:
        subject += " (chưa có dữ liệu đối soát)"
    return subject


# ── HTML building blocks (tables + inline CSS: renders in Outlook, Gmail, mobile) ──
FONT = "font-family:'Segoe UI',Roboto,Arial,Helvetica,sans-serif;"
SP = '<div style="height:{h}px;line-height:{h}px;font-size:1px;">&nbsp;</div>'


def _pill(t: str) -> str:
    return (f'<span style="background:{TECH_COLOR[t]};color:#ffffff;padding:2px 9px;border-radius:3px;'
            f'font-size:12px;font-weight:700;letter-spacing:.5px;">{t.upper()}</span>')


def _seg_bar(segs: List[tuple], scale: float, height: int = 10) -> str:
    """Horizontal bar made of coloured segments; `scale` is the count that fills 100 % of the width."""
    scale = scale or 1
    cells, used = "", 0.0
    for count, color in segs:
        if count <= 0:
            continue
        w = min(100.0 - used, count / scale * 100)
        used += w
        cells += (f'<td width="{w:.1f}%" bgcolor="{color}" height="{height}" '
                  f'style="font-size:1px;line-height:{height}px;">&nbsp;</td>')
    if used < 99.95:
        cells += f'<td width="{100 - used:.1f}%" bgcolor="#eef1f5" style="font-size:1px;line-height:{height}px;">&nbsp;</td>'
    return f'<table role="presentation" width="100%" cellpadding="0" cellspacing="0"><tr>{cells}</tr></table>'


def _cells(blocks: List[str], gap: int = 8) -> str:
    """Put equal-width blocks side by side."""
    n, w = len(blocks), 100.0 / len(blocks)
    tds = ""
    for i, b in enumerate(blocks):
        pad = "0 %dpx 0 %dpx" % (0 if i == n - 1 else gap // 2, 0 if i == 0 else gap // 2)
        tds += f'<td width="{w:.1f}%" valign="top" style="padding:{pad};">{b}</td>'
    return f'<table role="presentation" width="100%" cellpadding="0" cellspacing="0"><tr>{tds}</tr></table>'


def _kpi(label: str, value: str, color: str, bg: str, sub: str, extra: str = "") -> str:
    return (f'<table role="presentation" width="100%" cellpadding="0" cellspacing="0" '
            f'style="background:{bg};border-left:4px solid {color};"><tr><td style="padding:12px 14px;{FONT}">'
            f'<div style="font-size:12px;color:#595959;">{e(label)}</div>'
            f'<div style="font-size:28px;font-weight:700;color:{color};line-height:1.2;">{e(value)}</div>'
            f'<div style="font-size:11px;color:{GREY};">{sub}</div>{extra}</td></tr></table>')


def _tech_card(t: str, v: Optional[Dict[str, Any]]) -> str:
    if not v:
        inner = f'<div style="font-size:12px;color:{GREY};">Chưa có dữ liệu</div>'
    else:
        d = v["delta"]
        dtxt = "chưa có dữ liệu tuần trước" if d is None else f"{fdelta(d)} so với tuần trước"
        inner = (f'<div style="font-size:30px;font-weight:700;color:{RED};line-height:1.15;">{fnum(v["total"])}</div>'
                 f'<div style="font-size:12px;color:#595959;">cell chưa có trên web</div>'
                 f'<div style="font-size:12px;margin-top:10px;"><span style="color:{AMBER};">▲ {fnum(v["new"])} mới</span>'
                 f'&nbsp;&nbsp;·&nbsp;&nbsp;<span style="color:{GREEN};">▼ {fnum(v["resolved"])} đã xử lý</span></div>'
                 f'<div style="font-size:12px;margin-top:2px;color:{dcolor(d)};">{dtxt}</div>'
                 f'<div style="font-size:11px;color:#595959;margin:12px 0 4px 0;">Độ phủ web / dump: '
                 f'<b style="color:{cov_color(v["coverage"])};">{fpct(v["coverage"])}</b></div>'
                 + _seg_bar([(v["coverage"] or 0, cov_color(v["coverage"]))], 100, 6))
    return (f'<table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="border:1px solid #e6eaee;'
            f'border-top:3px solid {TECH_COLOR[t]};"><tr><td style="padding:12px 14px;{FONT}">{_pill(t)}'
            f'{SP.format(h=8)}{inner}</td></tr></table>')


def _section(title: str, sub: str, body: str) -> str:
    sub_html = f'<div style="{FONT}font-size:12px;color:{GREY};margin-top:2px;">{e(sub)}</div>' if sub else ""
    return (f'<tr><td style="padding:26px 28px 0 28px;"><div style="{FONT}font-size:15px;font-weight:700;color:{NAVY};">'
            f'{e(title)}</div>{sub_html}{SP.format(h=10)}{body}</td></tr>')


def _legend(items: List[tuple]) -> str:
    chips = "".join(f'<td style="padding-right:16px;{FONT}font-size:12px;color:#595959;">'
                    f'<span style="display:inline-block;width:10px;height:10px;background:{c};">&nbsp;</span> {e(lbl)}</td>'
                    for lbl, c in items)
    return f'<table role="presentation" cellpadding="0" cellspacing="0" style="margin-top:8px;"><tr>{chips}</tr></table>'


def _trend_chart(points: List[tuple]) -> str:
    mx = max(v for _d, v in points) or 1
    height, cols = 96, ""
    for i, (day, v) in enumerate(points):
        last = i == len(points) - 1
        h = max(3, round(v / mx * height))
        color = RED if last else "#f2b1b6"
        cols += (f'<td width="{100.0 / len(points):.1f}%" align="center" valign="bottom" style="padding:0 5px;{FONT}">'
                 f'<div style="font-size:11px;font-weight:{700 if last else 500};color:{"#262626" if last else "#595959"};'
                 f'padding-bottom:3px;">{fnum(v)}</div>'
                 f'<table role="presentation" width="100%" cellpadding="0" cellspacing="0"><tr>'
                 f'<td height="{h}" bgcolor="{color}" style="font-size:1px;line-height:1px;">&nbsp;</td></tr></table>'
                 f'<div style="font-size:11px;color:{GREY};padding-top:4px;">{day.strftime("%d/%m")}</div></td>')
    return f'<table role="presentation" width="100%" cellpadding="0" cellspacing="0"><tr>{cols}</tr></table>'


def _ranked_bars(rows: List[tuple]) -> str:
    mx = max((r[2] for r in rows), default=1) or 1
    out = ""
    for name, c, tot in rows:
        segs = [(c[t], TECH_COLOR[t]) for t in TECHS]
        out += (f'<tr><td width="150" style="{FONT}font-size:13px;color:#262626;padding:5px 10px 5px 0;'
                f'white-space:nowrap;">{e(name)}</td>'
                f'<td style="padding:5px 0;">{_seg_bar(segs, mx, 12)}</td>'
                f'<td width="60" align="right" style="{FONT}font-size:13px;font-weight:700;color:#262626;'
                f'padding:5px 0 5px 10px;">{fnum(tot)}</td></tr>')
    return f'<table role="presentation" width="100%" cellpadding="0" cellspacing="0">{out}</table>'


def _narrative(S: Dict[str, Any]) -> str:
    if S["total"] == 0:
        return f'<b style="color:{GREEN};">✔ Tất cả cell active trong dump đã có trên web.</b>'
    s = (f'Trong {WINDOW_DAYS} ngày qua có <b>{fnum(S["new"])}</b> cell mới phát sinh và '
         f'<b>{fnum(S["resolved"])}</b> cell đã được xử lý')
    d = S["delta"]
    if d is None:
        return s + "."
    if d < 0:
        return s + f', tổng số cell chưa nhập <b style="color:{GREEN};">giảm {fnum(-d)}</b> so với tuần trước.'
    if d > 0:
        return s + f', tổng số cell chưa nhập <b style="color:{RED};">tăng {fnum(d)}</b> so với tuần trước.'
    return s + ", tổng số cell chưa nhập không đổi so với tuần trước."


def _intro(S: Dict[str, Any], now: datetime) -> str:
    """Greeting + short description of the report, with the (highlighted) link to the SiteLink web."""
    url = web_root()
    url_html = (f'<a href="{e(url)}" style="color:#0050b3;font-weight:700;text-decoration:underline;'
                f'background:#fff1b8;padding:1px 6px;border-radius:3px;">{e(url)}</a>')
    return (f'<tr><td style="padding:24px 28px 0 28px;{FONT}font-size:14px;line-height:1.65;color:#262626;">'
            f'<p style="margin:0 0 10px 0;"><b>Kính gửi các anh chị,</b></p>'
            f'<p style="margin:0 0 10px 0;">Hệ thống trân trọng gửi báo cáo tuần <b>{e(week_label(S, now))}</b> về các cell '
            f'<b>đang active trong dữ liệu dump của vendor nhưng chưa được nhập lên web</b>. '
            f'Báo cáo gồm số liệu tổng hợp, mức độ xử lý so với tuần trước, tiến độ {TREND_WEEKS} tuần gần nhất '
            f'và phân bổ theo công nghệ, tỉnh, vendor.</p>'
            f'<p style="margin:0 0 10px 0;">Đề nghị các anh chị truy cập hệ thống SiteLink tại {url_html} '
            f'(mục <b>Đối soát Cell</b>) để xem danh sách cell chi tiết, lọc, xuất Excel và bổ sung các cell còn thiếu.</p>'
            f'<p style="margin:0;">Trân trọng.</p></td></tr>')


def render(S: Dict[str, Any], now: datetime) -> Dict[str, str]:
    today = now.strftime("%d/%m/%Y")
    T = S["techs"]
    rows: List[str] = [_intro(S, now)]
    for msg in S["alerts"]:
        rows.append(f'<tr><td style="padding:14px 28px 0 28px;"><table role="presentation" width="100%" cellpadding="0" '
                    f'cellspacing="0"><tr><td style="background:#fffbe6;border:1px solid #ffe58f;padding:9px 12px;{FONT}'
                    f'font-size:13px;color:#614700;">⚠ {e(msg)}</td></tr></table></td></tr>')
    if S["has_data"]:
        rows.append(f'<tr><td style="padding:20px 28px 0 28px;"><table role="presentation" width="100%" cellpadding="0" '
                    f'cellspacing="0"><tr><td style="background:#f3f7fb;border-left:4px solid {NAVY};padding:12px 16px;{FONT}'
                    f'font-size:14px;line-height:1.55;color:#262626;">{_narrative(S)}</td></tr></table></td></tr>')
        cov = S["coverage"]
        kpis = [
            _kpi("Chưa có trên web", fnum(S["total"]), RED, "#fff1f0",
                 "cell active trong dump" + (f' · <span style="color:{dcolor(S["delta"])};">{fdelta(S["delta"])} / tuần</span>'
                                             if S["delta"] is not None else "")),
            _kpi("Mới phát sinh", fnum(S["new"]), AMBER, "#fff7e6", f"trong {WINDOW_DAYS} ngày qua"),
            _kpi("Đã xử lý", fnum(S["resolved"]), GREEN, "#f6ffed", f"trong {WINDOW_DAYS} ngày qua"),
            _kpi("Độ phủ web / dump", fpct(cov), cov_color(cov), "#fafafa", "cell active đã có trên web",
                 SP.format(h=6) + _seg_bar([(cov or 0, cov_color(cov))], 100, 6)),
        ]
        rows.append(f'<tr><td style="padding:16px 28px 0 28px;">{_cells(kpis)}</td></tr>')
        rows.append(_section("Theo công nghệ", "", _cells([_tech_card(t, T[t]) for t in TECHS], gap=10)))
        if len(S["trend"]) >= 2:
            rows.append(_section(f"Tiến độ {len(S['trend'])} tuần gần nhất", "Tổng cell active trong dump chưa có trên web (3G + 4G + 5G)",
                                 _trend_chart(S["trend"])))
        if S["total"] > 0:
            y, m, o = S["ages"]
            tot = (y + m + o) or 1
            ageseg = [("Dưới %d ngày" % NEW_DAYS, y, "#52c41a"), ("%d–%d ngày" % (NEW_DAYS, OLD_DAYS - 1), m, "#faad14"),
                      ("Từ %d ngày" % OLD_DAYS, o, RED)]
            legend = "".join(f'<td width="33%" valign="top" style="{FONT}font-size:12px;color:#595959;padding-top:8px;">'
                             f'<span style="display:inline-block;width:10px;height:10px;background:{c};">&nbsp;</span> {e(lbl)}'
                             f'<div style="font-size:16px;font-weight:700;color:#262626;">{fnum(n)} '
                             f'<span style="font-size:12px;font-weight:400;color:{GREY};">({fpct(n / tot * 100)})</span></div></td>'
                             for lbl, n, c in ageseg)
            rows.append(_section("Thời gian tồn tại", "Tính từ lần đầu cell được phát hiện chưa có trên web",
                                 _seg_bar([(n, c) for _l, n, c in ageseg], tot, 16)
                                 + f'<table role="presentation" width="100%" cellpadding="0" cellspacing="0"><tr>{legend}</tr></table>'))
            title = f"Top {len(S['provinces'])} tỉnh có nhiều cell chưa nhập nhất"
            if S["n_provinces"] > len(S["provinces"]):
                title += f" (trên tổng {S['n_provinces']} tỉnh)"
            tech_legend = _legend([(t.upper(), TECH_COLOR[t]) for t in TECHS])
            rows.append(_section(title, "", _ranked_bars(S["provinces"]) + tech_legend))
            rows.append(_section("Theo vendor", "", _ranked_bars(S["vendors"]) + tech_legend))
        rows.append(f'<tr><td align="center" style="padding:30px 28px 8px 28px;{FONT}">'
                    f'<a href="{e(link())}" style="display:inline-block;background:{NAVY};color:#ffffff;text-decoration:none;'
                    f'font-size:14px;font-weight:700;padding:12px 26px;border-radius:4px;">Xem chi tiết trên trang Đối soát Cell</a>'
                    f'<div style="font-size:12px;color:{GREY};padding-top:10px;">Danh sách cell, bộ lọc và xuất Excel có trên trang web: '
                    f'<a href="{e(link())}" style="color:{NAVY};">{e(link())}</a></div></td></tr>')
    html = (
        '<!DOCTYPE html><html><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">'
        '</head><body style="margin:0;padding:0;background:#eef1f5;">'
        '<table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="background:#eef1f5;"><tr>'
        '<td align="center" style="padding:12px;">'
        f'<table role="presentation" width="{MAIL_WIDTH_ATTR}" cellpadding="0" cellspacing="0" style="width:{MAIL_WIDTH_CSS};'
        'background:#ffffff;border:1px solid #e1e6ec;">'
        f'<tr><td style="background:{NAVY};padding:22px 28px;{FONT}">'
        '<div style="font-size:11px;letter-spacing:1.5px;color:#9fbad4;font-weight:600;">SITELINK · ĐỐI SOÁT CELL</div>'
        '<div style="font-size:21px;font-weight:700;color:#ffffff;padding-top:4px;">Báo cáo tuần: Cell active trong dump chưa nhập lên web</div>'
        f'<div style="font-size:12px;color:#c9d9e8;padding-top:6px;">Ngày gửi {today}'
        + (f' · Dữ liệu đối soát ngày {fdate(S["run_date"])}' if S["run_date"] else "") + '</div></td></tr>'
        + "".join(rows) +
        f'<tr><td style="padding:22px 28px;{FONT}font-size:11px;color:{GREY};line-height:1.5;">'
        '<div style="border-top:1px solid #eceff1;padding-top:14px;">Email tự động từ SiteLink – vui lòng không trả lời. '
        'Cell "active" là cell có trạng thái UNLOCKED / UNBLOCKED / CELL_UNBLOCK / Active… trong dữ liệu dump; '
        'cell vendor VNP được loại khỏi đối soát. Độ phủ = tỉ lệ cell active trong dump đã có trên web.</div></td></tr>'
        '</table></td></tr></table></body></html>')

    lines = [
        "Kính gửi các anh chị,",
        "",
        "Hệ thống trân trọng gửi báo cáo tuần %s về các cell đang active trong dữ liệu dump của vendor "
        "nhưng chưa được nhập lên web." % week_label(S, now),
        "Truy cập hệ thống SiteLink tại: %s (mục Đối soát Cell) để xem danh sách chi tiết." % web_root(),
        "Trân trọng.",
        "",
    ]
    lines += ["! " + a for a in S["alerts"]] + ([""] if S["alerts"] else [])
    if S["has_data"]:
        lines.append("Chưa có trên web: %s | mới %s | đã xử lý %s | so với tuần trước %s | độ phủ %s"
                     % (fnum(S["total"]), fnum(S["new"]), fnum(S["resolved"]), fdelta(S["delta"]), fpct(S["coverage"])))
        for t in TECHS:
            v = T[t]
            if v:
                lines.append("  %s: %s (mới %s, đã xử lý %s, %s so với tuần trước, độ phủ %s)"
                             % (t.upper(), fnum(v["total"]), fnum(v["new"]), fnum(v["resolved"]), fdelta(v["delta"]), fpct(v["coverage"])))
        lines += ["", "Chi tiết: " + link()]

    return {"subject": make_subject(S, now), "html": html, "text": "\n".join(lines)}


# ── e-mail ───────────────────────────────────────────────────────────────────
def build_message(mail: Dict[str, str], to: List[str], cc: List[str]) -> EmailMessage:
    msg = EmailMessage()
    msg["Subject"] = mail["subject"]
    msg["From"] = formataddr((SENDER_NAME, SENDER_EMAIL))
    msg["To"] = ", ".join(to)
    if cc:
        msg["Cc"] = ", ".join(cc)
    msg.set_content(mail["text"])
    msg.add_alternative(mail["html"], subtype="html")
    return msg


def send(msg: EmailMessage, recipients: List[str], attempts: int = 3, debug: bool = False) -> None:
    """Retry only transient problems (network, 4xx). A 5xx answer is final: retrying cannot fix it and
    repeated bad logins can lock the mailbox account."""
    last: Optional[Exception] = None
    for n in range(1, attempts + 1):
        try:
            with smtplib.SMTP(SMTP_SERVER, SMTP_PORT, timeout=60) as s:
                if debug:
                    s.set_debuglevel(1)
                s.ehlo()
                if s.has_extn("starttls"):
                    s.starttls()
                    s.ehlo()                       # Exchange only advertises AUTH after STARTTLS
                if SENDER_PASSWORD:
                    if not s.has_extn("auth"):
                        raise RuntimeError("SMTP_PASSWORD is set but %s:%s does not offer AUTH (even after STARTTLS); "
                                           "try SMTP_PORT=587 or ask the mail admin" % (SMTP_SERVER, SMTP_PORT))
                    s.login(SMTP_USER, SENDER_PASSWORD)
                s.send_message(msg, from_addr=SENDER_EMAIL, to_addrs=recipients)
            return
        except smtplib.SMTPRecipientsRefused as exc:
            raise RuntimeError("all recipients refused: %s" % exc.recipients)
        except smtplib.SMTPResponseException as exc:
            if 500 <= exc.smtp_code < 600:
                hint = ""
                if not SENDER_PASSWORD:
                    hint = " -> the relay requires authentication: set SMTP_PASSWORD (and SMTP_USER if needed)."
                elif isinstance(exc, smtplib.SMTPAuthenticationError):
                    hint = " -> login rejected: check SMTP_USER / SMTP_PASSWORD."
                text = exc.smtp_error.decode("utf-8", "replace") if isinstance(exc.smtp_error, bytes) else str(exc.smtp_error)
                raise RuntimeError("SMTP rejected the mail permanently (%s %s)%s" % (exc.smtp_code, text, hint))
            last = exc
        except (smtplib.SMTPException, OSError) as exc:
            last = exc
        log.warning("SMTP attempt %d/%d failed: %s", n, attempts, last)
        if n < attempts:
            time.sleep(10 * n)
    raise RuntimeError("could not send e-mail after %d attempts: %s" % (attempts, last))


def main() -> int:
    ap = argparse.ArgumentParser(description="Weekly dashboard e-mail: cells active in dump but missing on web")
    ap.add_argument("--dry-run", action="store_true", help="write the preview file, send nothing")
    ap.add_argument("--out-dir", default="mail_preview", help="folder for --dry-run output")
    ap.add_argument("--to", help="override recipients (comma separated); CC is dropped")
    ap.add_argument("--skip-if-empty", action="store_true", help="send nothing when no cell is missing")
    ap.add_argument("--smtp-debug", action="store_true", help="print the full SMTP conversation")
    args = ap.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    try:
        data = load_all()
    except Exception:
        log.exception("cannot read reconcile data from the database")
        return 1
    now = datetime.now().astimezone()
    S = summarise(data, now)
    if args.skip_if_empty and S["has_data"] and S["total"] == 0 and not S["alerts"]:
        log.info("nothing missing and no alerts - nothing to send")
        return 0
    mail = render(S, now)
    to = [x.strip() for x in args.to.split(",") if x.strip()] if args.to else TO_EMAILS
    cc = [] if args.to else [c for c in CC_EMAILS if c.lower() not in {x.lower() for x in to}]
    msg = build_message(mail, to, cc)
    if args.dry_run:
        out = Path(args.out_dir)
        out.mkdir(parents=True, exist_ok=True)
        (out / "preview.html").write_text(mail["html"], encoding="utf-8")
        log.info("DRY RUN - subject: %s", mail["subject"])
        log.info("message %.0f KB; preview written to %s (to=%s cc=%s)",
                 len(msg.as_bytes()) / 1024, (out / "preview.html").resolve(), to, cc)
        return 0
    try:
        log.info("SMTP %s:%s, login as %s", SMTP_SERVER, SMTP_PORT, SMTP_USER if SENDER_PASSWORD else "(none - anonymous)")
        send(msg, to + cc, debug=args.smtp_debug)
    except Exception:
        log.exception("sending failed")
        return 1
    log.info("sent '%s' to %s cc %s", mail["subject"], to, cc)
    return 0


if __name__ == "__main__":
    sys.exit(main())