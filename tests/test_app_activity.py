from datetime import datetime, timedelta
from io import BytesIO
from zoneinfo import ZoneInfo

import pandas as pd
import pytest

from tests.helpers import open_test_ctx
from wepipeline import app_activity
from wepipeline.context import iso, load_config

TZ = ZoneInfo("Asia/Kolkata")
NOW = datetime(2026, 10, 7, 11, 0, tzinfo=TZ)


@pytest.fixture
def ctx(tmp_path):
    cfg = load_config()
    cfg["database"] = str(tmp_path / "test.db")
    cfg["notifications"]["outbox_dir"] = str(tmp_path / "outbox")
    cfg["notifications"]["email"]["enabled"] = False
    cfg["notifications"]["webhook_url"] = ""
    cfg["market_notes_file"] = str(tmp_path / "none.md")
    cfg["reports_dir"] = str(tmp_path / "reports")
    cfg["sources"]["leads"]["path"] = str(tmp_path / "no_sheet.csv")
    c = open_test_ctx(cfg)
    c._now = NOW
    gm = [m["id"] for m in c.callers()][:2]
    for code, owner in [("C1", gm[0]), ("C2", gm[0]), ("C3", gm[1])]:
        c.conn.execute("INSERT INTO leads (lead_id, category, assigned_to) VALUES (?,?,?)", (code, "New", owner))
    c.gms = gm
    return c


def ev(ctx, client, name, hours_ago):
    ctx.conn.execute("INSERT INTO events (user_id, event_name, event_time, attrs, source_file) VALUES (?,?,?,?,?)",
                     (client, name, iso(NOW - timedelta(hours=hours_ago)), "{}", "webengage_api"))


def test_lists_by_window_and_activity(ctx):
    ev(ctx, "C1", "FUNDS_PROCEED_TO_ADD_MOB", 2)
    ev(ctx, "C1", "FUNDS_PROCEED_TO_ADD_MOB", 5)
    ev(ctx, "C1", "FundsAdded", 4)
    ev(ctx, "C2", "FUNDS_ADD_SCREEN_OPEN_WEB", 48)           # 2 days ago: in the 3-day list only
    ev(ctx, "C2", "RECOMMENDATION_LISTING_OPENED_MOB", 3)
    ev(ctx, "C2", "RECOMMENDATION_CHART_OPEN_MOB", 3.5)
    ev(ctx, "C3", "REFER_A_FRIEND_SCREEN_OPENED_MOB", 10)
    ev(ctx, "C3", "WHATSAPP_SELECTED_REFERRAL_MOB", 9)
    ev(ctx, "C3", "MPin Verified", 100)                      # older than 3 days: ignored

    one_day = app_activity.build(ctx, 1)
    pay = one_day["payin"]
    assert list(pay["Client code"]) == ["C1"]
    assert pay.loc[0, "Attempts"] == 2
    assert pay.loc[0, "Funds added (app)"] != "No"

    three = app_activity.build(ctx, 3)
    assert set(three["payin"]["Client code"]) == {"C1", "C2"}
    assert three["payin"].set_index("Client code").loc["C2", "Funds added (app)"] == "No"

    res = one_day["research"]
    assert list(res["Client code"]) == ["C2"]
    assert res.loc[0, "What they looked at"] == "chart open, listing opened"

    ref = one_day["referral"]
    assert list(ref["Client code"]) == ["C3"] and ref.loc[0, "Shared the link"] != "No"

    login = three["login"].set_index("Client code")
    assert set(login.index) == {"C1", "C2", "C3"}
    assert login.loc["C3", "Last login"] == (NOW - timedelta(hours=9)).strftime("%d %b %Y %H:%M")
    assert login.loc["C2", "Days active"] == 2


def test_gm_filter_and_workbook(ctx):
    ev(ctx, "C1", "FUNDS_PROCEED_TO_ADD_MOB", 1)
    ev(ctx, "C3", "FUNDS_PROCEED_TO_ADD_MOB", 1)
    mine = app_activity.build(ctx, 1, ctx.gms[1])
    assert list(mine["payin"]["Client code"]) == ["C3"]
    assert mine["research"].empty

    allc = app_activity.build(ctx, 1)
    assert allc["payin"].set_index("Client code").loc["C1", "GM"] == ctx.member(ctx.gms[0])["name"]

    book = pd.read_excel(BytesIO(app_activity.workbook(ctx, allc, "Last 1 day")), sheet_name=None)
    assert list(book) == ["Read me", "Pay-in attempt", "Research recommendations", "Referral attempted", "Last login"]
    assert len(book["Pay-in attempt"]) == 2


def test_event_names_from_config(ctx):
    ctx.cfg["app_activity"] = {"research": {"events": ["IDEA_*"]}}
    ev(ctx, "C1", "IDEA_OPENED", 1)
    ev(ctx, "C1", "RECOMMENDATION_LISTING_OPENED_MOB", 1)
    assert app_activity.build(ctx, 1)["research"].loc[0, "Screens viewed"] == 1


def test_freshness(ctx):
    assert app_activity.freshness(ctx)["last"] is None
    ctx.conn.execute("INSERT INTO we_fetch (client_id, fetched_to) VALUES (?,?)", ("C1", iso(NOW - timedelta(hours=3))))
    f = app_activity.freshness(ctx)
    assert f["fresh"] == 1 and f["tracked"] == 1 and f["last"] == NOW - timedelta(hours=3)


def test_daily_mail(ctx, monkeypatch):
    sent = []
    monkeypatch.setattr("wepipeline.notify.send_mail", lambda c, to, subject, body, cc=None, attachments=None:
                        sent.append((to, subject, body, attachments)) or True)
    monkeypatch.setattr("wepipeline.cohorts._recipients", lambda c: {"APP_ACTIVITY_TO": ["a@example.com", "b@example.com"]})
    ev(ctx, "C1", "FUNDS_PROCEED_TO_ADD_MOB", 1)
    ctx._now = NOW.replace(hour=10, minute=30)
    assert app_activity.send_daily(ctx)["status"] == "not due"      # before 11:00
    ctx._now = NOW.replace(hour=11, minute=5)
    assert app_activity.send_daily(ctx)["status"] == "sent"
    assert app_activity.send_daily(ctx)["status"] == "not due"      # once a day
    to, subject, body, files = sent[0]
    assert to == ["a@example.com", "b@example.com"] and "Pay-in attempt 1" in body
    assert [f[0] for f in files] == ["app_activity_1d_20261007.xlsx", "app_activity_3d_20261007.xlsx"]
