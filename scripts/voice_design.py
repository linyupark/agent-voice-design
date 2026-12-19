#!/usr/bin/env python3
"""Tiny stdlib-only CLI client for the agent-voice-design service.

Examples:
  python3 scripts/voice_design.py \
    -i "一位三十岁左右的女性配音员，声音温和清亮，语速适中，适合科普旁白。" \
    -t "光是沿着直线传播的。当它遇到不透明的物体时，会在后面留下影子。" \
    -l zh --seed 42 -o ref.wav

  # preview line built into the service (no text needed)
  python3 scripts/voice_design.py -i "A warm, friendly male narrator, slow pace" -l en -o preview.wav

Environment:
  VOICE_DESIGN_URL      service base URL (default http://127.0.0.1:8093)
  VOICE_DESIGN_API_KEY  optional API key (sent as X-API-Key)
"""

from __future__ import annotations

import argparse
import base64
import json
import os
import sys
import urllib.error
import urllib.request
from pathlib import Path

DEFAULT_URL = os.environ.get("VOICE_DESIGN_URL", "http://127.0.0.1:8093")
DEFAULT_KEY = os.environ.get("VOICE_DESIGN_API_KEY", "")


def main() -> int:
    p = argparse.ArgumentParser(description="Call the agent-voice-design service.")
    p.add_argument("-i", "--instruct", required=True, help="Voice description (natural language).")
    p.add_argument("-t", "--text", default=None, help="Text to speak (omit for built-in preview line).")
    p.add_argument("--text-file", default=None, help="Read text from a UTF-8 file.")
    p.add_argument("-l", "--language", default=None, help="zh/en/ja/ko/de/fr/ru/pt/es/it/auto")
    p.add_argument("--seed", type=int, default=None, help="Sampling seed (vary to audition candidates).")
    p.add_argument("--speed", type=float, default=None, help="Tempo factor 0.5-2.0 (ffmpeg atempo).")
    p.add_argument("-f", "--format", choices=["wav", "mp3"], default="wav")
    p.add_argument("-o", "--out", default=None, help="Output file (default voice-design.<format>).")
    p.add_argument("--url", default=DEFAULT_URL, help="Service base URL.")
    p.add_argument("--key", default=DEFAULT_KEY, help="API key (X-API-Key).")
    p.add_argument("--timeout", type=float, default=2400.0, help="HTTP timeout seconds.")
    args = p.parse_args()

    text = args.text
    if args.text_file:
        text = Path(args.text_file).read_text(encoding="utf-8").strip()

    body = {
        "instruct": args.instruct,
        "format": args.format,
        "as_json": True,
    }
    if text:
        body["text"] = text
    if args.language:
        body["language"] = args.language
    if args.seed is not None:
        body["seed"] = args.seed
    if args.speed is not None:
        body["speed"] = args.speed

    headers = {"Content-Type": "application/json"}
    if args.key:
        headers["X-API-Key"] = args.key

    req = urllib.request.Request(
        args.url.rstrip("/") + "/design",
        data=json.dumps(body, ensure_ascii=False).encode("utf-8"),
        headers=headers,
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=args.timeout) as resp:
            data = json.load(resp)
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", "replace")
        sys.stderr.write(f"HTTP {exc.code}: {detail}\n")
        return 1
    except urllib.error.URLError as exc:
        sys.stderr.write(f"request failed: {exc}\n")
        return 2

    audio = base64.b64decode(data.pop("audio_b64"))
    out = args.out or f"voice-design.{data.get('format', args.format)}"
    Path(out).write_bytes(audio)

    data["out"] = out
    data["bytes"] = len(audio)
    print(json.dumps(data, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
