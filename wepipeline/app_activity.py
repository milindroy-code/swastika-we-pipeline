"""Client lists by recent app activity, for GMs: who tried to add funds, looked at research, tried to refer, logged in.

Source: the WebEngage app events the cohort worker stores per client code in `events` (cohorts.store_activity), so a
client appears only if their activity has been fetched (the daily lists and the Sarthi pool). Each list covers the last
1 or 3 days; `freshness` says how recent the fetched activity is. Event names are set under `app_activity:` in
config.yaml (exact names, or a prefix ending in `*`).
"""
from __future__ import annotations

import io
from datetime import timedelta

import pandas as pd

from .context import Ctx, iso, parse_dt
from .db import one, rows

WINDOWS = {"Last 1 day": 1, "Last 3 days": 3}

DEFAULTS = {
    "payin": {"title": "Pay-in attempt",
              "events": ["FUNDS_PROCEED_TO_ADD_MOB", "FUNDS_PROCEED_TO_ADD_WEB", "FUNDS_ADD_SCREEN_OPEN_WEB", "FUNDS_ADD_STATUS_WEB"],
              "success": ["FundsAdded"]},
    "research": {"title": "Research recommendations", "events": ["RECOMMENDATION_*"]},
    "referral": {"title": "Referral attempted",
                 "events": ["REFER_A_FRIEND_SCREEN_OPENED_MOB", "*REFERRAL*", "*REFER_A_FRIEND*"],
                 "shared": ["WHATSAPP_SELECTED_REFERRAL_MOB", "*REFERRAL_SHARED*", "*REFERRAL_LINK*"]},
    "login": {"title": "Last login"},  # any app event: the app needs a login (MPIN) to be used
}
ORDER = ["payin", "research", "referral", "login"]


def settings(ctx: Ctx) -> dict:
    over = ctx.cfg.get("app_activity") or {}
    return {k: {**v, **(over.get(k) or {})} for k, v in DEFAULTS.items()}


def _matches(name: str, patterns: list[str]) -> bool:
    for p in patterns or []:
        p_up, n_up = p.upper(), name.upper()
        if p.startswith("*") and p.endswith("*") and len(p) > 1:
            if p_up.strip("*") in n_up:
                return True
        elif p.endswith("*"):
            if n_up.startswith(p_up[:-1]):
                return True
        elif n_up == p_up:
            return True
    return False


def _pick(ev: pd.DataFrame, patterns: list[str]) -> pd.DataFrame:
    return ev[ev.event_name.map(lambda n: _matches(n, patterns)).astype(bool)]


def _events(ctx: Ctx, days: int) -> pd.DataFrame:
    since = iso(ctx.now() - timedelta(days=days))
    df = pd.DataFrame(rows(ctx.conn, "SELECT user_id, event_name, event_time FROM events WHERE event_time >= ?", (since,)),
                      columns=["user_id", "event_name", "event_time"])
    df["t"] = pd.to_datetime(df.event_time.map(lambda v: parse_dt(v, ctx.tz)), utc=True).dt.tz_convert(ctx.tz)
    df["day"] = df.t.dt.date
    return df


def _owners(ctx: Ctx) -> pd.DataFrame:
    names = {m["id"]: m.get("name") or m["id"] for m in ctx.team()}
    df = pd.DataFrame(rows(ctx.conn, "SELECT lead_id, assigned_to, category FROM leads"), columns=["lead_id", "assigned_to", "category"])
    df["GM"] = df.assigned_to.map(lambda a: names.get(a, a) if a else "")
    return df.set_index("lead_id")


def _fmt(ts) -> str:
    return "" if ts is None or pd.isna(ts) else ts.strftime("%d %b %Y %H:%M")


