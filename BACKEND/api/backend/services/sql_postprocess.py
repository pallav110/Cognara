"""
SQL post-processing for PostgreSQL identifier compatibility.

The source data was migrated from MongoDB, so many columns kept their original
mixed-case (camelCase / PascalCase) names, e.g. ``orderTotalPrice``, ``createdAt``.
PostgreSQL folds *unquoted* identifiers to lower-case, so a query like
``SELECT AVG(orderTotalPrice) ...`` fails with
``column "ordertotalprice" does not exist``. Wrapping the identifier in double
quotes (``"orderTotalPrice"``) preserves the case and makes the query run.

Primary handling lives in the SQL-generation prompt (the model is told to quote
mixed-case identifiers for PostgreSQL). This module is a **deterministic safety
net** that runs immediately before execution to catch any identifier the model
left unquoted.

It is intentionally idempotent and conservative:
  - It is a tokenizer-based rewriter, not a naive ``replace``: it never touches
    text inside string literals, comments, or already-quoted identifiers, and
    never matches a substring of a larger identifier (``orderTotalPriceUSD`` is
    left alone).
  - Because already-quoted identifiers are protected, running this *after* the
    model has already quoted a column is a no-op — it can only ever add quotes
    to a still-bare known column, so it cannot introduce new errors.
"""
from __future__ import annotations

import re
from typing import Iterable, Mapping, Optional, Sequence, Set

# Baseline list of mixed-case columns that require quoting in PostgreSQL.
# Safety net for the known `spxcommerce_order_orders` table; at runtime we also
# derive the set from the live schema (see `collect_quotable_columns`).
KNOWN_CAMELCASE_COLUMNS: frozenset[str] = frozenset(
    {
        "couponInfo",
        "cartId",
        "orderConfirmation",
        "orderBy",
        "paymentType",
        "isDeleted",
        "isOrderCancelled",
        "buyNow",
        "isExchangeOrder",
        "shipmentCount",
        "orderId",
        "userId",
        "totalQuantity",
        "paymentMode",
        "platformFee",
        "finalPrice",
        "orderTotalSellingPrice",
        "orderTotalPrice",
        "orderShippingCost",
        "orderStatus",
        "createdAt",
        "updatedAt",
        "UserOrderId",
        "orderShippingId",
        "paymentId",
        "orignalOrderId",
    }
)

# Single-pass tokenizer. Alternatives are tried in order, so a region that is a
# string literal / comment / quoted identifier is consumed *as a unit* and the
# bare-identifier branch never sees the text inside it.
#   - dquote : "..."        already-quoted identifier (PostgreSQL, "" escapes ")
#   - squote : '...'        single-quoted string literal ('' escapes ')
#   - line   : -- ...       line comment
#   - block  : /* ... */    block comment
#   - ident  : foo_bar1     a bare (unquoted) SQL identifier
_TOKEN_RE = re.compile(
    r"""
      (?P<dquote> "(?:[^"]|"")*" )
    | (?P<squote> '(?:[^']|'')*' )
    | (?P<line>   --[^\n]* )
    | (?P<block>  /\*.*?\*/ )
    | (?P<ident>  [A-Za-z_][A-Za-z0-9_$]* )
    """,
    re.VERBOSE | re.DOTALL,
)


def needs_quoting(identifier: str) -> bool:
    """True when a PostgreSQL identifier must be quoted to preserve its name.

    Unquoted identifiers are folded to lower-case, so an identifier needs quoting
    only when it contains an upper-case letter (i.e. it is not already all
    lower-case). All-lowercase columns such as ``items`` or ``__v`` are left alone.
    """
    return bool(identifier) and identifier != identifier.lower()


def quote_identifiers(sql: str, identifiers: Iterable[str]) -> str:
    """Wrap each occurrence of the given identifiers in double quotes.

    Only whole bare identifiers that exactly match (case-sensitively) one of
    ``identifiers`` are wrapped. Text inside string literals, comments, and
    already-quoted identifiers is left untouched, as are identifiers that are
    only a substring of a longer identifier. Idempotent: re-running on output
    that is already quoted changes nothing.

    Args:
        sql: The SQL string to rewrite.
        identifiers: Column names that must be quoted (e.g. camelCase columns).

    Returns:
        The SQL with matching identifiers wrapped in double quotes. All other
        text is preserved byte-for-byte.
    """
    targets = {ident for ident in identifiers if ident}
    if not sql or not targets:
        return sql

    def _replace(match: "re.Match[str]") -> str:
        ident = match.group("ident")
        if ident is not None and ident in targets:
            return f'"{ident}"'
        # Protected region (string/comment/quoted ident) or a non-target
        # identifier: return the matched text exactly as it was.
        return match.group(0)

    return _TOKEN_RE.sub(_replace, sql)


def collect_quotable_columns(
    column_context: Optional[Mapping[str, Sequence[str]]] = None,
    extra_columns: Optional[Iterable[str]] = None,
) -> Set[str]:
    """Build the set of columns that should be quoted for a query.

    Combines the known baseline (`KNOWN_CAMELCASE_COLUMNS`) with any mixed-case
    columns discovered in the live schema (``column_context`` is
    ``{table_name: [col, ...]}``), plus any explicitly supplied ``extra_columns``.
    Only columns that actually require quoting (mixed-case) are included, so
    lower-case columns and table names are never affected.
    """
    columns: Set[str] = {c for c in KNOWN_CAMELCASE_COLUMNS if needs_quoting(c)}

    if column_context:
        for cols in column_context.values():
            for col in cols or []:
                if isinstance(col, str) and needs_quoting(col):
                    columns.add(col)

    if extra_columns:
        for col in extra_columns:
            if isinstance(col, str) and needs_quoting(col):
                columns.add(col)

    return columns


def postprocess_sql(
    sql: str,
    column_context: Optional[Mapping[str, Sequence[str]]] = None,
    extra_columns: Optional[Iterable[str]] = None,
) -> str:
    """Final pre-execution safety pass: quote any still-bare mixed-case columns.

    Safe to call on any SQL string; returns the input unchanged when there is
    nothing to quote (including SQL the model already quoted correctly).
    """
    if not sql:
        return sql
    targets = collect_quotable_columns(column_context, extra_columns)
    return quote_identifiers(sql, targets)
