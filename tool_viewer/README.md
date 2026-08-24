# OpenCode Tool Output Viewer

Web UI to browse tool call JSON files stored by OpenCode at `~/.local/share/opencode/tool-output`.

## Run

```bash
cd /home/jagane/working/gmail_to_db/tool_viewer
python3 server.py
```

Open http://127.0.0.1:8000

## Features

* Lists all JSON files in `~/.local/share/opencode/tool-output`, sorted by modification time
* API endpoints:
  * `GET /api/files` – list files with mtime/size
  * `GET /api/file/<filename>` – raw JSON
* UI renders `searched_product_terms`, `searched_transaction_terms`, `confirmed` and `possible` in tables sorted by date/score
* Pretty JSON toggle

## Security

Only files under `~/.local/share/opencode/tool-output` are accessible via `/api/file/*`. Path traversal is blocked.
