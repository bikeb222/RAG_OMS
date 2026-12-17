"""Run from the repo root: python -m tools.check_web_browser --host 127.0.0.1 --port 8113"""
import argparse
from contextlib import ExitStack
from datetime import datetime, timedelta, timezone
from ipaddress import ip_address
import json
from pathlib import Path
import socket
import tempfile
from threading import Thread
from time import monotonic, sleep

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from playwright.sync_api import expect, sync_playwright
import uvicorn

from oms_rag.web import create_app


def certificate(folder, host):
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(x509.NameOID.COMMON_NAME, host)])
    now = datetime.now(timezone.utc)
    cert = (x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(key.public_key())
            .serial_number(x509.random_serial_number()).not_valid_before(now - timedelta(minutes=1))
            .not_valid_after(now + timedelta(hours=1))
            .add_extension(x509.SubjectAlternativeName([x509.IPAddress(ip_address(host))]), False)
            .sign(key, hashes.SHA256()))
    cert_path, key_path = folder / "tls.pem", folder / "key.pem"
    cert_path.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    key_path.write_bytes(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                           serialization.NoEncryption()))
    return str(cert_path), str(key_path)


def check_remove(page, context, url):
    page.get_by_role("button", name="New query", exact=True).click()
    held = []
    page.route("**/api/ask", lambda route: held.append(route))
    question = "Remove pending conversation"
    page.get_by_label("Your question").fill(question)
    with page.expect_request(lambda req: req.url.endswith("/api/ask")):
        page.get_by_label("Your question").press("Enter")
    other = context.new_page()
    other.goto(url)
    remove = page.get_by_role("button", name=f"Remove conversation “{question}”", exact=True)
    expect(other.locator("#title")).to_have_text(question)
    page.once("dialog", lambda dialog: dialog.dismiss())
    remove.click()
    expect(remove).to_be_visible()
    page.once("dialog", lambda dialog: dialog.accept())
    remove.click()
    expect(page.locator("#messages article")).to_have_count(0)
    expect(other.locator("#title")).to_have_text("Ask OMS")
    held[-1].fulfill(status=200, json={"status": "answered", "message": "Late reply"})
    page.reload()
    expect(page.locator("#new-chat")).to_be_enabled()
    expect(remove).to_have_count(0)
    other.close()
    page.unroute("**/api/ask")


