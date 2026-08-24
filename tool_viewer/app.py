from flask import Flask, jsonify, render_template, send_from_directory
import os
import json
from datetime import datetime

TOOL_OUTPUT_DIR = os.path.expanduser("~/.local/share/opencode/tool-output")

app = Flask(__name__, static_folder="static", template_folder="templates")

def list_tool_files():
    files = []
    if not os.path.isdir(TOOL_OUTPUT_DIR):
        return files
    for name in os.listdir(TOOL_OUTPUT_DIR):
        path = os.path.join(TOOL_OUTPUT_DIR, name)
        if os.path.isfile(path):
            stat = os.stat(path)
            files.append({
                "name": name,
                "path": path,
                "mtime": datetime.fromtimestamp(stat.st_mtime).isoformat(),
                "size": stat.st_size
            })
    # sort by mtime descending
    files.sort(key=lambda x: x["mtime"], reverse=True)
    return files

def load_json(path):
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception as e:
        return {"error": str(e)}

@app.route("/")
def index():
    return render_template("index.html")

@app.route("/api/files")
def api_files():
    return jsonify(list_tool_files())

@app.route("/api/file/<path:filename>")
def api_file(filename):
    # security: only allow files inside TOOL_OUTPUT_DIR
    safe_path = os.path.realpath(os.path.join(TOOL_OUTPUT_DIR, filename))
    if not safe_path.startswith(os.path.realpath(TOOL_OUTPUT_DIR) + os.sep):
        return jsonify({"error": "Forbidden"}), 403
    if not os.path.isfile(safe_path):
        return jsonify({"error": "Not found"}), 404
    data = load_json(safe_path)
    return jsonify(data)

if __name__ == "__main__":
    app.run(host="127.0.0.1", port=5000, debug=True)
