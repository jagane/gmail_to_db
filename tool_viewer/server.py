import http.server
import socketserver
import json
import os
from urllib.parse import urlparse, unquote
from datetime import datetime

TOOL_OUTPUT_DIR = os.path.expanduser("~/.local/share/opencode/tool-output")
STATIC_DIR = os.path.dirname(os.path.abspath(__file__))

class Handler(http.server.SimpleHTTPRequestHandler):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, directory=STATIC_DIR, **kwargs)

    def do_GET(self):
        parsed = urlparse(self.path)
        path = parsed.path
        if path == "/api/files":
            self.send_json(self.list_files())
            return
        if path.startswith("/api/file/"):
            filename = unquote(path[len("/api/file/"):])
            safe_path = os.path.realpath(os.path.join(TOOL_OUTPUT_DIR, filename))
            base = os.path.realpath(TOOL_OUTPUT_DIR)
            if not safe_path.startswith(base + os.sep):
                self.send_error(403)
                return
            if not os.path.isfile(safe_path):
                self.send_error(404)
                return
            try:
                with open(safe_path, "r", encoding="utf-8") as f:
                    data = json.load(f)
                self.send_json(data)
            except Exception as e:
                self.send_json({"error": str(e)})
            return
        # serve static
        super().do_GET()

    def list_files(self):
        files = []
        if os.path.isdir(TOOL_OUTPUT_DIR):
            for name in os.listdir(TOOL_OUTPUT_DIR):
                p = os.path.join(TOOL_OUTPUT_DIR, name)
                if os.path.isfile(p):
                    st = os.stat(p)
                    files.append({
                        "name": name,
                        "mtime": datetime.fromtimestamp(st.st_mtime).isoformat(),
                        "size": st.st_size
                    })
        files.sort(key=lambda x: x["mtime"], reverse=True)
        return files

    def send_json(self, obj):
        data = json.dumps(obj).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

if __name__ == "__main__":
    port = 8000
    os.chdir(STATIC_DIR)
    with socketserver.TCPServer(("127.0.0.1", port), Handler) as httpd:
        print(f"Serving at http://127.0.0.1:{port}")
        httpd.serve_forever()
