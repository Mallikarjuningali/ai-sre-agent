"""
=========================================================
AI SRE AGENT
Module : Log Insights Query (filter-condition validator + skeleton)
Purpose:
    The security boundary for the Gemini-generated CloudWatch Logs
    Insights query used by the optional Log Investigation feature (see
    api/log_investigation_manager.py). Gemini is NEVER allowed to write
    a whole query, choose a log group, or set a time range/row limit -
    it only ever proposes the condition inside one `filter` stage, and
    that proposal is validated here, against a strict allowlist, before
    it is ever sent to AWS. Everything else in the query (fields/sort/
    limit, and the log group + time range the boto3 call itself uses)
    is built by this code, from values it already trusts.

    validate_filter_expression() parses the proposed condition with a
    small hand-written recursive-descent parser (deliberately not a
    single catch-all regex, which is easy to get subtly wrong in a
    security-relevant validator) against this grammar:

        expr       := term (("and" | "or") term)*
        term       := "not"? ( "(" expr ")" | comparison )
        comparison := "@message" operator STRING
        operator   := "like" | "not like" | "=" | "!="
        STRING     := a single- or double-quoted literal

    Deliberately excluded, even though CloudWatch Logs Insights itself
    supports them:
      - The pipe character "|" - how Insights chains additional query
        stages (stats/sort/limit/fields/...); if this were allowed, a
        generated string could silently widen the query (e.g. append its
        own "| limit 50000") far past what LOG_INSIGHTS_QUERY_LIMIT and
        the fixed skeleton intend.
      - Regex matching ("like /pattern/") - only quoted string literals
        are allowed, never a regex literal, so there is no possibility
        of a pathological/expensive pattern reaching AWS.
      - Any field reference other than @message - @timestamp/@ptr/etc.
        are never meaningful for what Gemini is asked to propose, and
        excluding them keeps the grammar's surface area minimal.

    A proposal that fails validation (for any reason, including Gemini
    returning something malformed or evasive) is never used - the caller
    falls back to build_fallback_filter(), a deterministic, Gemini-free
    construction from the existing literal relevance tokens (see
    context/log_evidence_builder.py::relevance_tokens_for_report) - the
    system never runs an unvalidated string against AWS, and a bad
    proposal degrades gracefully rather than failing the investigation.
=========================================================
"""

import re
from typing import List, Optional

from config.settings import LOG_INSIGHTS_QUERY_LIMIT, LOG_QUERY_FILTER_MAX_LENGTH

ALLOWED_FIELDS = ("@message",)

_KEYWORDS = {"and", "or", "not", "like", "in"}

_TOKEN_RE = re.compile(
    r'(?P<LPAREN>\()'
    r'|(?P<RPAREN>\))'
    r'|(?P<STRING>"(?:[^"\\]|\\.)*"|\'(?:[^\'\\]|\\.)*\')'
    r'|(?P<FIELD>@[A-Za-z_]+)'
    r'|(?P<WORD>[A-Za-z]+)'
    r'|(?P<NE>!=)'
    r'|(?P<EQ>=)'
)


class FilterValidationError(Exception):
    """A proposed filter condition failed validation - caller must fall
    back to build_fallback_filter(), never use the rejected string."""


def _tokenize(expression: str):
    tokens = []
    pos = 0
    length = len(expression)

    while pos < length:
        char = expression[pos]
        if char.isspace():
            pos += 1
            continue

        match = _TOKEN_RE.match(expression, pos)
        if not match:
            raise FilterValidationError(f"Unrecognized character {char!r} at position {pos}.")

        kind = match.lastgroup
        text = match.group(kind)

        if kind == "WORD" and text.lower() not in _KEYWORDS:
            raise FilterValidationError(f"Unrecognized word {text!r}.")
        if kind == "FIELD" and text not in ALLOWED_FIELDS:
            raise FilterValidationError(f"Field {text!r} is not allowed - only @message may be referenced.")

        tokens.append((kind, text))
        pos = match.end()

    return tokens


