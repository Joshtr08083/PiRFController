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
import paho.mqtt.client as mqtt
from fastembed import TextEmbedding
from moonshine_voice import ModelArch, Transcriber, get_model_for_language

THRESHOLD = float(os.getenv("THRESHOLD", "0.6"))
EARLY_THRESHOLD = float(os.getenv("EARLY_THRESHOLD", "0.75"))

# stateful just means you can say on/off
DEVICES = {
    "lamp":     {"say": ["lamp", "desk", "wham"],            "stateful": False},
    "overhead": {"say": ["overhead", "ceiling"],             "stateful": False},
    "window":   {"say": ["window", "sconces", "sconce"],     "stateful": True},
    "fan":      {"say": ["fan"],                             "stateful": True},
    "all":      {"say": ["all", "lights", "everything"],     "stateful": True},
}

# not really needed tbh, but leave for now
SCENES = {
    ("all", "off"): ["night mode", "goodnight", "bedtime", "turn out the lights"],
    ("all", "on"):  ["why is it so dark in here", "i can't see"],
}

# mqtt remote names, this will need to manually updated unless i add some auto check later but unlikely
REMOTES = {
    "lamp": "LampON",
    "overhead": "OverheadON",
    "window_on": "WindowON",
    "window_off": "WindowOFF",
    "fan_on": "FanOn1",
    "fan_off": "FanOff",
}

# group remote
GROUPS = {
    "all_on":  ["lamp", "overhead", "window_on"],
    "all_off": ["lamp", "overhead", "window_off"],
}

size = os.getenv("MOONSHINE_MODEL", "small").upper()    # tiny or small
model_path, model_arch = get_model_for_language("en", ModelArch[f"{size}_STREAMING"])
stt = Transcriber(model_path=model_path, model_arch=model_arch)
stt.set_keyterms(["lamp", "overhead", "sconces", "window", "fan", "lights"])
embedder = TextEmbedding(f"sentence-transformers/{EMBED_MODEL}", cache_dir=str(MODEL_DIR))


def embed(texts):
    v = np.array(list(embedder.embed(texts)))
    return v / np.linalg.norm(v, axis=1, keepdims=True)

# fuzzy fallback examples: (phrase, (device, implied_state))
_examples = [(p, (name, None)) for name, d in DEVICES.items() for p in d["say"]]
_examples += [(p, target) for target, phrases in SCENES.items() for p in phrases]
EXAMPLES = embed([p for p, _ in _examples])
LABELS = [label for _, label in _examples]

KEYWORDS = {
    name: re.compile(r"\b(?:%s)\b" % "|".join(map(re.escape, d["say"])))
    for name, d in DEVICES.items()
}
STATE_RE = re.compile(r"\b(on|off)\b")

client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2)
if os.getenv("MQTT_USER"):
    client.username_pw_set(os.getenv("MQTT_USER"), os.getenv("MQTT_PASSWORD"))
client.connect_async("localhost", 1883)
client.loop_start()

def new_stream():
    stream = stt.create_stream(update_interval=60) 
    stream.start()
    return stream

def transcribe(stream, pcm):
    audio = np.frombuffer(pcm, dtype=np.int16).astype(np.float32) / 32768
    stream.add_audio(audio.tolist(), 16000)
    transcript = stream.update_transcription()
    return " ".join(line.text.strip() for line in transcript.lines)

def detect_state(text):
    """Last clear 'on'/'off' in the text, or None. Works for any device."""
    found = STATE_RE.findall(text)
    return found[-1] if found else None


# map state to device if needed (_on)
def to_intent(device, state):
    if not DEVICES[device]["stateful"]:
        return device                              
    return f"{device}_{state}" if state else None      


def classify(text):
    print(f"Transcribed: {text}")
    t = text.lower().strip()
    if not t:
        return None, 0.0

    state = detect_state(t)
    
    # try to match directly
    device, implied, score = None, None, 1.0
    for name, rx in KEYWORDS.items():
        if rx.search(t):
            device = name
            break

    # check intent otherwise
    if device is None:
        rest = STATE_RE.sub("", t).strip()
        if not rest:
            return None, 0.0    
        scores = EXAMPLES @ embed([rest])[0]
        best = int(scores.argmax())
        score = float(scores[best])
        if score < THRESHOLD:
            return None, score
        device, implied = LABELS[best]

    return to_intent(device, state or implied), score


def publish_mqtt_command(name):
    client.publish("rf_rem/command", json.dumps({"action": "play", "name": name}))
    print(f"Sent play: {name}")


def run_command(intent, text):
    if intent in REMOTES:
        publish_mqtt_command(REMOTES[intent])
    elif intent in GROUPS:
        for key in GROUPS[intent]:
            publish_mqtt_command(REMOTES[key])
    else:
        print(f"Unknown intent {intent}")


def is_confident(intent, score):
    return intent is not None and score >= EARLY_THRESHOLD