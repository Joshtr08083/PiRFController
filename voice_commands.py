import json
import os
import re
from pathlib import Path
from dotenv import load_dotenv

BASE_DIR = Path(__file__).parent
MODEL_DIR = BASE_DIR / "models"
EMBED_MODEL = "all-MiniLM-L6-v2"

load_dotenv(BASE_DIR / ".env")
os.environ.setdefault("HF_HUB_OFFLINE", "1")
os.environ.setdefault("MOONSHINE_VOICE_CACHE", str(MODEL_DIR / "moonshine"))

if not any(MODEL_DIR.glob(f"**/*{EMBED_MODEL}*/**/*.onnx")):
    print("Embedding model missing, going online to download it")
    os.environ["HF_HUB_OFFLINE"] = "0"    # this run only

# these must come after the environment is set
import numpy as np
import paho.mqtt.publish as publish
from fastembed import TextEmbedding
from moonshine_voice import ModelArch, Transcriber, get_model_for_language

THRESHOLD = float(os.getenv("THRESHOLD", "0.6"))
EARLY_THRESHOLD = float(os.getenv("EARLY_THRESHOLD", "0.75"))
INTENTS = {
    "lamp": ["turn on the lamp", "turn off the lamp", "lamp on", "lamp off", "lamp"],
    "overhead": ["turn on overhead", "turn off overhead", "overhead on", "overhead off", "overhead"],
    "window_on": ["turn window light on", "turn on the sconces", "sconces on", "window on"],
    "window_off": ["turn window light off", "turn off the sconces", "sconces off", "window off"],
    "all": ["turn on all lights", "lights", "why is it so dark in here", "all lights"]
}

REMOTES = {
    "lamp": "LampON",
    "overhead": "OverheadON",
    "window_on": "WindowON",
    "window_off": "WindowOFF",
}

size = os.getenv("MOONSHINE_MODEL", "small").upper()    # tiny or small
model_path, model_arch = get_model_for_language("en", ModelArch[f"{size}_STREAMING"])
stt = Transcriber(model_path=model_path, model_arch=model_arch)
stt.set_keyterms(["lamp", "overhead", "sconces", "window"])
embedder = TextEmbedding(f"sentence-transformers/{EMBED_MODEL}", cache_dir=str(MODEL_DIR))


def embed(texts):
    v = np.array(list(embedder.embed(texts)))
    return v / np.linalg.norm(v, axis=1, keepdims=True)


LABELS = [name for name, phrases in INTENTS.items() for _ in phrases]
EXAMPLES = embed([p for phrases in INTENTS.values() for p in phrases])


def new_stream():
    stream = stt.create_stream(update_interval=60)    # we trigger updates ourselves
    stream.start()
    return stream

def transcribe(stream, pcm):
    audio = np.frombuffer(pcm, dtype=np.int16).astype(np.float32) / 32768
    stream.add_audio(audio.tolist(), 16000)
    transcript = stream.update_transcription()
    return " ".join(line.text.strip() for line in transcript.lines)


def classify(text):
    print(f"Transcribed: {text}")
    scores = EXAMPLES @ embed([text])[0]
    
    best = int(scores.argmax())
    intent = LABELS[best] if scores[best] >= THRESHOLD else None

    # embeddings confuse on/off, so let the actual word decide
    if intent and intent.startswith("window_"):
        state = re.search(r"\b(on|off)\b", text.lower())
        intent = f"window_{state[1]}" if state else None

    return intent, float(scores[best])

def publish_remote_command(name):
    user = os.getenv("MQTT_USER")
    auth = {"username": user, "password": os.getenv("MQTT_PASSWORD")} if user else None
    try:
        publish.single("rf_rem/command",
                        json.dumps({"action": "play", "name": name}),
                        hostname="localhost", port=1883, auth=auth)
        print(f"Sent play: {name}")
    except Exception as e:
        print(f"MQTT publish failed: {e}")

def run_command(intent, text):
    if (intent in REMOTES):
        publish_remote_command(REMOTES.get(intent))
        return
    
    if (intent == "all"):
        publish_remote_command(REMOTES.get("lamp"))
        publish_remote_command(REMOTES.get("overhead"))
        publish_remote_command(REMOTES.get("window_on"))
        return
    
    print(f"Unknown intent {intent}")
            
def is_confident(intent, score):
    return intent is not None and score >= EARLY_THRESHOLD
