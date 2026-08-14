#!/usr/bin/env python3
"""Jules' private local voice-call service.

The browser only handles microphone capture and audio playback. The model runs
through the locally authenticated Codex CLI; no API key is sent to the page.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import tempfile
import threading
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse


APP_DIR = Path(__file__).resolve().parent
INDEX = APP_DIR / "index.html"
HOST = "127.0.0.1"
PORT = int(os.environ.get("JULES_CALL_PORT", "8801"))
CODEX_BIN = Path("/Applications/ChatGPT.app/Contents/Resources/codex")
MODEL = "gpt-5.6-sol"
REASONING = "high"
TMP_DIR = Path("/tmp/jules-voice-call")
TMP_DIR.mkdir(mode=0o700, exist_ok=True)

_WHISPER = None
_WHISPER_LOCK = threading.Lock()
_SESSIONS: dict[str, str] = {}
_CALL_LOCKS: dict[str, threading.Lock] = {}
_STATE_LOCK = threading.Lock()


def get_whisper():
    global _WHISPER
    with _WHISPER_LOCK:
        if _WHISPER is None:
            import warnings
            warnings.filterwarnings("ignore")
            from faster_whisper import WhisperModel
            _WHISPER = WhisperModel("small", device="cpu", compute_type="int8")
    return _WHISPER


def valid_call_id(value: str) -> str:
    value = value.strip()
    return value if re.fullmatch(r"[A-Za-z0-9_-]{8,80}", value) else ""


def call_lock(call_id: str) -> threading.Lock:
    with _STATE_LOCK:
        return _CALL_LOCKS.setdefault(call_id, threading.Lock())


def transcribe(blob: bytes, content_type: str) -> dict[str, str]:
    suffix = ".mp4" if "mp4" in content_type else ".mp3" if "mpeg" in content_type else ".webm"
    path = None
    try:
        with tempfile.NamedTemporaryFile(dir=TMP_DIR, suffix=suffix, delete=False) as handle:
            handle.write(blob)
            path = Path(handle.name)
        model = get_whisper()
        segments, info = model.transcribe(str(path), vad_filter=True)
        text = "".join(segment.text for segment in segments).strip()
        lang = str(getattr(info, "language", "") or "")
        if lang == "zh" and text:
            refined, _ = model.transcribe(
                str(path), vad_filter=True, language="zh",
                initial_prompt="这是老板与 Jules 的私人语音通话。Jules 是英文名，中文称呼仍写作 Jules。",
            )
            better = "".join(segment.text for segment in refined).strip()
            if better:
                text = better
        return {"text": text, "lang": lang}
    finally:
        if path:
            path.unlink(missing_ok=True)


def model_reply(call_id: str, user_text: str) -> str:
    user_text = user_text.strip()[:2000]
    if not user_text:
        return ""
    if not CODEX_BIN.is_file():
        raise RuntimeError("Jules 模型入口不可用")

    output = TMP_DIR / f"reply-{uuid.uuid4().hex}.txt"
    session_id = _SESSIONS.get(call_id, "")
    if not session_id:
        prompt = (
            "你是 Jules，正在和老板进行一对一实时语音电话。你的名字只能是 Jules，"
            "不得使用、保留或冒充其他名字。默认跟随老板正在使用的语言。"
            "回答要聪明、自然、温暖，先给最重要的答案；通常一到四句，适合直接朗读。"
            "不要用 Markdown 标题、表格、代码块或冗长清单。"
            "这是私人通话回答链路，只读，不要声称已修改文件、发送消息或操作外部系统。"
            "若老板交办需要实际操作的复杂任务，简要确认，并说明会回到主任务继续处理。\n\n"
            f"老板刚说：{user_text}"
        )
        command = [
            str(CODEX_BIN), "exec", "--skip-git-repo-check", "--sandbox", "read-only",
            "--model", MODEL, "-c", f'model_reasoning_effort="{REASONING}"',
            "-C", str(APP_DIR), "--json", "-o", str(output), prompt,
        ]
    else:
        prompt = (
            "继续当前与老板的实时电话。只给适合直接朗读的自然、简洁回答。\n\n"
            f"老板刚说：{user_text}"
        )
        command = [
            str(CODEX_BIN), "exec", "resume", "--skip-git-repo-check",
            "--model", MODEL, "-c", f'model_reasoning_effort="{REASONING}"',
            "-c", 'sandbox_mode="read-only"', "--json", "-o", str(output),
            session_id, prompt,
        ]

    try:
        completed = subprocess.run(
            command, cwd=APP_DIR, text=True, stdout=subprocess.PIPE,
            stderr=subprocess.PIPE, timeout=180, check=False, env=os.environ.copy(),
        )
        if completed.returncode != 0:
            raise RuntimeError("Jules 暂时没有接通")
        if not session_id:
            for line in completed.stdout.splitlines():
                try:
                    event = json.loads(line)
                except (ValueError, TypeError, json.JSONDecodeError):
                    continue
                if event.get("type") == "thread.started":
                    new_id = str(event.get("thread_id", ""))
                    if new_id:
                        _SESSIONS[call_id] = new_id
                        break
        reply = output.read_text(encoding="utf-8").strip() if output.is_file() else ""
        if not reply:
            raise RuntimeError("Jules 没有返回内容")
        return reply[:4000]
    finally:
        output.unlink(missing_ok=True)


def tts_bytes(text: str) -> bytes:
    clean = re.sub(r"https?://\S+", "链接", re.sub(r"[*`#@\[\]|_>~]+", " ", text))[:800]
    if not clean.strip():
        return b""
    cjk = sum(1 for char in clean if "\u4e00" <= char <= "\u9fff")
    arabic = sum(1 for char in clean if "\u0600" <= char <= "\u06ff")
    if arabic > cjk and arabic >= 2:
        voice, rate, pitch = "ar-EG-ShakirNeural", "+0%", "+0Hz"
    elif cjk >= 2:
        voice, rate, pitch = "zh-CN-YunyangNeural", "-2%", "-2Hz"
    else:
        voice, rate, pitch = "en-US-BrianMultilingualNeural", "+0%", "+0Hz"
    path = TMP_DIR / f"tts-{uuid.uuid4().hex}.mp3"
    try:
        completed = subprocess.run(
            ["/usr/bin/python3", "-m", "edge_tts", "--voice", voice,
             f"--rate={rate}", f"--pitch={pitch}", "--text", clean,
             "--write-media", str(path)],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=60, check=False,
        )
        return path.read_bytes() if completed.returncode == 0 and path.is_file() else b""
    finally:
        path.unlink(missing_ok=True)


class Handler(BaseHTTPRequestHandler):
    def send_bytes(self, body: bytes, content_type: str, status: int = 200) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        self.wfile.write(body)

    def send_json(self, payload: dict[str, object], status: int = 200) -> None:
        self.send_bytes(json.dumps(payload, ensure_ascii=False).encode(),
                        "application/json; charset=utf-8", status)

    def do_GET(self) -> None:
        path = urlparse(self.path).path
        if path == "/health":
            self.send_json({"ok": True, "name": "Jules", "model": MODEL,
                            "reasoning": REASONING, "active_calls": len(_SESSIONS)})
            return
        if path in ("/", "/index.html") and INDEX.is_file():
            self.send_bytes(INDEX.read_bytes(), "text/html; charset=utf-8")
            return
        self.send_error(404)

    def do_POST(self) -> None:
        path = urlparse(self.path).path
        length = int(self.headers.get("Content-Length", 0) or 0)
        if path == "/stt":
            if length < 500 or length > 6_000_000:
                self.send_json({"error": "音频长度不正确"}, 400)
                return
            try:
                result = transcribe(self.rfile.read(length), self.headers.get("Content-Type", ""))
                self.send_json(result)
            except Exception:
                self.send_json({"error": "语音识别失败"}, 503)
            return

        if length > 12_000:
            self.send_json({"error": "请求过长"}, 413)
            return
        form = parse_qs(self.rfile.read(length).decode("utf-8", "replace"))
        call_id = valid_call_id(form.get("id", [""])[0])
        if path == "/reply":
            text = form.get("text", [""])[0].strip()
            if not call_id or not text:
                self.send_json({"error": "缺少通话信息"}, 400)
                return
            try:
                with call_lock(call_id):
                    reply = model_reply(call_id, text)
                self.send_json({"reply": reply, "model": MODEL, "reasoning": REASONING})
            except (RuntimeError, subprocess.TimeoutExpired):
                self.send_json({"error": "Jules 暂时没有接通，请再说一次"}, 503)
            return
        if path == "/tts":
            text = form.get("text", [""])[0].strip()
            audio = tts_bytes(text) if text else b""
            if not audio:
                self.send_json({"error": "语音生成失败"}, 503)
                return
            self.send_bytes(audio, "audio/mpeg")
            return
        if path == "/end":
            if call_id:
                with _STATE_LOCK:
                    _SESSIONS.pop(call_id, None)
                    _CALL_LOCKS.pop(call_id, None)
            self.send_json({"ok": True})
            return
        self.send_error(404)

    def log_message(self, *_args) -> None:
        pass


if __name__ == "__main__":
    threading.Thread(target=get_whisper, daemon=True).start()
    print(f"Jules voice call: http://localhost:{PORT}", flush=True)
    ThreadingHTTPServer((HOST, PORT), Handler).serve_forever()
