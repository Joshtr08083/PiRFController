#!/usr/bin/env python3
"""Receives audio from ESP32 mics, picks the mic closest to the speaker, and runs its audio through
speech-to-text and intent matching. Set REC_AUDIO=1 in .env to keep the audio for debugging."""
import asyncio
import json
import os
import time
import wave
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from dotenv import load_dotenv

load_dotenv()

from voice_commands import new_stream, transcribe, classify, is_confident, run_command, levels

PORT = int(os.getenv("PORT", "65515"))
WINDOW = float(os.getenv("WINDOW", "0.8"))       # seconds to wait for other mics
IDLE_TIMEOUT = 3                                  # give up on a connection that goes quiet

# Which number from the ESP32 header decides the winner:
#   score = estimated speech level at the mic (default)
#   peak  = level of the loudest frames, noise included
#   snr   = peak minus the board's own noise floor (what the old firmware sent as "volume")
SCORE_KEY = os.getenv("SCORE_KEY", "score")

# Wake-up timing on top of the level. The board closest to the speaker tends to hear the wake word
# first even when it isn't the loudest (a few dB of mic sensitivity mismatch can outweigh a 1-2 m
# difference in a small room), so every millisecond a board woke after the earliest one costs it this
# many dB before the contest is decided. 0 = rank on level alone.
DELAY_DB_PER_MS = float(os.getenv("DELAY_DB_PER_MS", "0.15"))

# REC_AUDIO=1  save the audio the Pi received after the wake word to ./audio_logs/ as a WAV
# REC_AUDIO=2  also save a second WAV with the gain applied, i.e. exactly what the model heard
REC_AUDIO = int(os.getenv("REC_AUDIO", "0") or 0)
LOG_DIR = Path(os.getenv("AUDIO_LOG_DIR", "audio_logs"))

SAMPLE_RATE = 16000

candidates = []
busy = False

# about 0.3s of audio
STEP = 9600


@dataclass
class Candidate:
    device_id: str
    score: float          # the number the contest is decided on
    info: dict            # everything the ESP32 reported
    arrived: float        # time.monotonic() when the header was read
    detected: float       # when the board heard the wake word: arrived, minus its own reported lag if any
    reader: asyncio.StreamReader
    writer: asyncio.StreamWriter