def run(host, port, channel):
    with ExitStack() as stack:
        folder = Path(stack.enter_context(tempfile.TemporaryDirectory()))
        audit = folder / "audit.jsonl"
        cert, key = certificate(folder, host)
        sock = stack.enter_context(socket.socket())
        sock.bind((host, port))
        url = f"https://{host}:{sock.getsockname()[1]}"
        app = create_app(target="demo", log_path=audit, review_log=audit.with_name("review.jsonl"))
        server = uvicorn.Server(uvicorn.Config(app, ssl_certfile=cert, ssl_keyfile=key,
                                                access_log=False, timeout_keep_alive=1, timeout_graceful_shutdown=3, log_level="warning"))
        worker = Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
        worker.start()

        def stop():
            server.should_exit = True
            worker.join(15)
            if worker.is_alive():
                raise RuntimeError("临时服务未按时退出。")

        stack.callback(stop)
        deadline = monotonic() + 10
        while not server.started:
            if not worker.is_alive() or monotonic() > deadline:
                raise RuntimeError("服务启动失败。")
            sleep(.05)
        pw = stack.enter_context(sync_playwright())
        browser = pw.chromium.launch(channel=channel)
        stack.callback(browser.close)
        payment = "银行 29 按支票日期 2025-01-10 至 2025-01-12 的付款金额"
        deposit = "银行 29 按存款日期 2025-01-10 至 2025-01-12 的存款单金额"
        context = browser.new_context(ignore_https_errors=True)
        page = context.new_page()
        stock = "货号 DEMO-01 在 W1 的可用库存是多少？"
        module_requests = []
        page.route("**/history.js", lambda route: module_requests.append(route))
        with page.expect_request(lambda req: req.url.endswith("/history.js")):
            page.goto(url, wait_until="commit")
        page.get_by_label("Your question").fill(stock)
        module_requests[0].continue_()
        expect(page.locator("#submit")).to_be_enabled()
        expect(page.get_by_label("Your question")).to_have_value(stock)
        page.unroute("**/history.js")
        def ask(question):
            page.get_by_label("Your question").fill(question)
            with page.expect_response(lambda res: res.url.endswith("/api/ask")) as event:
                page.get_by_role("button", name="Send", exact=True).click()
            response = event.value
            assert response.status == 200, response.status
            rid = response.headers["x-request-id"]
            expect(page.get_by_text(rid)).to_be_attached()
            entries = [json.loads(line) for line in audit.read_text(encoding="utf-8").splitlines()]
            entry, = [e for e in entries if e["id"] == rid]
            assert entry["status"] == 200
            return response.request.post_data_json, response.json()

        selector = page.get_by_role("combobox", name="Switch model")
        expect(selector).to_have_value("gpt-6.2-sol")
        expect(selector.locator("option")).to_have_count(5)
        expect(selector.locator("option[value='gpt-6-luna']")).to_have_count(1)
        selector.select_option("gpt-6-astra")
        payload, reply = ask(stock)
        expect(page.locator(".answer-text")).to_have_text(reply["message"])
        assert payload["model_profile"] == "gpt-6-astra"
        expect(page.get_by_text("12", exact=True)).to_be_visible()
        page.get_by_text("Calculation and sources").first.click()
        for label in ("Definition", "Bound values", "Units", "Complete result", "Sources"):
            expect(page.get_by_text(label, exact=True)).to_be_visible()
        expect(page.get_by_text("Available quantity", exact=True)).to_be_visible()
        page.get_by_role("button", name="中文", exact=True).click()
        expect(page.get_by_text("可用量", exact=True)).to_be_visible()
        page.reload()
        expect(page.get_by_text("可用量", exact=True)).to_be_visible()
        page.get_by_role("button", name="English", exact=True).click()
        expect(page.get_by_text("Available quantity", exact=True)).to_be_visible()
        expect(page.locator(".answer-text")).to_have_text(reply["message"])
        for question, field, raw, amount in (
            (payment, "payment_amount", "0.98", "0.98"),
            (deposit, "deposit_amount", "22.500006", "22.50"),
        ):
            _, result = ask(question)
            assert result["rows"][0][field] == raw
            expect(page.get_by_text(amount, exact=True)).to_be_visible()

        transcript = page.locator("#messages article")
        chats = page.locator("#threads .thread")
        expect(transcript).to_have_count(3)
        expect(chats).to_have_count(1)
        page.get_by_role("button", name="New query", exact=True).click()
        expect(transcript).to_have_count(0)
        sales = "今天到目前为止销售额是多少？"
        payload, _ = ask(sales)
        assert payload == {"question": sales, "model_profile": "gpt-6-astra"}
        payload, follow = ask("那昨天呢？")
        assert payload["previous_question"] == sales
        assert "昨天" in follow["effective_question"]
        expect(chats).to_have_count(2)
        expect(transcript).to_have_count(2)

        chats.filter(has_text=stock).click()
        expect(transcript).to_have_count(3)
        page.reload()
        expect(selector).to_have_value("gpt-6-astra")
        expect(transcript).to_have_count(3)
        expect(page.get_by_text("22.50", exact=True)).to_be_visible()
        payload, _ = ask(stock)
        assert payload["previous_question"] == deposit
        assert [(t["number"], t["question"]) for t in payload["earlier_questions"]] == [(1, stock), (2, payment)]
        expect(transcript).to_have_count(4)

        # Hold one answer while the user starts another chat. Its completion belongs to the original.
        held = []
        def hold(route):
            held.append(route)
        page.route("**/api/ask", hold)
        page.get_by_label("Your question").fill("延迟返回的提问")
        with page.expect_request(lambda req: req.url.endswith("/api/ask")):
            page.get_by_label("Your question").press("Enter")
        expect(page.get_by_text("Querying…", exact=True)).to_be_visible()
        page.get_by_role("button", name="New query", exact=True).click()
        expect(transcript).to_have_count(0)
        held[0].fulfill(status=200, json={"status": "answered", "message": "延迟到达的答复"})
        chats.filter(has_text=sales).click()
        expect(transcript).to_have_count(2)
        expect(page.get_by_text("延迟到达的答复")).to_have_count(0)
        chats.filter(has_text=stock).click()
        expect(page.get_by_text("延迟到达的答复")).to_be_visible()
        page.unroute("**/api/ask", hold)

        page.set_viewport_size({"width": 390, "height": 800})
        page.get_by_role("button", name="Conversations", exact=True).click()
        chats.filter(has_text=sales).click()
        expect(transcript).to_have_count(2)
        expect(page.locator("#sidebar")).to_be_hidden()
        assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")

        # Replay the persisted result shape from the sales ranking incident.
        # The following UPC request runs against the demo product master.
        page.set_viewport_size({"width": 1280, "height": 800})
        page.get_by_role("button", name="New query", exact=True).click()
        first = "今天卖得产品，哪个产品卖出去的金额最高？"
        ranking = dict(status="answered", intent="database.query", message="查到 1 条记录。", truncated=False,
                       query_plan={"outputs": [dict(field="dbo.invt_log.PROD_CD", aggregate="none",
                                                    math="none", label="商品号")]},
                       rows=[{"币种": "", "商品号": "SCAN-M", "折扣前销售额": "336.0000000"}])
        page.route("**/api/ask", lambda route: route.fulfill(json=ranking), times=1)
        page.get_by_label("Your question").fill(first)
        page.get_by_label("Your question").press("Enter")
        expect(page.get_by_text("SCAN-M", exact=True)).to_be_visible()
        page.reload()
        expect(page.get_by_text("SCAN-M", exact=True)).to_be_visible()
        followup = "它的UPC号码是什么？"
        payload, result = ask(followup)
        assert payload == {"question": followup, "previous_question": first, "previous_product": "SCAN-M",
                           "previous_answer": ranking["message"] + "\nReturned row examples: product=SCAN-M",
                           "model_profile": "gpt-6-astra"}
        assert result["rows"] == [{"product": "SCAN-M", "barcode": "001234567890"}]
        expect(page.get_by_text("001234567890", exact=True)).to_be_visible()
        for ambiguous in (dict(ranking, rows=[{"商品号": "SCAN-M"}, {"商品号": "A-PACK"}]),
                          dict(ranking, truncated=True), dict(ranking, rows=[])):
            page.route("**/api/ask", lambda route: route.fulfill(json=ambiguous), times=1)
            page.get_by_label("Your question").fill(first)
            with page.expect_response(lambda res: res.url.endswith("/api/ask")):
                page.get_by_label("Your question").press("Enter")
            # A locally answered question lets us inspect the outgoing context without a model.
            payload, _ = ask(stock)
            assert "previous_product" not in payload
        # Reopen an old ranking that said "today" and drill down using its actual invoice date.
        page.get_by_role("button", name="New query", exact=True).click()
        ranked_question = "今天卖得最多的产品是哪个"
        rank_day = dict(field="invoice_day", op="eq", value="2025-01-11")
        rank = dict(status="answered", intent="analysis.invoiced_sales", message="开票数量第一名", truncated=False,
                    query_plan=dict(groups=["product", "unit"], filters=[rank_day], limit=1),
                    rows=[dict(product="DEMO-A", unit="PC", sum_invoiced_qty=9)])
        page.route("**/api/ask", lambda route: route.fulfill(json=rank), times=1)
        page.get_by_label("Your question").fill(ranked_question)
        page.get_by_label("Your question").press("Enter")
        expect(page.get_by_text("DEMO-A", exact=True)).to_be_visible()
        page.reload()
        expect(page.get_by_text("DEMO-A", exact=True)).to_be_visible()
        payload, result = ask("是哪些订单卖的")
        assert payload["previous_product"] == "DEMO-A"
        assert payload["previous_sales_filters"] == [rank_day, dict(field="unit", op="eq", value="PC")]
        assert [(r["order_no"], r["sum_invoiced_qty"]) for r in result["rows"]] == [(7101, 5), (7102, 4)]
        expect(page.get_by_text("7102", exact=True)).to_be_visible()
        selector.select_option("gpt-6-luna")
        resolved = "订单号 7102 对应的客户是谁？"
        page.route("**/api/ask", lambda route: route.fulfill(json=dict(status="unsupported",
                   message="测试查询范围", effective_question=resolved)), times=1)
        page.get_by_label("Your question").fill("第二张的客户是谁？")
        with page.expect_request(lambda req: req.url.endswith("/api/ask")) as sent:
            page.get_by_label("Your question").press("Enter")
        ordinal = sent.value.post_data_json
        assert ordinal["model_profile"] == "gpt-6-luna"
        assert ordinal["previous_row"]["ids"]["order_no"] == "7102" and ordinal["previous_row"]["position"] == 2
        assert ordinal["previous_row"]["subject"] == "order_no"
        assert ordinal["earlier_questions"][0]["ids"] == {"product": "DEMO-A"}
        expect(page.get_by_text("Resolved question · " + resolved, exact=True)).to_be_visible()
        page.reload()
        payload, _ = ask(stock)
        assert payload["previous_question"] == resolved
        page.get_by_role("button", name="New query", exact=True).click()
        payload, _ = ask(stock)
        assert payload == {"question": stock, "model_profile": "gpt-6-luna"}
        page.get_by_role("button", name="New query", exact=True).click()
        ask("收货批次 7001 有哪些商品？")
        ask("货号 A-PACK 的UPC号码是什么？")
        payload, missing = ask("回到第一问的第五行，那张采购单还有哪些商品未到？")
        assert payload["previous_row"] == {"position": 5, "ids": {}, "question_number": 1}
        assert missing["status"] == "clarify" and "第 1 问" in missing["message"]
        page.route("**/api/ask", lambda route: route.fulfill(json=dict(status="answered", message="已选中历史行")), times=1)
        page.get_by_label("Your question").fill("回到第一问的最后一行，那张采购单还有哪些商品未到？")
        with page.expect_request(lambda req: req.url.endswith("/api/ask")) as sent:
            page.get_by_label("Your question").press("Enter")
        selected = sent.value.post_data_json["previous_row"]
        assert (selected["question_number"], selected["position"]) == (1, 2)
        assert selected["ids"]["purchase_no"] == "00007890" and selected["ids"]["batch_no"] == "7001"
        page.get_by_role("button", name="New query", exact=True).click()
        page.route("**/api/ask", lambda route: route.fulfill(json=rank), times=1)
        page.get_by_label("Your question").fill(ranked_question)
        page.get_by_label("Your question").press("Enter")
        expect(page.get_by_text("DEMO-A", exact=True)).to_be_visible()
        _, buyers = ask("都有哪些客人买这个")
        assert buyers["rows"] == [{"customer": "ANALYSIS"}]
        page.reload()
        payload, amounts = ask("他们分别买了多少")
        assert payload["previous_product"] == "DEMO-A"
        assert "customer=ANALYSIS" in payload["previous_answer"]
        assert payload["previous_sales_groups"] == ["customer"]
        assert amounts["rows"] == [dict(customer="ANALYSIS", product="DEMO-A", unit="PC", sum_invoiced_qty=9)]
        page.get_by_role("button", name="New query", exact=True).click()
        original_message = "共两条记录。\n客户名称按原文显示。"
        paged = dict(language="zh", status="answered", intent="database.query", message=original_message,
                     rows=[{"customer_name": "张先生"}], truncated=True, next_cursor="test-cursor")
        page.route("**/api/ask", lambda route: route.fulfill(json=paged), times=1)
        page.route("**/api/more", lambda route: route.fulfill(json=dict(
            rows=[{"customer_name": "李女士"}], truncated=False, next_cursor=None)), times=1)
        page.get_by_label("Your question").fill("列出客户")
        page.get_by_label("Your question").press("Enter")
        expect(page.get_by_role("columnheader", name="Customer name")).to_be_visible()
        page.get_by_role("button", name="Load more records").click()
        expect(page.get_by_text("Loaded 2 records.")).to_be_visible()
        page.reload()
        expect(page.get_by_text("李女士")).to_be_visible()
        assert page.locator(".answer-text").text_content() == original_message
        expect(page.get_by_text("Loaded 2 records.")).to_be_visible()
        # Two conversations start with the stock question, one for each selected model.
        stock_threads = chats.filter(has_text=stock)
        expect(stock_threads).to_have_count(2)
        ids = stock_threads.evaluate_all("buttons => buttons.map(b => b.dataset.thread).sort()")
        assert len(set(ids)) == 2
        check_remove(page, context, url)
        expect(stock_threads).to_have_count(2)
        assert stock_threads.evaluate_all("buttons => buttons.map(b => b.dataset.thread).sort()") == ids
        context.close()
        print(f"PASS {url} | stock/payment/deposit, conversations, persistence, follow-ups, late replies and mobile")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=0)
    parser.add_argument("--channel", default="msedge", help="Installed Chromium browser channel")
    args = parser.parse_args()
    run(args.host, args.port, args.channel)
