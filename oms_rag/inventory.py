"""Resolve a product's available-stock scope before selecting a database query."""
import re
import unicodedata

from .plan_validation import validate_model_plan
from .planner import Decision, Plan, WAREHOUSE_SCOPE, warehouse_code

SCOPE_ZH = "请明确库存范围：全仓、详情页 W1/W2/W6 合计，或指定一个仓号。"
SCOPE_EN = "Which warehouse scope should I use: all warehouses, the product detail total (W1/W2/W6), or a specific warehouse?"
SUBJECT = re.compile(
    r"(?:(?:货号|产品编号|商品编号|商品|(?<![a-z0-9])(?:sku|item|product)(?:\s+(?:code|number))?\b)"
    r"\s*[:#]?\s*(?P<labelled>[A-Z0-9][A-Z0-9._/-]*)"
    r"|(?<![a-z0-9._/-])(?P<bare>[A-Z]+[-_./][A-Z0-9][A-Z0-9._/-]*))", re.I | re.ASCII)
METRIC = re.compile(r"可用(?:库存|数量|量|数)?|可售库存|available (?:inventory|stock|quantity)|"
                    r"(?:inventory|stock) (?:is )?available|\bavailability\b", re.I)
# Only discard presentation words. A warehouse, date, second item or other condition must survive.
SIMPLE = re.compile(r"能不能|替我|麻烦|帮我|请问|请|看看|看眼|看一下|看下|查一下|查询|库存|"
                    r"给我|目前|现在|总共|一共|还有|能有|有多少|多少|是|有|的|吧|呢|"
                    r"\b(?:how|much|many|what|is|the|do|we|have|for|of|our|its|please|show|me|"
                    r"tell|check|current|currently|there|left|in|total|units|what's)\b|[\s,，。.!！?？'’]+", re.I)


def product_subject(question):
    text = unicodedata.normalize("NFKC", question).strip().rstrip("?.!。")
    matches = list(SUBJECT.finditer(text))
    if len(matches) == 1:
        match = matches[0]
        return match["labelled"] or match["bare"], text[:match.start()] + " " + text[match.end():]
    return None, text


def unscoped_item(question):
    item, rest = product_subject(question)
    if item and (METRIC.search(rest) or "库存" in rest) and not SIMPLE.sub("", METRIC.sub(" ", rest)):
        return item
    return None


def reviewed_stock(question, hits):
    """Reuse the fixed planner's full-question validation for colloquial, explicitly scoped queries."""
    item, rest = product_subject(question)
    if not item or not METRIC.search(rest) or len(item) > 21:
        return None
    warehouses = re.findall(WAREHOUSE_SCOPE, rest, flags=re.I)
    for card in hits:
        if card.id not in {"inventory.all", "inventory.detail", "inventory.warehouse"}:
            continue
        if card.id == "inventory.warehouse" and len(warehouses) != 1:
            continue
        warehouse = warehouses[0] if card.id == "inventory.warehouse" else None
        try:
            plan = Plan(card.id, item, warehouse)
            if validate_model_plan(question, item, plan) is None:
                return Decision("ready", card.title, plan, card)
        except ValueError:
            continue
    return None


def resolve_stock_scope(question, previous):
    item = unscoped_item(previous)
    if not item:
        return None
    scope = unicodedata.normalize("NFKC", question).strip().rstrip(".?。!").strip()
    scope = re.sub(r"^(?:只看|只查|就看|only\s+|just\s+)", "", scope, flags=re.I).strip()
    en = not re.search(r"[\u3400-\u9fff]", question)
    if re.fullmatch(r"全仓|所有仓库?|全部仓库?|all warehouses", scope, re.I):
        return f"available stock for SKU {item} across all warehouses" if en else f"货号 {item} 的全仓可用库存"
    if re.fullmatch(r"(?:商品)?详情页|(?:the )?product detail page|W1/W2/W6", scope, re.I):
        return f"available stock for SKU {item} on the product detail page" if en else f"货号 {item} 的详情页可用库存"
    if re.fullmatch(WAREHOUSE_SCOPE, scope, re.I):
        code = warehouse_code(scope)
        return f"available stock for SKU {item} in warehouse {code}" if en else f"货号 {item} 在仓号 {code} 的可用库存"
    return None
