"""Read-only, bounded retrieval operations for the mail archive."""
from __future__ import annotations

import difflib
import re
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from typing import Any

import psycopg
from psycopg.rows import dict_row

PRODUCT_ALIASES = {
    "dishwasher": ("dishwasher", "dish washer", "diswasher"),
    "washing machine": ("washing machine", "washer", "clothes washer"),
    "refrigerator": ("refrigerator", "fridge"),
}
TRANSACTION_TERMS = (
    "receipt", "invoice", "order confirmation", "purchase confirmation",
    "payment received", "amount paid",
)
MAX_RESULTS = 100
MAX_BODY_CHARS = 100_000
MAX_ATTACHMENT_CHARS = 100_000


def _iso(value: Any) -> Any:
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    if isinstance(value, Decimal):
        return float(value)
    return value


def _rows(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [{key: _iso(value) for key, value in row.items()} for row in rows]


def _web_query(terms: tuple[str, ...] | list[str]) -> str:
    return " OR ".join(f'"{term}"' if " " in term else term for term in terms)


def expand_product_terms(product: str) -> tuple[str, ...]:
    """Expand known product names and tolerate a close misspelling."""
    normalized = re.sub(r"\s+", " ", product.strip().lower())
    if not normalized:
        raise ValueError("product must not be empty")
    if normalized in PRODUCT_ALIASES:
        return PRODUCT_ALIASES[normalized]
    for canonical, aliases in PRODUCT_ALIASES.items():
        candidates = (canonical,) + aliases
        if any(difflib.SequenceMatcher(None, normalized, value).ratio() >= 0.84 for value in candidates):
            return aliases
    return (normalized,)


@dataclass(frozen=True)
class SearchOptions:
    after: date | None = None
    before: date | None = None
    sender: str | None = None
    has_attachments: bool | None = None
    limit: int = 25

    def bounded_limit(self) -> int:
        return max(1, min(self.limit, MAX_RESULTS))


class MailRepository:
    """Small query surface used by MCP; callers cannot submit SQL."""

    def __init__(self, dsn: str):
        if not dsn:
            raise ValueError("MAIL_ARCHIVE_DSN is required")
        self.dsn = dsn

    def _connect(self) -> psycopg.Connection:
        return psycopg.connect(self.dsn, row_factory=dict_row)

    @staticmethod
    def _secure(cur: psycopg.Cursor) -> None:
        cur.execute("SET TRANSACTION READ ONLY")
        cur.execute("SET LOCAL statement_timeout = '20s'")
        cur.execute("SET LOCAL lock_timeout = '2s'")

    def search_mail(self, query: str, options: SearchOptions) -> list[dict[str, Any]]:
        query = query.strip()
        if not query:
            raise ValueError("query must not be empty")
        sql = """
        WITH attachment_hits AS (
            SELECT message_id,
                   max(ts_rank_cd(search_document, websearch_to_tsquery('english', %(query)s))) AS rank,
                   array_agg(filename ORDER BY filename) FILTER (WHERE filename IS NOT NULL) AS filenames
            FROM attachments
            WHERE search_document @@ websearch_to_tsquery('english', %(query)s)
            GROUP BY message_id
        )
        SELECT m.id AS message_id, m.sent_at, m.subject, m.snippet,
               coalesce(from_people.people, '') AS sender,
               coalesce(ah.filenames, ARRAY[]::text[]) AS attachment_names,
               round((ts_rank_cd(m.search_document, websearch_to_tsquery('english', %(query)s))
                     + coalesce(ah.rank, 0) + CASE WHEN ah.message_id IS NOT NULL THEN 0.2 ELSE 0 END)::numeric, 4) AS score,
               concat_ws(', ',
                   CASE WHEN m.search_document @@ websearch_to_tsquery('english', %(query)s) THEN 'message' END,
                   CASE WHEN ah.message_id IS NOT NULL THEN 'attachment' END) AS matched_on
        FROM messages m
        LEFT JOIN attachment_hits ah ON ah.message_id=m.id
        LEFT JOIN LATERAL (
            SELECT string_agg(coalesce(ma.display_name, ea.address), ', ' ORDER BY ma.position) AS people
            FROM message_addresses ma JOIN email_addresses ea ON ea.id=ma.address_id
            WHERE ma.message_id=m.id AND ma.role='from'
        ) from_people ON true
        WHERE (m.search_document @@ websearch_to_tsquery('english', %(query)s) OR ah.message_id IS NOT NULL)
          AND (%(after)s::date IS NULL OR m.sent_at >= %(after)s::date)
          AND (%(before)s::date IS NULL OR m.sent_at < %(before)s::date + interval '1 day')
          AND (%(sender)s::text IS NULL OR EXISTS (
              SELECT 1 FROM message_addresses ma JOIN email_addresses ea ON ea.id=ma.address_id
              WHERE ma.message_id=m.id AND ma.role='from'
                AND (ea.address ILIKE '%%' || %(sender)s || '%%' OR ma.display_name ILIKE '%%' || %(sender)s || '%%')))
          AND (%(has_attachments)s::boolean IS NULL OR m.has_attachments=%(has_attachments)s)
        ORDER BY score DESC, m.sent_at DESC NULLS LAST
        LIMIT %(limit)s
        """
        params = {
            "query": query, "after": options.after, "before": options.before,
            "sender": options.sender, "has_attachments": options.has_attachments,
            "limit": options.bounded_limit(),
        }
        with self._connect() as conn, conn.cursor() as cur:
            self._secure(cur)
            cur.execute(sql, params)
            return _rows(cur.fetchall())

    def find_purchase_receipts(
        self, product: str, options: SearchOptions, include_uncertain: bool = True
    ) -> dict[str, Any]:
        products = expand_product_terms(product)
        product_query = _web_query(products)
        receipt_query = _web_query(list(TRANSACTION_TERMS))
        sql = """
        WITH attachment_evidence AS (
            SELECT message_id,
                   bool_or(search_document @@ websearch_to_tsquery('english', %(product_query)s)) AS product_hit,
                   bool_or(search_document @@ websearch_to_tsquery('english', %(receipt_query)s)) AS receipt_hit,
                   array_agg(filename ORDER BY filename) FILTER (WHERE filename IS NOT NULL) AS filenames,
                   max(ts_rank_cd(search_document, websearch_to_tsquery('english', %(product_query)s))) AS product_rank,
                   max(ts_rank_cd(search_document, websearch_to_tsquery('english', %(receipt_query)s))) AS receipt_rank
            FROM attachments
            WHERE search_document @@ websearch_to_tsquery('english', %(product_query)s)
               OR search_document @@ websearch_to_tsquery('english', %(receipt_query)s)
            GROUP BY message_id
        ),
        fact_evidence AS (
            SELECT message_id, max(confidence) AS confidence,
                   jsonb_agg(jsonb_build_object(
                     'subject', subject, 'merchant', object_text, 'event_at', event_at,
                     'amount', amount, 'currency', currency, 'confidence', confidence
                   ) ORDER BY confidence DESC) AS facts
            FROM extracted_facts
            WHERE fact_type='purchase'
              AND (coalesce(subject,'') || ' ' || coalesce(object_text,'')) ILIKE ANY(%(product_patterns)s)
            GROUP BY message_id
        )
        SELECT m.id AS message_id, m.sent_at, m.subject, m.snippet,
               coalesce(from_people.people, '') AS sender,
               coalesce(ae.filenames, ARRAY[]::text[]) AS attachment_names,
               coalesce(fe.facts, '[]'::jsonb) AS purchase_facts,
               (
                 (CASE WHEN m.search_document @@ websearch_to_tsquery('english', %(product_query)s) THEN 0.35 ELSE 0 END) +
                 (CASE WHEN m.search_document @@ websearch_to_tsquery('english', %(receipt_query)s) THEN 0.30 ELSE 0 END) +
                 (CASE WHEN ae.product_hit THEN 0.20 ELSE 0 END) +
                 (CASE WHEN ae.receipt_hit THEN 0.25 ELSE 0 END) +
                 (CASE WHEN ae.filenames::text ~* '(receipt|invoice|order)' THEN 0.20 ELSE 0 END) +
                 least(coalesce(fe.confidence,0) * 0.50, 0.50)
               ) AS score,
               ((m.search_document @@ websearch_to_tsquery('english', %(product_query)s) OR coalesce(ae.product_hit,false))
                AND
                (fe.message_id IS NOT NULL
                 OR ae.filenames::text ~* '(receipt|invoice)'
                 OR (coalesce(ae.product_hit,false) AND coalesce(ae.receipt_hit,false))
                 OR coalesce(m.subject,'') ~* '(receipt|invoice|order.{0,24}(confirm|number)|confirmed|payment received|thanks for your (order|purchase))')) AS confirmed
        FROM messages m
        LEFT JOIN attachment_evidence ae ON ae.message_id=m.id
        LEFT JOIN fact_evidence fe ON fe.message_id=m.id
        LEFT JOIN LATERAL (
            SELECT string_agg(coalesce(ma.display_name, ea.address), ', ' ORDER BY ma.position) AS people
            FROM message_addresses ma JOIN email_addresses ea ON ea.id=ma.address_id
            WHERE ma.message_id=m.id AND ma.role='from'
        ) from_people ON true
        WHERE (m.search_document @@ websearch_to_tsquery('english', %(product_query)s)
               OR coalesce(ae.product_hit,false) OR fe.message_id IS NOT NULL)
          AND (%(after)s::date IS NULL OR m.sent_at >= %(after)s::date)
          AND (%(before)s::date IS NULL OR m.sent_at < %(before)s::date + interval '1 day')
          AND (%(has_attachments)s::boolean IS NULL OR m.has_attachments=%(has_attachments)s)
        ORDER BY confirmed DESC, score DESC, m.sent_at DESC NULLS LAST
        LIMIT %(limit)s
        """
        params = {
            "product_query": product_query,
            "receipt_query": receipt_query,
            "product_patterns": [f"%{term}%" for term in products],
            "after": options.after, "before": options.before,
            "has_attachments": options.has_attachments,
            "limit": options.bounded_limit(),
        }
        with self._connect() as conn, conn.cursor() as cur:
            self._secure(cur)
            cur.execute(sql, params)
            results = _rows(cur.fetchall())
        confirmed = []
        possible = []
        for row in results:
            is_confirmed = row.pop("confirmed")
            if is_confirmed:
                confirmed.append(row)
            else:
                possible.append(row)
        return {
            "searched_product_terms": list(products),
            "searched_transaction_terms": list(TRANSACTION_TERMS),
            "confirmed": confirmed,
            "possible": possible if include_uncertain else [],
            "coverage_note": (
                "Searched message text, text-extracted attachments, filenames, and extracted purchase facts. "
                "Binary attachments without extracted_text are not searchable."
            ),
        }

    def get_message(self, message_id: int, max_body_chars: int = 30_000) -> dict[str, Any] | None:
        max_chars = max(1_000, min(max_body_chars, MAX_BODY_CHARS))
        sql = """
        SELECT m.id AS message_id, m.message_id AS rfc_message_id, m.sent_at, m.received_at,
               m.subject, left(m.body_text, %(max_chars)s) AS body_text,
               length(m.body_text) > %(max_chars)s AS body_truncated,
               m.headers->>'from' AS header_from, m.headers->>'to' AS header_to,
               m.headers->>'cc' AS header_cc,
               coalesce(labels.labels, ARRAY[]::text[]) AS labels,
               coalesce(atts.attachments, '[]'::jsonb) AS attachments
        FROM messages m
        LEFT JOIN LATERAL (
            SELECT array_agg(label ORDER BY label) AS labels FROM message_labels WHERE message_id=m.id
        ) labels ON true
        LEFT JOIN LATERAL (
            SELECT jsonb_agg(jsonb_build_object(
                'attachment_id', id, 'filename', filename, 'content_type', content_type,
                'size_bytes', size_bytes, 'has_extracted_text', extracted_text IS NOT NULL
            ) ORDER BY id) AS attachments
            FROM attachments WHERE message_id=m.id
        ) atts ON true
        WHERE m.id=%(message_id)s
        """
        with self._connect() as conn, conn.cursor() as cur:
            self._secure(cur)
            cur.execute(sql, {"message_id": message_id, "max_chars": max_chars})
            row = cur.fetchone()
            return _rows([row])[0] if row else None

    def get_attachment_text(self, attachment_id: int, max_chars: int = 30_000) -> dict[str, Any] | None:
        max_chars = max(1_000, min(max_chars, MAX_ATTACHMENT_CHARS))
        sql = """
        SELECT a.id AS attachment_id, a.message_id, a.filename, a.content_type, a.size_bytes,
               left(a.extracted_text, %(max_chars)s) AS extracted_text,
               length(a.extracted_text) > %(max_chars)s AS text_truncated
        FROM attachments a WHERE a.id=%(attachment_id)s
        """
        with self._connect() as conn, conn.cursor() as cur:
            self._secure(cur)
            cur.execute(sql, {"attachment_id": attachment_id, "max_chars": max_chars})
            row = cur.fetchone()
            return _rows([row])[0] if row else None
