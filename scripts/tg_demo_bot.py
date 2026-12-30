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

import base64
import json
import os
import shlex
import shutil
import struct
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid

TOKEN = os.environ.get("TG_BOT_TOKEN", "")
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
OFFSET_FILE = os.environ.get("TG_DEMO_OFFSET_FILE", os.path.join(ROOT, ".tg_demo_offset"))
DDNET_BIN = os.environ.get("DDNET_BIN", os.path.join(ROOT, "build", "DDNet"))
API = "https://api.telegram.org"
RENDER_TIMEOUT_SEC = 25 * 60
MAX_VIDEO_BYTES = 49_000_000
GH_TOKEN = os.environ.get("GH_TOKEN", "")
GH_REPO = os.environ.get("TG_DEMO_REPO", "d8o5x5/DOClient")
MAPS_API = "https://api.github.com/repos/ddnet/ddnet-maps/git/trees/master?recursive=1"
MAPS_RAW = "https://raw.githubusercontent.com/ddnet/ddnet-maps/master/"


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
    # Any .demo file sent to the bot in a private chat is a render request
    # (with or without a /demo caption); this avoids silent ignores.
    doc = msg.get("document") or {}
    if doc.get("file_name", "").lower().endswith(".demo"):
        return doc
    reply = msg.get("reply_to_message") or {}
    rdoc = reply.get("document") or {}
    if rdoc.get("file_name", "").lower().endswith(".demo"):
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


def parse_demo_header(path):
    # CDemoHeader layout (engine/demo.h): marker[7], version u8,
    # netversion[64], mapname[64] @72, mapsize BE @136, mapcrc BE @140,
    # type[8] @144, length BE @152.
    with open(path, "rb") as f:
        head = f.read(176)
    if len(head) < 156:
        return "", 0
    map_name = head[72:136].split(b"\x00")[0].decode("utf-8", "ignore").strip()
    length = struct.unpack(">I", head[152:156])[0]
    return map_name, length


def ensure_map(map_name, home):
    if not map_name:
        return
    safe = os.path.basename(map_name)
    dst_dir = os.path.join(home, ".local", "share", "ddnet", "maps")
    os.makedirs(dst_dir, exist_ok=True)
    dst = os.path.join(dst_dir, safe + ".map")
    if os.path.exists(dst):
        return
    local = os.path.join(ROOT, "data", "maps", safe + ".map")
    if os.path.exists(local):
        shutil.copy2(local, dst)
        print(f"map {safe}: copied from repo data/maps", flush=True)
        return
    print(f"map {safe}: downloading from ddnet-maps...", flush=True)
    req = urllib.request.Request(MAPS_API, headers={"User-Agent": "tg-demo-bot", "Accept": "application/vnd.github+json"})
    with urllib.request.urlopen(req, timeout=60) as resp:
        tree = json.load(resp)
    target = safe + ".map"
    found = None
    for entry in tree.get("tree", []):
        p = entry.get("path", "")
        if p == target or p.endswith("/" + target):
            found = p
            break
    if not found:
        raise RuntimeError(f"map '{safe}' not found in ddnet-maps; send the .map file together with the demo")
    url = MAPS_RAW + urllib.parse.quote(found)
    with urllib.request.urlopen(url, timeout=300) as resp, open(dst, "wb") as f:
        f.write(resp.read())
    print(f"map {safe}: downloaded {found} ({os.path.getsize(dst)} bytes)", flush=True)


def save_render_log(log_path):
    try:
        shutil.copy2(log_path, os.path.join(ROOT, "render_last.log"))
    except OSError:
        pass


def log_tail(log_path, lines=15):
    try:
        with open(log_path, "r", errors="ignore") as f:
            return "".join(f.readlines()[-lines:])
    except OSError:
        return ""


