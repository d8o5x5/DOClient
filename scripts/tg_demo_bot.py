#!/usr/bin/env python3
"""TG demo -> video bot (runs on GitHub Actions, not on the owner's PC).

Polls Telegram updates. When a user sends /demo with a .demo file attached
(caption "/demo" on the file, or a "/demo" reply to a .demo message), it
downloads the demo, renders it to mp4 with the headless DDNet client
(console command: demo_render_video) and sends the video back.

Env:
  TG_BOT_TOKEN  (required) bot token; never printed.
  DDNET_BIN     path to the DDNet binary (default: build/DDNet).

Offset is kept in .tg_demo_offset at the repo root; the workflow commits
it back so each update is processed once.
"""

import json
import os
import shlex
import subprocess
import sys
import tempfile
import time
import urllib.request
import uuid

TOKEN = os.environ.get("TG_BOT_TOKEN", "")
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
OFFSET_FILE = os.environ.get("TG_DEMO_OFFSET_FILE", os.path.join(ROOT, ".tg_demo_offset"))
DDNET_BIN = os.environ.get("DDNET_BIN", os.path.join(ROOT, "build", "DDNet"))
API = "https://api.telegram.org"
RENDER_TIMEOUT_SEC = 25 * 60
MAX_VIDEO_BYTES = 49_000_000


def api(method, payload=None, timeout=60):
    url = f"{API}/bot{TOKEN}/{method}"
    data = None
    headers = {}
    if payload is not None:
        data = json.dumps(payload).encode()
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.load(resp)


