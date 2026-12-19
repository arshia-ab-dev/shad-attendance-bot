import os
import sys
import json
import threading
import subprocess
import webbrowser
from collections import deque
from pathlib import Path

from flask import Flask, jsonify, request, render_template

from settings_manager import load_settings, validate_settings, SETTINGS_FILE, get_version


app = Flask(__name__)

# ---- Global state ----
bot_process = None
bot_lock = threading.Lock()

log_buffer = deque(maxlen=600)      # [(line_id, line_text), ...]
log_counter = 0
log_lock = threading.Lock()

STOP_FLAG = Path(__file__).parent / "bot_stop.flag"
DB_FILE = Path(__file__).parent / "bot_state.db"
ATTENDANCE_LOG = Path(__file__).parent / "attendance_log.txt"


# ---- Helpers ----
def _safe_load():
    """Load settings without ever raising; return {} on any failure."""
    try:
        data = load_settings(strict=False)
        if not isinstance(data, dict):
            return {}
        return data
    except Exception:
        return {}


def _safe_validate(data):
    """Validate settings; return a list of error strings (never raises)."""
    try:
        errors = validate_settings(data)
        if errors is None:
            return []
        if isinstance(errors, str):
            return [errors]
        return list(errors)
    except Exception as e:
        return [f"validation error: {e}"]


def _is_running():
    with bot_lock:
        return bot_process is not None and bot_process.poll() is None


def _reader_thread(proc):
    """Continuously read bot stdout/stderr into the shared log buffer."""
    global log_counter
    try:
        if proc.stdout is None:
            return
        for raw in proc.stdout:
            line = raw.rstrip("\r\n")
            with log_lock:
                log_counter += 1
                log_buffer.append((log_counter, line))
    except Exception:
        pass
    finally:
        try:
            if proc.stdout is not None:
                proc.stdout.close()
        except Exception:
            pass


# ---- Routes ----
@app.route("/")
def index():
    return render_template("index.html", version=get_version())


@app.route("/api/settings", methods=["GET"])
def api_get_settings():
    data = _safe_load()
    errors = _safe_validate(data)
    return jsonify({
        "settings": data,
        "is_valid": len(errors) == 0,
        "errors": errors,
    })


@app.route("/api/settings", methods=["POST"])
def api_post_settings():
    payload = request.get_json(silent=True)
    if payload is None or not isinstance(payload, dict):
        return jsonify({"ok": False, "errors": ["Invalid or missing JSON body"]}), 400

    errors = _safe_validate(payload)
    if errors:
        return jsonify({"ok": False, "errors": errors}), 400

    try:
        target = Path(SETTINGS_FILE)
        if str(target.parent) not in ("", "."):
            target.parent.mkdir(parents=True, exist_ok=True)
        with open(target, "w", encoding="utf-8") as f:
            json.dump(payload, f, indent=2, ensure_ascii=False)
    except Exception as e:
        return jsonify({"ok": False, "errors": [f"Failed to write settings: {e}"]}), 500

    return jsonify({"ok": True})


@app.route("/api/status", methods=["GET"])
def api_status():
    running = _is_running()
    data = _safe_load()
    errors = _safe_validate(data)
    is_valid = len(errors) == 0

    result = {
        "running": running,
        "is_valid": is_valid,
        "errors": errors,
    }
    if is_valid:
        # Support both naming styles; settings.json has no defaults.
        if "safe_mode" in data:
            result["safe_mode"] = data["safe_mode"]
        elif "SAFE_MODE" in data:
            result["safe_mode"] = data["SAFE_MODE"]
    return jsonify(result)