def render_demo(demo_path, work):
    ensure_data_link()
    home = os.path.join(work, "home")
    os.makedirs(home, exist_ok=True)
    env = dict(os.environ)
    env["HOME"] = home
    env["XDG_DATA_HOME"] = os.path.join(home, ".local", "share")
    env["SDL_AUDIODRIVER"] = "dummy"
    env["SDL_VIDEODRIVER"] = "x11"
    env["LIBGL_ALWAYS_SOFTWARE"] = "1"
    map_name, demo_length = parse_demo_header(demo_path)
    print(f"demo map: {map_name!r} length: {demo_length}s", flush=True)
    ensure_map(map_name, home)
    timeout_sec = max(300, min(1500, demo_length * 4 + 180)) if demo_length > 0 else 900
    log_path = os.path.join(work, "render.log")
    # DDNet executes every argv element as a separate console line
    # (CConsole::ParseArguments), so each command must be ONE element
    # containing its arguments, without a leading '+': passing
    # "+gfx_fullscreen", "0", ... makes every token an unknown command.
    # Xvfb has no window manager: without one the SDL window never gets
    # focus/expose events, which left the recorded frames black. Start
    # openbox (if installed) inside the X session via a tiny wrapper.
    wrapper = os.path.join(work, "run_ddnet.sh")
    with open(wrapper, "w") as f:
        f.write("#!/bin/sh\n")
        f.write("command -v openbox >/dev/null 2>&1 && openbox >/dev/null 2>&1 &\n")
        f.write("exec {} \"$@\"\n".format(shlex.quote(os.path.abspath(DDNET_BIN))))
    os.chmod(wrapper, 0o755)
    cmd = [
        "xvfb-run", "-a", "-s", "-screen 0 1280x720x24",
        wrapper,
        "gfx_fullscreen 0",
        "gfx_screen_width 1280",
        "gfx_screen_height 720",
        "cl_refresh_rate_inactive 0",
        "cl_video_recorder_fps 30",
        "cl_video_crf 23",
        "demo_render_video {} render_out".format(shlex.quote(os.path.abspath(demo_path))),
    ]
    print("render cmd:", " ".join(cmd[:-1]), "<demo_render_video ...>", flush=True)
    with open(log_path, "wb") as logf:
        proc = subprocess.Popen(cmd, env=env, stdout=logf, stderr=subprocess.STDOUT, start_new_session=True)
        try:
            rc = proc.wait(timeout=timeout_sec)
        except subprocess.TimeoutExpired:
            try:
                os.killpg(os.getpgid(proc.pid), 9)
            except Exception:
                proc.kill()
            save_render_log(log_path)
            raise RuntimeError(f"render timed out after {timeout_sec // 60} min\n{log_tail(log_path)[-800:]}")
    save_render_log(log_path)
    if rc != 0:
        raise RuntimeError(f"DDNet exited with code {rc}\n{log_tail(log_path)[-800:]}")
    candidates = []
    for base, _dirs, files in os.walk(home):
        for name in files:
            if name.lower().endswith(".mp4"):
                path = os.path.join(base, name)
                candidates.append((os.path.getmtime(path), path))
    if not candidates:
        raise RuntimeError(f"no .mp4 produced (demo/map load failed?)\n{log_tail(log_path)[-800:]}")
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


def print_video_stats(video):
    # Diagnostics for black-frame renders: keep the mp4 as a workflow
    # artifact and log stream info + blackdetect/signalstats results.
    try:
        shutil.copy2(video, os.path.join(ROOT, "render_out.mp4"))
    except OSError:
        pass
    for cmd in (
        ["ffprobe", "-v", "error", "-show_entries", "stream=codec_name,width,height,r_frame_rate,duration", "-of", "default=noprint_wrappers=1", video],
        ["ffmpeg", "-i", video, "-vf", "blackdetect=d=0.1:pix_th=0.10", "-an", "-f", "null", "-"],
        ["ffmpeg", "-i", video, "-vf", "signalstats,metadata=print:key=lavfi.signalstats.YAVG", "-frames:v", "5", "-an", "-f", "null", "-"],
    ):
        try:
            p = subprocess.run(cmd, capture_output=True, text=True, timeout=120)
            out = (p.stdout or "") + (p.stderr or "")
            keep = [ln for ln in out.splitlines() if any(k in ln for k in ("codec_name", "width=", "height=", "frame=", "black_", "YAVG", "Duration", "Stream"))]
            print(f"video stat cmd {cmd[0]}:\n" + "\n".join(keep[-15:]), flush=True)
        except Exception as e:
            print(f"video stat {cmd[0]} failed: {e}", flush=True)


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
            print_video_stats(video)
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
    if GH_TOKEN:
        try:
            req = urllib.request.Request(
                f"https://api.github.com/repos/{GH_REPO}/contents/.tg_demo_offset?ref=entity",
                headers={"Authorization": f"Bearer {GH_TOKEN}", "Accept": "application/vnd.github.raw", "User-Agent": "tg-demo-bot"},
            )
            with urllib.request.urlopen(req, timeout=30) as resp:
                remote_offset = int(resp.read().decode().strip() or "0")
            if remote_offset > offset:
                print(f"offset from remote: {remote_offset} (local {offset})", flush=True)
                offset = remote_offset
        except Exception as e:
            print(f"remote offset fetch failed ({e}); using local {offset}", flush=True)
    print(f"polling updates from offset {offset}", flush=True)
    # The local TG bridge polls the same bot every few seconds; Telegram
    # answers 409 Conflict while another getUpdates is in flight.
    # Retry with a pause longer than the bridge poll interval.
    resp = None
    last_exc = None
    for attempt in range(6):
        try:
            resp = api("getUpdates", {"offset": offset, "limit": 50, "timeout": 0, "allowed_updates": ["message"]}, timeout=70)
            break
        except Exception as e:
            last_exc = e
            print(f"getUpdates attempt {attempt + 1} failed: {e}; retrying in 10s...", flush=True)
            time.sleep(10)
    if resp is None:
        raise last_exc
    updates = resp.get("result") or []
    print(f"got {len(updates)} update(s)", flush=True)
    for upd in updates:
        uid = upd.get("update_id", 0)
        try:
            process_update(upd)
        except Exception as e:
            print(f"update {uid} error: {e}", flush=True)
        # Only advance past demo requests we own. The local TG bridge
        # (same bot token) is the primary poller for regular chat
        # messages; confirming those here would delete them for the
        # bridge before it can deliver them to OpenCode.
        msg = upd.get("message") or {}
        is_demo = (msg.get("chat") or {}).get("type") == "private" and find_demo_document(msg) is not None
        if is_demo:
            offset = max(offset, uid + 1)
        else:
            print(f"update {uid}: not a demo request, leaving it for the TG bridge", flush=True)
    with open(OFFSET_FILE, "w") as f:
        f.write(str(offset) + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
