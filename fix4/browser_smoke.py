from playwright.sync_api import sync_playwright
import subprocess, tempfile, os, time, sys, socket

with socket.socket() as sock:
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
with tempfile.TemporaryDirectory() as d, sync_playwright() as p:
    proc = subprocess.Popen(
        [sys.executable, "-m", "uvicorn", "server:app", "--port", str(port), "--log-level", "warning"],
        env=dict(
            {k: v for k, v in os.environ.items() if not k.startswith(("G7_", "ADMIN_", "COMPANY_"))},
            G7_DATA_DIR=d,
        ),
    )
    try:
        b = p.chromium.launch(executable_path=os.getenv("CHROMIUM_BIN"))
        w = b.new_page()
        w.set_default_timeout(4000)
        errors = []
        w.on("pageerror", lambda e: errors.append(e.stack))
        w.on("response", lambda r: errors.append((r.status, r.url)) if r.status >= 400 else None)
        time.sleep(1.5)
        w.goto(f"http://127.0.0.1:{port}")
        w.fill("#rg-u", "admin")
        w.fill("#rg-p", "sample123")
        w.click("#rg-go")
        w.wait_for_timeout(600)
        print(w.locator("body").inner_text()[:450])
        assert w.request.post(
            f"http://127.0.0.1:{port}/api/super/companies",
            data=dict(name="Cty", code="ABC", director_username="boss", director_pin="test123"),
        ).ok
        w.click("#btn-logout")
        w.fill("#lg-u", "boss")
        w.fill("#lg-p", "test123")
        w.click("#lg-go")
        w.wait_for_timeout(500)
        root = f"http://127.0.0.1:{port}"
        assert w.request.post(root + "/api/e/items", data={"name": "Lamp", "code": "L1"}).ok
        w.reload()
        w.on("dialog", lambda dlg: dlg.accept())

        def click(selector):
            print("click", selector)
            w.click(selector)
            w.wait_for_timeout(270)

        w.goto(root + "/#/stocktakes")
        click("#st-new")
        click("#sk-save")
        w.fill("[data-act-item]", "6")
        click("#sk-recon")
        click("#cf-yes")
        w.goto(root + "/#/shows")
        click("#sh-new")
        w.fill("#sf-title", "Show A")
        click("#sf-save")
        click("#sd-additem")
        click("#ai-save")
        click("#sd-dispatch")
        click("#df-save")
        for act in ("wh-approve", "tech-approve", "issue"):
            click('[data-act="' + act + '"]')
        assert w.request.get(root + "/api/stock").json()[0]["qty_out"] == 1
        w.goto(root + "/#/returns")
        click("#rt-new")
        click("#rt-save")
        click("#rt-confirm")
        assert w.request.get(root + "/api/stock").json()[0]["qty_avail"] == 6
        print("FLOW PASS")
        w.goto(root + "/#/purchases")
        click("#pu-new")
        w.fill("#pf-name", "Lamp")
        w.select_option("#pf-item", index=1)
        w.fill("#pf-cost", "200")
        click("#pf-save")
        for act in ("process", "approve", "pay", "receive"):
            click('[data-a="' + act + '"]')
            click("#pa-go")
        assert w.request.get(root + "/api/stock").json()[0]["qty_avail"] == 7
        w.goto(root + "/#/repairs")
        click("#rp-new")
        w.fill("#rf-desc", "test")
        click("#rf-save")
        for stage in ("accepted", "done"):
            click(".kan-card")
            w.select_option("#rm-status", stage)
            click("#rm-save")
        click(".kan-card")
        click("#rm-verify")
        assert w.request.get(root + "/api/stock").json()[0]["qty_avail"] == 7
        print("PURCHASE REPAIR PASS")
        w.set_viewport_size({"width": 390, "height": 844})
        for k in "dashboard catalog warehouses shows dispatches handovers returns repairs purchases stocktakes reports settings finance users integrations audit moves availability itemhistory guide functions more".split():
            w.goto(f"http://127.0.0.1:{port}/#/" + k)
            w.wait_for_timeout(240)
            print(k, w.locator("#view").inner_text()[:60])
            assert "Không tải được" not in w.locator("#view").inner_text()
        assert not errors, errors
        print("PASS Chromium")
        b.close()
    finally:
        proc.terminate()
        proc.wait()
