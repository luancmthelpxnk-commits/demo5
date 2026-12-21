"""Run as a standalone process against a temporary SQLite database."""

import os, tempfile, sqlite3, json
from unittest.mock import patch
from fastapi.testclient import TestClient
from pathlib import Path

tmp = tempfile.TemporaryDirectory()
for name in list(os.environ):
    if name.startswith(("G7_", "ADMIN_", "OWNER_", "COMPANY_")):
        del os.environ[name]
os.environ["G7_DATA_DIR"] = tmp.name
import server

server.notify_company_telegram = lambda *args: None
count = 0


def call(path, data=None, status=200, c=None, method=None, **kw):
    global count
    r = (c or owner).request(
        method or ("POST" if data is not None else "GET"), "/api/" + path, json=data, **kw
    )
    assert r.status_code == status, (path, status, r.status_code, r.text[:150])
    count += 1
    if r.headers.get("content-type", "").startswith("application/json"):
        return r.json()
    return r.content


def stock(total, avail, out, broken):
    r = call("stock")[0]
    assert (r["qty_total"], r["qty_avail"], r["qty_out"], r["qty_broken"]) == (total, avail, out, broken), r
    assert total == avail + out + broken


with TestClient(server.app) as owner:
    call("dashboard", status=401)
    setup = dict(username="admin", pin="test1234", company_code="AAA")
    call("setup", setup)
    call("setup", setup, 403)
    call(
        "super/companies",
        dict(name="Company B", code="BBB", director_username="boss", director_pin="test1234"),
    )
    other = TestClient(server.app)
    uid = call("login", dict(username="boss", company_code="BBB", pin="test1234", device_id="BB"), c=other)[
        "user"
    ]["id"]
    call("shows", dict(title="test", owner_id=uid), 400)
    call("e/users", dict(username="bad", pin="test1234", role="bad"), 400)
    accounts = {}
    for role in ("warehouse", "staff", "accountant", "technician"):
        data = dict(username=role, pin="test1234", role=role, duration_days=1)
        user = call("e/users", data)
        c = accounts[role] = TestClient(server.app)
        login = dict(username=role, pin="test1234", company_code="AAA", device_id="A")
        assert call("login", login, c=c)["user"]["bound_device_id"] == "A"
        if role == "staff":
            staff_id = user["id"]
            staff_login = login
    staff = accounts["staff"]
    wh = accounts["warehouse"]
    tech = accounts["technician"]
    ac = accounts["accountant"]
    call("e/users", status=403, c=staff)
    call("backup", status=403, c=staff)
    call("reports/cost", status=403, c=staff)
    assert "technician" not in call("ai/chat", {"message": "tài khoản hết hạn"}, c=staff)["answer"]
    call("e/categories", {}, 400)
    call("e/items", dict(name="A", min_stock="abc"), 400)
    iid = call("e/items", dict(name="Lamp", code="L1"))["id"]
    call("e/items", dict(name="test", code="l1"), 409)
    wid = call("lookups")["warehouses"][0]["id"]
    line = dict(item_id=iid, warehouse_id=wid)
    call("shows/99999/items", line, 404)
    call("shows/99999", dict(title="test"), 404, method="PUT")
    call("stocktakes", dict(warehouse_id=99999), 400)
    sid = call("shows", dict(title="Test"))["id"]
    call(f"shows/{sid}", status=404, c=other)
    call(f"shows/{sid}/items", dict(**line, qty=3))
    assert call(f"shows/{sid}")["availability"][0]["shortage"] == 3
    call(f"shows/{sid}/copy", {})
    doc = dict(show_id=sid, warehouse_id=wid)
    call("dispatches", dict(**doc, items=[]), 400)
    rid = call("returns", dict(**doc, items=[dict(item_id=iid, qty_returned=10)]))["id"]
    call(f"returns/{rid}/confirm", {}, 409)
    st = call("stocktakes", dict(warehouse_id=wid))["id"]
    assert call(f"stocktakes/{st}")["items"][0]["item_id"] == iid
    call(f"stocktakes/{st}/save", dict(items=[dict(item_id=iid, actual_qty=5)]))
    call(f"stocktakes/{st}/reconcile", {})
    call(f"stocktakes/{st}/reconcile", {}, 409)
    stock(5, 5, 0, 0)
    pid = call("purchases", dict(item_name="Lamp", qty=2, est_cost=500), c=tech)["id"]
    path = f"purchases/{pid}/"
    call(path + "process", dict(est_cost=450), c=ac)
    call(path + "approve", {})
    call(path + "pay", dict(actual_cost=430), c=ac)
    call(path + "receive", {}, 400, c=wh)
    call(path + "receive", dict(**line, qty=2), c=wh)
    call(path + "receive", line, 409, c=wh)
    stock(7, 7, 0, 0)
    assert b"430" in call("reports/cost")
    assert "actual_cost" not in call("purchases", c=staff)[0]
    did = call("dispatches", doc)["id"]
    path = f"dispatches/{did}"
    assert call(path)["items"][0]["qty_req"] == 3
    call(path + "/issue", {}, 409, c=wh)
    for a, c in (("wh-approve", wh), ("tech-approve", tech), ("issue", wh)):
        call(path + "/" + a, {}, c=c)
    call(path + "/issue", {}, 409, c=wh)
    stock(7, 4, 3, 0)
    hid = call("handovers")[0]["id"]
    call(f"handovers/{hid}")
    call(f"handovers/{hid}/confirm", {})
    assert call(f"shows/{sid}/outstanding?warehouse_id={wid}")[0]["qty"] == 3
    rid = call(
        "returns",
        dict(
            **doc,
            items=[
                dict(item_id=iid, qty_returned=1, condition="broken"),
                dict(item_id=iid, qty_returned=2),
            ],
        ),
    )["id"]
    call(f"returns/{rid}")
    call(f"returns/{rid}/confirm", {}, c=wh)
    call(f"returns/{rid}/confirm", {}, 409, c=wh)
    stock(7, 6, 0, 1)
    call("repairs", dict(**line, description="bad", qty=-1), 400)
    call("repairs", dict(**line, description="bad", cost=-1), 400)
    repair = call("repairs", dict(**line, description="bad", source="broken"))["id"]
    path = f"repairs/{repair}/"
    call(path + "verified", {}, 409)
    call(path + "accepted", {}, c=tech)
    call(path + "done", {}, c=tech)
    call(path + "verified", {}, c=wh)
    call(path + "verified", {}, 409)
    stock(7, 7, 0, 0)
    call(f"e/items/{iid}", status=409, method="DELETE")
    new = TestClient(server.app)
    call("login", dict(staff_login, device_id="B"), 403, new)
    key = call(f"super/users/{staff_id}/generate-key", {})["key_code"]
    assert (
        call("login", dict(staff_login, device_id="B", device_key=key), c=new)["user"]["bound_device_id"]
        == "B"
    )
    call("dashboard", status=401, c=staff)
    call("dashboard", c=new)
    for path in (
        "meta",
        "dashboard",
        "lookups",
        "alerts/scan",
        "e/alerts",
        "e/audit",
        "e/stock_moves",
        "items/1/history",
        "qr/lookup/L1",
        "reports/usage",
        "reports/out",
        "reports/repairs",
        "reports/stock",
        "settings",
        "super/companies",
        "super/payments",
        "export",
        "dispatches",
        "returns",
        "repairs",
        "stocktakes",
        "shows",
        "integrations/bot-config",
    ):
        call(path, {} if path == "alerts/scan" else None)
    assert call("qr?text=L1").startswith(b"\x89PNG")
    backup = Path(tmp.name) / "copy.db"
    backup.write_bytes(call("backup"))
    with sqlite3.connect(backup) as db:
        assert db.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        assert db.execute("SELECT qty_total FROM stock").fetchone()[0] == 7
    from restore import restore

    restored = Path(tmp.name) / "restored.db"
    restore(backup, restored)
    with sqlite3.connect(restored) as db:
        assert db.execute("SELECT count(*) FROM sessions").fetchone()[0] == 0
        assert db.execute("SELECT qty_avail FROM stock").fetchone()[0] == 7
    same = dict(start_at="2026-12-25 11:00", end_at="2026-12-25 13:00", status="confirmed")
    for title in ["Morning", "Afternoon"]:
        show = call("shows", dict(title=title, **same))
        call(f"shows/{show['id']}/items", dict(**line, qty=5))
    assert call(f"shows/{show['id']}/check", {})["items"][0]["state"] == "trùng lịch"
    call("e/items", {"min_stock": 9, "id": iid}, method="PUT")
    assert call("alerts/scan", {})["created"] == 1
    call("e/users/" + str(staff_id), {"full_name": "Staff"}, method="PUT")
    call("dashboard", c=new)
    call(f"users/{staff_id}/toggle-lock", {})
    call("dashboard", status=401, c=new)
    call(f"users/{staff_id}/extend", {"days": 7})
    call("settings", {"company_name": "Updated"}, method="PUT")
    assert call("settings")["company_name"] == "Updated"
    call("super/companies/" + str(uid) + "/toggle-lock", {})
    call("dashboard", status=401, c=other)
    config = dict(
        tg_enabled=True,
        tg_bot_token="dummy",
        tg_director_chat_id="42",
        tg_webhook_secret="a" * 32,
        ai_provider="gemini",
        ai_api_key="mock",
    )
    call("integrations/bot-config", config, method="PUT")
    with patch("urllib.request.urlopen") as url:
        resp = url.return_value.__enter__.return_value
        resp.status = 200
        resp.read.return_value = json.dumps(
            {"candidates": [{"content": {"parts": [{"text": "mock answer"}]}}]}
        ).encode()
        call("telegram/test", {})
        assert "X-goog-api-key" not in url.call_args.args[0].headers
        assert call("ai/chat", dict(message="test"))["answer"] == "mock answer"
        assert url.call_args.args[0].headers["X-goog-api-key"] == "mock"
        call("telegram/webhook/AAA", {}, 403)
        call(
            "telegram/webhook/AAA",
            {"message": {"chat": {"id": 42}, "text": "test"}},
            headers={"X-Telegram-Bot-Api-Secret-Token": "a" * 32},
        )
    call("logout", {})
    call("dashboard", status=401)
print("PASS", count, "HTTP checks + business assertions")