def build(ctx: Ctx, days: int, gm_id: str | None = None) -> dict[str, pd.DataFrame]:
    """One table per activity: clients who did it in the last `days` days, newest first. gm_id = only that GM's clients."""
    s = settings(ctx)
    ev = _events(ctx, days)
    own = _owners(ctx)
    if gm_id:
        mine = set(own.index[own.assigned_to == gm_id])
        ev = ev[ev.user_id.isin(mine)]
    last_use = ev.groupby("user_id").t.max() if not ev.empty else pd.Series(dtype=object)

    def who(out: pd.DataFrame) -> pd.DataFrame:
        """Client code, GM and category in front, then the activity columns; dates as text."""
        out.insert(0, "Category", [own.category.get(c, "") if c in own.index else "" for c in out.index])
        out.insert(0, "GM", [own.GM.get(c, "") if c in own.index else "" for c in out.index])
        out.insert(0, "Client code", out.index)
        return out.reset_index(drop=True)

    def frame(sub: pd.DataFrame, count: str, first: str, last: str, extra=None) -> pd.DataFrame:
        if sub.empty:
            return pd.DataFrame()
        g = sub.groupby("user_id")
        out = pd.DataFrame({count: g.size(), first: g.t.min(), last: g.t.max()}).sort_values(last, ascending=False)
        out["Last app use"] = [last_use.get(c) for c in out.index]
        for c in (first, last, "Last app use"):
            out[c] = out[c].map(_fmt)
        for name, values in (extra or {}).items():
            out[name] = [values(c) for c in out.index]
        return who(out)

    def when(series: pd.Series):
        return lambda c: _fmt(series.get(c)) if c in series.index else "No"

    tables = {}
    pay = s["payin"]
    added = _pick(ev, pay.get("success", [])).groupby("user_id").t.max()
    tables["payin"] = frame(_pick(ev, pay["events"]), "Attempts", "First attempt", "Last attempt",
                            {"Funds added (app)": when(added)})

    res = _pick(ev, s["research"]["events"])
    seen = res.groupby("user_id").event_name.agg(lambda x: ", ".join(sorted({_label(n) for n in x})))
    tables["research"] = frame(res, "Screens viewed", "First viewed", "Last viewed", {"What they looked at": seen.get})

    ref = s["referral"]
    refs = _pick(ev, ref["events"] + ref.get("shared", []))
    shared = _pick(refs, ref.get("shared", [])).groupby("user_id").t.max()
    tables["referral"] = frame(refs, "Referral actions", "First referral action", "Last referral action",
                               {"Shared the link": when(shared)})

    if ev.empty:
        tables["login"] = pd.DataFrame()
    else:
        g = ev.groupby("user_id")
        lg = pd.DataFrame({"Last login": g.t.max(), "Days active": g.day.nunique(), "App events": g.size()}
                          ).sort_values("Last login", ascending=False)
        lg["Last login"] = lg["Last login"].map(_fmt)
        tables["login"] = who(lg)
    return tables


def _label(event: str) -> str:
    """RECOMMENDATION_LISTING_OPENED_MOB -> listing opened."""
    n = event.upper()
    for cut in ("RECOMMENDATION_",):
        n = n.removeprefix(cut)
    for cut in ("_MOB", "_WEB"):
        n = n.removesuffix(cut)
    return n.replace("_", " ").lower()


def freshness(ctx: Ctx) -> dict:
    """How recent the fetched app activity is: latest fetch, and clients fetched in the last day."""
    r = one(ctx.conn, "SELECT MAX(fetched_to) AS last, SUM(CASE WHEN fetched_to >= ? THEN 1 ELSE 0 END) AS fresh, COUNT(*) AS tracked "
                      "FROM we_fetch WHERE error IS NULL", (iso(ctx.now() - timedelta(days=1)),))
    return {"last": parse_dt(r["last"], ctx.tz) if r and r["last"] else None, "fresh": int(r["fresh"] or 0) if r else 0,
            "tracked": int(r["tracked"] or 0) if r else 0}


