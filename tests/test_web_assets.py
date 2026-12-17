import json
from pathlib import Path
import shutil
import subprocess
import unittest

RESULTS = Path(__file__).resolve().parents[1] / "oms_rag" / "web_assets" / "results.js"


@unittest.skipUnless(shutil.which("node"), "Node.js is required to run the browser module")
class ResultFormatTests(unittest.TestCase):
    def test_display_quantities_money_and_identifiers(self):
        script = f"""
import {{resultFormatter}} from {json.dumps(RESULTS.as_uri())};
import assert from 'node:assert/strict';
const display = resultFormatter({{}});
assert.equal(display('sum_on_hand', '101830.000000'), '101830');
assert.equal(display('available_qty', '2.500000'), '2.50');
assert.equal(display('available_qty', '-0.004'), '0.00');
assert.equal(display('sales_amount', 15), '15.00');
assert.equal(display('sum_invoice_balance', '9007199254740993.005000'), '9007199254740993.01');
assert.equal(display('count_distinct_order_amount', 3), '3');
assert.equal(display('product', '001.2300'), '001.2300');
assert.equal(display('sales_amount', null), '—');
const typed = resultFormatter({{column_types: {{stock: 'decimal', code: 'varchar', paid: 'money'}}}});
assert.equal(typed('stock', '1.990000'), '1.99');
assert.equal(typed('code', '00123'), '00123');
assert.equal(typed('paid', '3'), '3.00');
"""
        subprocess.run(["node", "--input-type=module", "-e", script], check=True, timeout=30)


@unittest.skipUnless(shutil.which("node"), "Node.js is required to run the browser module")
class DownloadDecisionTests(unittest.TestCase):
    def test_only_current_question_controls_download_options(self):
        script = f"""
import {{offersDownload}} from {json.dumps(RESULTS.as_uri())};
import assert from 'node:assert/strict';
const data = {{export_id: 'token', download: 'xlsx', effective_question: '导出库存'}};
for (const question of ['请下载今天的订单', '把库存导出', '保存为 PDF', 'Save as Excel',
                        'Please DOWNLOAD the results', 'Export yesterday’s sales']) {{
  assert.ok(offersDownload({{question, data}}), question);
  assert.ok(!offersDownload({{question, data: {{}}}}));
}}
for (const question of ['今天的库存是多少？', '那昨天呢？', 'Show stock', 'Saved orders',
                        'export volume', '下载次数', '不用下载', "Don't export this"]) {{
  assert.ok(!offersDownload({{question, data}}), question);
}}
"""
        subprocess.run(["node", "--input-type=module", "-e", script], check=True, timeout=30)


if __name__ == "__main__":
    unittest.main()
