#!/usr/bin/env bash
# Download Qwen3-TTS 1.7B VoiceDesign GGUF models (CrispASR format) into ./models.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
DEST="${1:-${VOICE_DESIGN_MODELS_DIR:-$SCRIPT_DIR/../models}}"
mkdir -p "$DEST"

URLS=(
  "https://huggingface.co/cstr/qwen3-tts-1.7b-voicedesign-GGUF/resolve/main/qwen3-tts-12hz-1.7b-voicedesign-q8_0.gguf"
  "https://huggingface.co/cstr/qwen3-tts-tokenizer-12hz-GGUF/resolve/main/qwen3-tts-tokenizer-12hz.gguf"
)

for url in "${URLS[@]}"; do
  name="$(basename "$url")"
  out="$DEST/$name"
  if [[ -s "$out" ]]; then
    echo "exists:  $out ($(du -h "$out" | cut -f1))"
    continue
  fi
  echo "fetching: $name"
  curl -fL --retry 3 -C - -o "$out.part" "$url"
  mv "$out.part" "$out"
  echo "$url" > "$out.src"
done

echo "---"
ls -lh "$DEST"/*.gguf
