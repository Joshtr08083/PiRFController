import numpy as np
from faster_whisper import WhisperModel
from fastembed import TextEmbedding
import os
from pathlib import Path
from dotenv import load_dotenv
import re

load_dotenv()
os.environ.setdefault("HF_HUB_OFFLINE", "1") 
MODEL_DIR = Path(__file__).parent / "models"

THRESHOLD = float(os.getenv("THRESHOLD", "0.6"))  # raise if random speech triggers commands
EARLY_THRESHOLD = float(os.getenv("EARLY_THRESHOLD", "0.75"))

INTENTS = {
    "lamp": ["turn on the lamp", "turn off the lamp", "lamp on", "lamp off", "lamp"],
    "overhead": ["turn on overhead", "turn off overhead", "room light on", "room light off", "big ass light on", "big ass light off", "ceiling"],
    "window_on": ["turn window light on", "turn on the sconces", "sconces on", "window on"],
    "window_off": ["turn window light off", "turn off the sconces", "sconces off", "window off"]
}

stt = WhisperModel(os.getenv("WHISPER_MODEL", "base.en"), device="cpu", compute_type="int8")
embedder = TextEmbedding("sentence-transformers/all-MiniLM-L6-v2", cache_dir=str(MODEL_DIR))


def embed(texts):
    v = np.array(list(embedder.embed(texts)))
    return v / np.linalg.norm(v, axis=1, keepdims=True)


LABELS = [name for name, phrases in INTENTS.items() for _ in phrases]
EXAMPLES = embed([p for phrases in INTENTS.values() for p in phrases])


def transcribe(pcm):
    if len(pcm) < 2:
        return ""
    audio = np.frombuffer(pcm[:len(pcm) // 2 * 2], dtype=np.int16).astype(np.float32) / 32768
    segments, _ = stt.transcribe(audio, language="en", beam_size=1, vad_filter=True)
    return " ".join(s.text.strip() for s in segments)


def classify(text):
    scores = EXAMPLES @ embed([text])[0]
    best = int(scores.argmax())
    intent = LABELS[best] if scores[best] >= THRESHOLD else None

    # embeddings confuse on/off, so let the actual word decide
    if intent and intent.startswith("window_"):
        state = re.search(r"\b(on|off)\b", text.lower())
        intent = f"window_{state[1]}" if state else None

    return intent, float(scores[best])


def run_command(intent, text):
    match intent:
        case "lamp":
            print("lamp toggle")
        case "overhead":
            print("overhead toggle")
        case "window_on":
            print("window on")
        case "window_off":
            print("window off")
        case _:
            print("Unknown intent")

def is_confident(intent, score):
    return intent is not None and score >= EARLY_THRESHOLD

# def handle_audio(device_id, pcm):
#     text = transcribe(pcm)
#     if not text:
#         print("Heard nothing")
#         return
#     intent, score = classify(text)
#     print(f"[{device_id}] {text!r} -> {intent} ({score:.2f})")
#     if intent:
#         run_command(intent, text)