class _Parser:
    """Recursive-descent parser over the grammar in this module's
    docstring - raises FilterValidationError on anything that doesn't
    match it exactly; never silently accepts a partial parse."""

    def __init__(self, tokens):
        self.tokens = tokens
        self.pos = 0

    def _peek(self):
        return self.tokens[self.pos] if self.pos < len(self.tokens) else (None, None)

    def _advance(self):
        token = self._peek()
        self.pos += 1
        return token

    def _consume_word(self, *words):
        kind, text = self._peek()
        if kind == "WORD" and text.lower() in words:
            self._advance()
            return text.lower()
        return None

    def parse_expr(self):
        self.parse_term()
        while self._consume_word("and", "or"):
            self.parse_term()

    def parse_term(self):
        self._consume_word("not")
        kind, _ = self._peek()
        if kind == "LPAREN":
            self._advance()
            self.parse_expr()
            kind2, _ = self._advance()
            if kind2 != "RPAREN":
                raise FilterValidationError("Expected a closing parenthesis.")
        else:
            self.parse_comparison()

    def parse_comparison(self):
        kind, _ = self._advance()
        if kind != "FIELD":
            raise FilterValidationError("Expected a field reference (@message).")

        if self._consume_word("not"):
            if not self._consume_word("like"):
                raise FilterValidationError("Expected 'like' after 'not'.")
        elif self._consume_word("like") or self._consume_word("in"):
            pass
        else:
            kind2, _ = self._advance()
            if kind2 not in ("EQ", "NE"):
                raise FilterValidationError("Expected a comparison operator (like/not like/=/!=).")

        kind3, _ = self._advance()
        if kind3 != "STRING":
            raise FilterValidationError("Expected a quoted string literal.")

    def finished(self) -> bool:
        return self.pos >= len(self.tokens)


def validate_filter_expression(expression: Optional[str]) -> str:
    """Returns the validated, trimmed expression unchanged if it parses
    against the grammar above - raises FilterValidationError otherwise.
    Never modifies or "repairs" the expression; a condition that isn't
    already exactly safe is rejected outright, not patched."""

    if expression is None or not expression.strip():
        raise FilterValidationError("Filter expression is empty.")

    expression = expression.strip()

    if len(expression) > LOG_QUERY_FILTER_MAX_LENGTH:
        raise FilterValidationError(
            f"Filter expression exceeds the maximum allowed length ({LOG_QUERY_FILTER_MAX_LENGTH})."
        )

    if "|" in expression:
        raise FilterValidationError("Filter expression must not contain '|' (query-stage chaining).")

    parser = _Parser(_tokenize(expression))
    parser.parse_expr()
    if not parser.finished():
        raise FilterValidationError("Unexpected trailing content after a complete filter expression.")

    return expression


def _escape_literal(token: str) -> str:
    return token.replace("\\", "\\\\").replace('"', '\\"')


def build_query(filter_expression: str, log_stream: Optional[str] = None) -> str:
    """The fixed Logs Insights query skeleton - filter_expression is the
    ONLY part Gemini ever influences (and only once it has passed
    validate_filter_expression() above); fields/sort/limit are always
    exactly this, under this code's own control.

    log_stream, when given, adds a SECOND filter stage scoping the query
    to exactly that stream (`@logStream = "..."`) - this is information
    the calling code already discovered (collector/logs.py's own
    instance-named-stream discovery), never something Gemini supplies
    or influences, so it is safe to embed directly without going through
    validate_filter_expression(). Without it, a query would search the
    WHOLE log group, which could mix in unrelated instances' log lines
    sharing that group - this keeps the existing "investigate exactly
    this one resource" scoping intact."""

    stream_stage = f'| filter @logStream = "{_escape_literal(log_stream)}"\n' if log_stream else ""

    return (
        "fields @timestamp, @message\n"
        f"{stream_stage}"
        f"| filter {filter_expression}\n"
        "| sort @timestamp asc\n"
        f"| limit {LOG_INSIGHTS_QUERY_LIMIT}"
    )


def build_fallback_filter(tokens: List[str]) -> Optional[str]:
    """A safe, deterministic `@message like "..."` OR-chain built
    directly from literal relevance tokens - never passes through
    Gemini or validate_filter_expression() at all, since every clause is
    constructed by this code from strings already trusted elsewhere
    (context/log_evidence_builder.py's own keyword tables). Used when
    Gemini's proposal fails validation, or the query-generation Gemini
    call itself fails. Returns None if there are no tokens to build
    from - callers should treat that the same as "no server-side filter
    possible," not an error."""

    if not tokens:
        return None

    clauses = [f'@message like "{_escape_literal(token)}"' for token in tokens[:20]]
    return " or ".join(clauses)
