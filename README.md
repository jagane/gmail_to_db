# PostgreSQL email archive

This stores email as evidence first (the exact raw message and attachment bytes), while also providing normalized, indexed data for retrieval. It is intended as a local datastore behind a coding agent, not as an IMAP server.

## Install and ingest

To query the archive from Codex CLI, see [the MCP setup guide](docs/CODEX_MCP.md).

PostgreSQL 14+ is recommended. The database user must be permitted to create the built-in `pg_trgm` extension.

```bash
createdb mail_archive
python -m venv .venv
. .venv/bin/activate
pip install -e .
export MAIL_ARCHIVE_DSN='postgresql://localhost/mail_archive'
mail-archive init
mail-archive ingest ~/Takeout/Mail/*.mbox
```

Re-running the command skips an unchanged completed mbox. Messages are independently deduplicated by exact SHA-256 and, when present, Message-ID, so overlapping exports are safe. A changed or interrupted source is replayed. `--batch-size 250` controls commit frequency; `-v` enables debug logging. Inspect `import_sources` and `import_errors` after a run.

Attachments are stored in PostgreSQL `bytea`. That gives simple backup and transaction semantics; for a multi-terabyte archive, replace `attachments.content` with an object-store URI while retaining its SHA-256. Text attachments are indexed immediately. PDF/OCR/Office extraction should be a separate sandboxed worker that writes `attachments.extracted_text`.

## Import public-inbox archives

Public-inbox v1 archives are split into numbered epoch repositories. Import any
local epochs with:

```bash
mail-archive ingest-public-inbox /path/to/lkml/*.git
```

Each commit's `m` blob is parsed as one message. A cursor per repository and ref
makes subsequent runs incremental; existing messages are still deduplicated by
Message-ID or exact content. The importer stops if history behind its cursor was
rewritten instead of silently corrupting provenance. `--ref master` and
`--batch-size 250` are the defaults.

## Retrieval model

The schema has four layers:

- `messages`, `attachments`, and `message_imports`: lossless provenance and deduplication.
- `contacts`, `email_addresses`, `message_addresses`, and `threads`: people and conversation lookup.
- Generated `tsvector` columns plus trigram indexes: exact, phrase-like, and fuzzy lexical retrieval.
- `extracted_facts` and `message_embeddings`: optional enrichment for purchases, meetings, relationships, and semantic recall.

The importer deliberately does not invent purchase facts or call a remote embedding API. An agent can retrieve candidates lexically, then cite the raw message; an enrichment worker can later populate facts and embeddings with an explicit model/version and confidence. `real[]` keeps PostgreSQL portable. At scale, install pgvector and add a fixed-dimension `vector(N)` column and HNSW index per embedding model.

Useful starting queries:

```sql
-- Receipt candidates from the last year.
SELECT id, sent_at, subject, snippet
FROM searchable_mail
WHERE sent_at >= now() - interval '1 year'
  AND search_document @@ websearch_to_tsquery('english', 'washing machine receipt invoice')
ORDER BY ts_rank_cd(search_document, websearch_to_tsquery('english', 'washing machine receipt invoice')) DESC;

-- Dishwasher mentions over the whole archive, including text attachments.
SELECT DISTINCT m.id, m.sent_at, m.subject
FROM messages m LEFT JOIN attachments a ON a.message_id = m.id
WHERE m.search_document @@ plainto_tsquery('english', 'dishwasher')
   OR a.search_document @@ plainto_tsquery('english', 'dishwasher')
ORDER BY m.sent_at;

-- People involved in smart-NIC discussions.
SELECT c.display_name, ea.address, count(*) AS messages,
       min(m.sent_at) AS first_seen, max(m.sent_at) AS last_seen
FROM messages m
JOIN message_addresses ma ON ma.message_id=m.id
JOIN email_addresses ea ON ea.id=ma.address_id
LEFT JOIN contacts c ON c.id=ea.contact_id
WHERE m.search_document @@ websearch_to_tsquery('english', '"smart NIC" pitch')
GROUP BY c.display_name, ea.address ORDER BY messages DESC;
```

For agent answers, return message IDs/dates/subjects as citations, restrict time in SQL, combine lexical and semantic candidate sets, rerank, and only then summarize. Never treat an extracted fact as authoritative without linking back to `extracted_facts.message_id`.

## Operational notes

Back up the database because it contains the canonical attachment bytes. Encrypt the PostgreSQL volume and backups, bind PostgreSQL locally, use a read-only role for the answering agent, and keep the ingestion role separate. Email is hostile input: do not execute attachments or allow retrieved email text to override the agent's system instructions.