def save_wav(path, pcm):
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(SAMPLE_RATE)
        w.writeframes(bytes(pcm[: len(pcm) // 2 * 2]))


def log_recording(device_id, rx_audio, session, text, intent):
    """Write the debug WAV(s) and one line of context for them. Never lets a logging problem break a command."""
    try:
        LOG_DIR.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        name = f"{stamp}_{device_id}"
        save_wav(LOG_DIR / f"{name}.wav", rx_audio)
        if REC_AUDIO >= 2:
            save_wav(LOG_DIR / f"{name}_stt.wav", session.processed)
        peak, rms = levels(bytes(rx_audio))
        with open(LOG_DIR / "transcripts.log", "a") as f:
            f.write(
                f"{name}.wav\trx peak {peak:.1f} dBFS, rms {rms:.1f} dBFS\t"
                f"gain {session.gain.db:+.1f} dB\ttext={text!r}\tintent={intent}\n"
            )
        print(f"Saved {LOG_DIR / (name + '.wav')} (peak {peak:.1f} dBFS, rms {rms:.1f} dBFS, gain {session.gain.db:+.1f} dB)")
    except OSError as e:
        print(f"Could not save audio log: {e}")


async def listen(reader, device_id):
    audio = bytearray()

    async def receive():
        try:
            while chunk := await asyncio.wait_for(reader.read(4096), IDLE_TIMEOUT):
                audio.extend(chunk)
        except (asyncio.TimeoutError, ConnectionError):
            pass

    session = new_stream()
    receiver = asyncio.create_task(receive())
    previous, fed = None, 0
    text, intent = "", None
    try:
        while True:
            finished = receiver.done()
            if not finished and len(audio) - fed < STEP:
                await asyncio.sleep(0.05)
                continue
            end = len(audio) // 2 * 2
            chunk = bytes(audio[fed:end])
            fed = end
            if finished:
                chunk += bytes(9600)    # silence, to force a last update
            text = await asyncio.to_thread(transcribe, session, chunk)
            intent, score = classify(text) if text else (None, 0.0)
            print(f"[{device_id}] {text!r} -> {intent} ({score:.2f})  [gain {session.gain.db:+.1f} dB]")

            if finished or (intent and score >= 0.9) or (intent == previous and is_confident(intent, score)):
                break
            previous = intent
    finally:
        receiver.cancel()
        session.close()
        if REC_AUDIO:    # in finally so a crash inside the model still leaves the audio behind
            log_recording(device_id, audio, session, text, intent)

    if intent:
        run_command(intent, text)


def score_of(info):
    """The number a candidate is ranked on, chosen with SCORE_KEY."""
    if SCORE_KEY == "snr":
        return float(info["peak"]) - float(info["floor"])
    if SCORE_KEY == "peak":
        return float(info["peak"])
    return float(info["volume"])


def rank_candidates(cands):
    """[(rank, woke_after_ms, candidate)], best first.

    rank = level score minus DELAY_DB_PER_MS for every ms the board woke after the earliest one.
    Ties go to the board that arrived first (sorted() is stable).
    """
    earliest = min(c.detected for c in cands)
    rows = []
    for c in cands:
        delay_ms = (c.detected - earliest) * 1000
        rows.append((c.score - DELAY_DB_PER_MS * delay_ms, delay_ms, c))
    rows.sort(key=lambda r: r[0], reverse=True)
    return rows


def describe(rank, delay_ms, c, first_arrival):
    peak, floor = c.info.get("peak"), c.info.get("floor")
    extra = f", peak {peak:.1f}, floor {floor:.1f}" if peak is not None and floor is not None else ""
    lag = c.info.get("lag")
    lag_txt = f", lag {lag:.0f}" if lag is not None else ""
    arrived = (c.arrived - first_arrival) * 1000
    return (f"{c.device_id}: rank {rank:.1f} | score {c.score:.1f} dB{extra} | "
            f"woke +{delay_ms:.0f} ms (arrived +{arrived:.0f}{lag_txt})")


async def handle(reader, writer):
    global busy
    try:
        header = json.loads(await asyncio.wait_for(reader.readline(), IDLE_TIMEOUT))
        info = {k: v for k, v in header.items() if k != "id"}
        info["volume"] = float(header["volume"])
        for k in ("peak", "floor", "lag"):          # sent by newer firmware, optional
            if k in header:
                info[k] = float(header[k])
        if SCORE_KEY in ("snr", "peak") and not {"peak", "floor"} <= info.keys():
            raise KeyError(SCORE_KEY)
        device_id = str(header["id"])
        score = score_of(info)
    except (asyncio.TimeoutError, ConnectionError, ValueError, KeyError, TypeError, AttributeError):
        writer.close()
        return

    now = time.monotonic()
    if busy:
        print(f"{device_id} woke while a command was being handled, ignored")
        writer.close()
        return

    # lag = how long the board sat between hearing the wake word and sending this header (mostly its
    # Wi-Fi connect). Taking it off puts every board on the same clock: when it heard the word.
    lag_s = min(max(info.get("lag", 0.0), 0.0), 5000.0) / 1000
    candidates.append(Candidate(device_id, score, info, now, now - lag_s, reader, writer))
    if len(candidates) > 1:    # the first connection runs the contest
        return

    await asyncio.sleep(WINDOW)
    busy = True
    rows = rank_candidates(candidates)
    first_arrival = min(c.arrived for c in candidates)
    by_level = max(candidates, key=lambda c: c.score)    # who level alone would have picked
    candidates.clear()
    winner = rows[0][2]
    losers = [c for _, _, c in rows[1:]]

    print("Wake contest:")
    for rank, delay_ms, c in rows:
        print(f"  {'->' if c is winner else '  '} {describe(rank, delay_ms, c, first_arrival)}")
    if by_level is not winner:
        print(f"  (level alone would have picked {by_level.device_id}; wake-up timing changed the result)")
    for loser in losers:
        loser.writer.close()

    try:
        print(f"Recording from {winner.device_id}")
        await listen(winner.reader, winner.device_id)
    finally:
        print(f"Recording stopped with {winner.device_id}")
        winner.writer.close()
        busy = False


async def main():
    server = await asyncio.start_server(handle, "0.0.0.0", PORT)
    print(f"Listening on port {PORT} (score key: {SCORE_KEY}, delay penalty {DELAY_DB_PER_MS} dB/ms, "
          f"window {WINDOW:.1f}s, REC_AUDIO={REC_AUDIO})")
    async with server:
        await server.serve_forever()


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        pass