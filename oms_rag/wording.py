"""Common input slips corrected only for local rule matching."""
import re
from unicodedata import normalize


TYPO_FIXES = {
    "库纯": "库存",  # 库存中的“存”误选成“纯”的输入法错字。
    "支漂": "支票",  # 支票中的“票”误选成近音字“漂”。
    "positve": "positive",  # positive 漏掉第二个 i 的常见拼写错误。
    "inclduing": "including",  # including 的 u、d 字母顺序颠倒。
    "inlcuding": "including",  # including 的 c、l 字母顺序颠倒。
    "块照": "快照",  # 快照中的“快”误选成同音字“块”。
    "missng": "missing",  # missing 漏掉第二个 i 的拼写错误。
    "货好": "货号",  # 货号中的“号”误选成同音字“好”。
    "headres": "headers",  # headers 的 e、r 字母顺序颠倒。
    "英稳": "英文",  # 英文中的“文”误选成近音字“稳”。
    "databse": "database",  # database 漏掉 b 后的 a 的拼写错误。
    "销售定单": "销售订单",  # 销售订单中的“订”误选成同音字“定”。
    "diffrent": "different",  # different 漏掉 r 前的 e 的拼写错误。
    "invocied": "invoiced",  # invoiced 的 i、c 字母顺序颠倒。
    "商呂": "商品",  # 商品中的“品”误输成形近字“呂”。
    "组和": "组合",  # 组合中的“合”误选成同音字“和”。
    "triming": "trimming",  # trimming 漏掉双写 m 的拼写错误。
    "开漂": "开票",  # 开票中的“票”误选成近音字“漂”。
    "chrage": "charge",  # charge 的 a、r 字母顺序颠倒。
    "条马": "条码",  # 条码中的“码”误选成同音字“马”。
    "常归": "常规",  # 常规中的“规”误选成同音字“归”。
    "缓寸": "缓存",  # 缓存中的“存”误选成近音字“寸”。
    "numbr": "number",  # number 漏掉 e 的拼写错误。
    "字断": "字段",  # 字段中的“段”误选成同音字“断”。
    "受款": "收款",  # 杂项收款中的“收”误选成近音字“受”。
}


# Correct words can overlap a two-character typo, e.g. 分组和排序 or 这货好卖.
_CORRECT_WORDS = re.compile(r"(分组|小组|每组|各组|好[卖用看多像久吃喝]|马路|归[档纳还类零]|断[言句点行开]|受款人)")


def rule_text(question: str) -> str:
    """Normalize wording for rules; callers retain the original question for models."""
    parts = _CORRECT_WORDS.split(normalize("NFKC", question))
    for index in range(0, len(parts), 2):
        text = parts[index]
        for typo, corrected in TYPO_FIXES.items():
            if typo.isascii():
                # ASCII code fragments joined by _, dot, slash or hyphen are literal IDs.
                # A final sentence period is punctuation, rather than a connected code.
                pattern = rf"(?<![A-Za-z0-9_./-]){re.escape(typo)}(?![A-Za-z0-9_/-]|\.[A-Za-z0-9_./-])"
                text = re.sub(pattern, corrected, text, flags=re.I | re.ASCII)
            else:
                text = text.replace(typo, corrected)
        parts[index] = text
    return "".join(parts)
