#!/usr/bin/env python3
"""Receives audio from ESP32 mics and saves the loudest stream as a WAV file."""
import asyncio
import json
from pathlib import Path
from voice_commands import new_stream, transcribe, classify, is_confident, run_command
import os
from dotenv import load_dotenv

load_dotenv()

PORT = PORT = int(os.getenv("PORT", "65515"))
WINDOW = 0.25       # seconds to wait for other mics
IDLE_TIMEOUT = 3    # give up on a connection that goes quiet
OUT_DIR = Path("recordings")

candidates = []
busy = False

# about 0.3s of audio
STEP = 9600

async def listen(reader, device_id):
    audio = bytearray()

    async def receive():
        try:
            while chunk := await asyncio.wait_for(reader.read(4096), IDLE_TIMEOUT):
                audio.extend(chunk)
        except (asyncio.TimeoutError, ConnectionError):
            pass

    stream = new_stream()
    receiver = asyncio.create_task(receive())
    previous, fed = None, 0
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
            text = await asyncio.to_thread(transcribe, stream, chunk)
            intent, score = classify(text) if text else (None, 0.0)
            print(f"[{device_id}] {text!r} -> {intent} ({score:.2f})")

            if finished or (intent and score >= 0.9) or (intent == previous and is_confident(intent, score)):
                break
            previous = intent
    finally:
        receiver.cancel()
        stream.close()

    if intent:
        run_command(intent, text)

async def handle(reader, writer):
    global busy
    try:
        header = json.loads(await asyncio.wait_for(reader.readline(), IDLE_TIMEOUT))
        device_id, volume = str(header["id"]), float(header["volume"])
    except (asyncio.TimeoutError, ConnectionError, ValueError, KeyError, TypeError):
        writer.close()
        return

    print(f"{device_id} connected, volume {volume:.1f} dB")
    if busy:
        writer.close()
        return

    candidates.append((volume, device_id, reader, writer))
    if len(candidates) > 1:    # the first connection runs the contest
        return

    await asyncio.sleep(WINDOW)
    busy = True
    candidates.sort(key=lambda c: c[0], reverse=True)
    (_, winner, win_reader, win_writer), *losers = candidates
    candidates.clear()
    for *_, loser_writer in losers:
        loser_writer.close()

    try:
        print(f"Recording from {winner}")
        await listen(win_reader, winner)
    finally:
        print(f"Recording stopped with {winner}")
        win_writer.close()
        busy = False


async def main():
    server = await asyncio.start_server(handle, "0.0.0.0", PORT)
    print(f"Listening on port {PORT}")
    async with server:
        await server.serve_forever()


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        pass