def workbook(ctx: Ctx, tables: dict[str, pd.DataFrame], window_label: str) -> bytes:
    """All four lists in one Excel file, one sheet each, plus a note on the window and source."""
    s = settings(ctx)
    buf = io.BytesIO()
    with pd.ExcelWriter(buf, engine="openpyxl") as w:
        pd.DataFrame({"Item": ["Window", "Built at", "Source"],
                      "Detail": [window_label, ctx.now().strftime("%d %b %Y %H:%M"),
                                 "WebEngage app events fetched for the dashboard's clients (daily lists and Sarthi pool)"]}
                     ).to_excel(w, sheet_name="Read me", index=False)
        for k in ORDER:
            t = tables.get(k)
            (t if t is not None and not t.empty else pd.DataFrame({"Client code": []})).to_excel(w, sheet_name=s[k]["title"][:31], index=False)
    return buf.getvalue()


# ---------------------------------------------------------------- the daily email
MAIL_DEFAULTS = {"enabled": True, "send_at": "09:30", "days": [1, 3], "on_holidays": False, "to": [], "cc": []}


def mail_settings(ctx: Ctx) -> dict:
    return {**MAIL_DEFAULTS, **((ctx.cfg.get("app_activity") or {}).get("mail") or {})}


def mail_recipients(ctx: Ctx) -> tuple[list[str], list[str]]:
    """APP_ACTIVITY_TO / APP_ACTIVITY_CC in secrets/recipients.env (git-ignored), else app_activity.mail.to / cc."""
    from .cohorts import _recipients

    env, m = _recipients(ctx), mail_settings(ctx)
    return env.get("APP_ACTIVITY_TO") or list(m["to"]), env.get("APP_ACTIVITY_CC") or list(m["cc"])


def send_daily(ctx: Ctx, force: bool = False) -> dict:
    """Once a working day at mail.send_at: all clients' lists for each window in mail.days, one Excel file per window."""
    from .jobs import _mark, _ran
    from .notify import send_mail

    m, now, today = mail_settings(ctx), ctx.now(), ctx.today()
    if not force:
        h, mi = (int(x) for x in str(m["send_at"]).split(":"))
        if not m["enabled"] or now < now.replace(hour=h, minute=mi, second=0) or _ran(ctx, "app_activity_mail", today):
            return {"status": "not due"}
        if not (ctx.is_working_day(today) or m["on_holidays"]):
            _mark(ctx, "app_activity_mail", today)
            return {"status": "holiday"}
    to, cc = mail_recipients(ctx)
    if not to:
        if not force:
            _mark(ctx, "app_activity_mail", today)
        return {"status": "no recipients"}
    s, f = settings(ctx), freshness(ctx)
    lines, files = [], []
    for days in m["days"]:
        label = f"Last {days} day" + ("s" if days != 1 else "")
        tables = build(ctx, int(days))
        lines.append(f"{label}: " + " · ".join(f"{s[k]['title']} {len(tables[k]):,}" for k in ORDER))
        files.append((f"app_activity_{days}d_{today:%Y%m%d}.xlsx", workbook(ctx, tables, label)))
    fresh = (f"App activity fetched from WebEngage up to {f['last']:%d %b %H:%M}." if f["last"]
             else "No WebEngage app activity has been fetched yet.")
    body = ("Clients by app activity (pay-in attempt, research recommendations, referral attempted, last login):\n\n"
            + "\n".join(f"- {x}" for x in lines)
            + f"\n\n{fresh} Only clients on the daily lists and in the Sarthi pool are tracked. "
              "The same lists, by GM, are on the dashboard under 📲 App activity.\n")
    sent = send_mail(ctx, to, f"App activity lists · {today:%d %b %Y}", body, cc=cc, attachments=files)
    if sent and not force:
        _mark(ctx, "app_activity_mail", today)
    return {"status": "sent" if sent else "failed", "to": len(to), "cc": len(cc)}
