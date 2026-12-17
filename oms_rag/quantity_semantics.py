"""Comparison polarity shared by registered receipt and invoice-line rules."""
import re


QUANTITY_TERM = r"(?:数量|实收量|收货量|\b(?:received\s+)?(?:quantity|quantities|qty)\b)"
NEGATED_GREATER_THAN_ZERO = (
    r"(?:(?:不|未|没(?:有)?)(?:曾)?\s*(?:大于|超过|高于)\s*(?:0|零)(?![\d.])|"
    r"\b(?:not|never|(?:is|are|was|were|do|does|did)n['’]t|cannot|can't)\s+(?:be\s+)?"
    r"(?:above|greater\s+than|exceed(?:s|ed|ing)?)\s+(?:zero|0)\b)"
)
# Both orders occur in ordinary comparison clauses. The noun binds negation to
# quantity, so a missing/unfilled identifier alone does not negate a quantity test.
NONPOSITIVE_QUANTITY_COMPARISON = re.compile(
    QUANTITY_TERM + r"[^，。；,;!?]{0,32}?" + NEGATED_GREATER_THAN_ZERO + r"|"
    + NEGATED_GREATER_THAN_ZERO + r"[^，。；,;!?]{0,16}?" + QUANTITY_TERM, re.I)