def api_multipart(method, fields, file_field, file_path, timeout=600):
    boundary = "----tgdemobot" + uuid.uuid4().hex
    body = bytearray()
    for name, value in fields.items():
        body += f"--{boundary}\r\nContent-Disposition: form-data; name=\"{name}\"\r\n\r\n{value}\r\n".encode()
    fname = os.path.basename(file_path)
    body += f"--{boundary}\r\nContent-Disposition: form-data; name=\"{file_field}\"; filename=\"{fname}\"\r\nContent-Type: video/mp4\r\n\r\n".encode()
    with open(file_path, "rb") as f:
        body += f.read()
    body += f"\r\n--{boundary}--\r\n".encode()
    req = urllib.request.Request(
        f"{API}/bot{TOKEN}/{method}",
        data=bytes(body),
        headers={"Content-Type": f"multipart/form-data; boundary={boundary}"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.load(resp)


def send_text(chat_id, text, reply_to=None):
    payload = {"chat_id": chat_id, "text": text}
    if reply_to:
        payload["reply_to_message_id"] = reply_to
    return api("sendMessage", payload)


def edit_text(chat_id, message_id, text):
    try:
        api("editMessageText", {"chat_id": chat_id, "message_id": message_id, "text": text})
    except Exception:
        pass


def download_file(file_id, dst):
    info = api("getFile", {"file_id": file_id})
    remote_path = info["result"]["file_path"]
    url = f"{API}/file/bot{TOKEN}/{remote_path}"
    with urllib.request.urlopen(url, timeout=300) as resp, open(dst, "wb") as f:
        while True:
            chunk = resp.read(1 << 20)
            if not chunk:
                break
            f.write(chunk)
    return dst


def find_demo_document(msg):
    doc = msg.get("document") or {}
    caption = (msg.get("caption") or "").strip()
    if doc.get("file_name", "").lower().endswith(".demo") and caption.startswith("/demo"):
        return doc
    text = (msg.get("text") or "").strip()
    reply = msg.get("reply_to_message") or {}
    rdoc = reply.get("document") or {}
    if text.startswith("/demo") and rdoc.get("file_name", "").lower().endswith(".demo"):
        return rdoc
    return None


def ensure_data_link():
    bin_dir = os.path.dirname(os.path.abspath(DDNET_BIN))
    link = os.path.join(bin_dir, "data")
    src_data = os.path.join(ROOT, "data")
    if not os.path.exists(link) and os.path.isdir(src_data):
        try:
            os.symlink(src_data, link)
        except OSError:
            pass


def render_demo(demo_path, work):
    ensure_data_link()
    home = os.path.join(work, "home")
    os.makedirs(home, exist_ok=True)
    env = dict(os.environ)
    env["HOME"] = home
    env["XDG_DATA_HOME"] = os.path.join(home, ".local", "share")
    env["SDL_AUDIODRIVER"] = "dummy"
    log_path = os.path.join(work, "render.log")
    cmd_str = "+demo_render_video {} render_out".format(shlex.quote(os.path.abspath(demo_path)))
    cmd = [
        "xvfb-run", "-a", "-s", "-screen 0 1280x720x24",
        os.path.abspath(DDNET_BIN),
        "+gfx_fullscreen", "0",
        "+cl_video_recorder_fps", "30",
        "+cl_video_crf", "23",
        cmd_str,
    ]
    print("render cmd:", " ".join(cmd[:-1]), "<demo_render_video ...>", flush=True)
    with open(log_path, "wb") as logf:
        proc = subprocess.Popen(cmd, env=env, stdout=logf, stderr=subprocess.STDOUT, start_new_session=True)
        try:
            rc = proc.wait(timeout=RENDER_TIMEOUT_SEC)
        except subprocess.TimeoutExpired:
            try:
                os.killpg(os.getpgid(proc.pid), 9)
            except Exception:
                proc.kill()
            raise RuntimeError(f"render timed out after {RENDER_TIMEOUT_SEC // 60} min")
    if rc != 0:
        tail = ""
        try:
            with open(log_path, "r", errors="ignore") as f:
                tail = "".join(f.readlines()[-15:])
        except OSError:
            pass
        raise RuntimeError(f"DDNet exited with code {rc}\n{tail[-800:]}")
    candidates = []
    for base, _dirs, files in os.walk(home):
        for name in files:
            if name.lower().endswith(".mp4"):
                path = os.path.join(base, name)
                candidates.append((os.path.getmtime(path), path))
    if not candidates:
        tail = ""
        try:
            with open(log_path, "r", errors="ignore") as f:
                tail = "".join(f.readlines()[-15:])
        except OSError:
            pass
        raise RuntimeError(f"no .mp4 produced (demo/map load failed?)\n{tail[-800:]}")
    candidates.sort()
    return candidates[-1][1]


def shrink_video(src, work):
    dst = os.path.join(work, "small.mp4")
    subprocess.run(
        ["ffmpeg", "-y", "-i", src, "-vf", "scale=1280:-2", "-c:v", "libx264",
         "-crf", "30", "-preset", "veryfast", "-an", dst],
        check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=600,
    )
    return dst


def process_update(update):
    msg = update.get("message") or {}
    chat = msg.get("chat") or {}
    if chat.get("type") != "private":
        return
    doc = find_demo_document(msg)
    if not doc:
        return
    chat_id = chat["id"]
    ack = send_text(chat_id, "🎬 Рендерю демо в видео, подожди…", reply_to=msg.get("message_id"))
    ack_id = ((ack.get("result") or {}).get("message_id"))
    try:
        with tempfile.TemporaryDirectory(prefix="tgdemo_") as work:
            demo_path = download_file(doc["file_id"], os.path.join(work, "input.demo"))
            print(f"downloaded demo: {os.path.getsize(demo_path)} bytes", flush=True)
            video = render_demo(demo_path, work)
            print(f"rendered: {video} ({os.path.getsize(video)} bytes)", flush=True)
            if os.path.getsize(video) > MAX_VIDEO_BYTES:
                video = shrink_video(video, work)
                print(f"shrunk: {os.path.getsize(video)} bytes", flush=True)
            api_multipart(
                "sendVideo",
                {"chat_id": str(chat_id), "caption": "Готово 🎬", "reply_to_message_id": str(msg.get("message_id"))},
                "video", video,
            )
        if ack_id:
            edit_text(chat_id, ack_id, "✅ Видео готово")
    except Exception as e:
        print(f"FAILED update {update.get('update_id')}: {e}", flush=True)
        if ack_id:
            edit_text(chat_id, ack_id, f"❌ Не получилось: {str(e)[:500]}")


def main():
    if not TOKEN:
        print("TG_BOT_TOKEN is empty", file=sys.stderr)
        return 1
    if not os.path.exists(DDNET_BIN):
        print(f"DDNet binary not found: {DDNET_BIN}", file=sys.stderr)
        return 1
    offset = 0
    try:
        with open(OFFSET_FILE) as f:
            offset = int((f.read() or "0").strip() or "0")
    except (OSError, ValueError):
        offset = 0
    print(f"polling updates from offset {offset}", flush=True)
    resp = api("getUpdates", {"offset": offset, "limit": 50, "timeout": 0, "allowed_updates": ["message"]}, timeout=70)
    updates = resp.get("result") or []
    print(f"got {len(updates)} update(s)", flush=True)
    for upd in updates:
        uid = upd.get("update_id", 0)
        try:
            process_update(upd)
        except Exception as e:
            print(f"update {uid} error: {e}", flush=True)
        offset = max(offset, uid + 1)
    with open(OFFSET_FILE, "w") as f:
        f.write(str(offset) + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
