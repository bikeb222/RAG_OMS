"""Extract an optional file request while preserving the business question."""
from dataclasses import dataclass
import re
from typing import Literal
import unicodedata


@dataclass(frozen=True)
class DownloadRequest:
    question: str
    format: Literal["xlsx", "pdf"]


FORMAT = r"(?:pdf|excel|xlsx)(?:\s*(?:格式|文件|表格))?|电子表格|表格"
LEADING = re.compile(r"^(?:(?:请|帮我|麻烦|给我|把)\s*)*(?:下载|导出|保存|生成)(?!\s*(?:次数|量|价))\s*(?:一份)?"
                     r"|^(?:please\s+)?(?:download|export|save)\b(?!\s+(?:price|volume|count)\b)\s*", re.I)
TRAILING = re.compile(rf"(?:(?:导出|下载|保存|另存)[成为])\s*(?={FORMAT})", re.I)
SUFFIX = re.compile(rf"\s*(?:\b(?:as|to|in)\s+|[的成为]\s*)?\(?\s*(?P<fmt>{FORMAT})\s*\)?[。.!！?？\s]*$", re.I)


def parse_download(question: str) -> DownloadRequest | None:
    text = unicodedata.normalize("NFKC", question).strip()
    lead = LEADING.match(text)
    if lead:
        text = text[lead.end():]
    elif tail := TRAILING.search(text):
        text = re.sub(r"^(?:(?:请|帮我|麻烦|给我|把)\s*)+", "", text[:tail.start()]) + text[tail.end():]
    else:
        return None
    fmt = "xlsx"
    if suffix := SUFFIX.search(text):
        if suffix["fmt"].lower().startswith("pdf"):
            fmt = "pdf"
        text = text[:suffix.start()]
    text = text.strip(" ，,。.")
    return DownloadRequest(text, fmt) if text else None