@app.route("/api/start", methods=["POST"])
def api_start():
    global bot_process

    # 1) Validate settings first — never start with missing/invalid config.
    data = _safe_load()
    errors = _safe_validate(data)
    if not data and not errors:
        errors = ["settings.json not found or empty — configure settings first"]
    if errors:
        return jsonify({"ok": False, "errors": errors}), 400

    with bot_lock:
        if bot_process is not None and bot_process.poll() is None:
            return jsonify({"ok": False, "errors": ["Bot is already running"]}), 400

        # 2) Clean any leftover stop flag.
        try:
            if os.path.exists(STOP_FLAG):
                os.remove(STOP_FLAG)
        except Exception:
            pass

        # 3) Launch main.py with UTF-8 unbuffered IO.
        env = {
            **os.environ,
            "PYTHONUNBUFFERED": "1",
            "PYTHONIOENCODING": "utf-8",
        }
        try:
            bot_process = subprocess.Popen(
                [sys.executable, "-u", "main.py"],
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                encoding="utf-8",
                errors="replace",
                env=env,
            )
        except Exception as e:
            bot_process = None
            return jsonify({"ok": False, "errors": [f"Failed to launch main.py: {e}"]}), 500

        # 4) Background reader thread.
        threading.Thread(
            target=_reader_thread, args=(bot_process,), daemon=True
        ).start()

    return jsonify({"ok": True})


@app.route("/api/stop", methods=["POST"])
def api_stop():
    global bot_process

    with bot_lock:
        if bot_process is None or bot_process.poll() is not None:
            bot_process = None
            return jsonify({"ok": True, "message": "Bot is not running"})

        proc = bot_process

        # 1) Create the stop flag for graceful shutdown.
        try:
            Path(STOP_FLAG).write_text("", encoding="utf-8")
        except Exception as e:
            return jsonify({"ok": False, "errors": [f"Failed to write stop flag: {e}"]}), 500

        # 2) Wait up to 8 seconds for self-exit.
        try:
            proc.wait(timeout=8)
        except subprocess.TimeoutExpired:
            try:
                proc.terminate()
            except Exception:
                pass
            try:
                proc.wait(timeout=5)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass

        # 3) Always clean up the stop flag.
        try:
            if os.path.exists(STOP_FLAG):
                os.remove(STOP_FLAG)
        except Exception:
            pass

        bot_process = None

    return jsonify({"ok": True})


@app.route("/api/logs", methods=["GET"])
def api_logs():
    try:
        since = int(request.args.get("since", "0"))
    except (ValueError, TypeError):
        since = 0

    with log_lock:
        lines = [f"[{idx}] {text}" for (idx, text) in log_buffer if idx > since]
        last_id = log_counter

    return jsonify({
        "lines": lines,
        "running": _is_running(),
        "last_id": last_id,
    })


@app.route("/api/clear-db", methods=["POST"])
def api_clear_db():
    if _is_running():
        return jsonify({"ok": False, "errors": ["Cannot clear DB while bot is running"]}), 400

    try:
        if os.path.exists(DB_FILE):
            os.remove(DB_FILE)
    except Exception as e:
        return jsonify({"ok": False, "errors": [f"Failed to remove DB: {e}"]}), 500

    return jsonify({"ok": True})


@app.route("/api/attendance-log", methods=["GET"])
def api_attendance_log():
    try:
        if os.path.exists(ATTENDANCE_LOG):
            with open(ATTENDANCE_LOG, "r", encoding="utf-8", errors="replace") as f:
                content = f.read()
        else:
            content = ""
    except Exception as e:
        return jsonify({"ok": False, "errors": [f"Failed to read attendance log: {e}"]}), 500

    return jsonify({"ok": True, "content": content})


# ---- Entrypoint ----
def _open_browser():
    try:
        webbrowser.open("http://127.0.0.1:8765/")
    except Exception:
        pass


if __name__ == "__main__":
    # Open browser once, slightly after startup.
    threading.Timer(0.8, _open_browser).start()

    # threaded=True + use_reloader=False so the subprocess state survives.
    app.run(
        host="127.0.0.1",
        port=8765,
        threaded=True,
        use_reloader=False,
        debug=False,
    )