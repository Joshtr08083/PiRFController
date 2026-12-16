#!/usr/bin/env python3
"""Receives audio from ESP32 mics and saves the loudest stream as a WAV file."""
import asyncio
import json
from pathlib import Path
from voice_commands import handle_audio
import os
from dotenv import load_dotenv

load_dotenv()

PORT = PORT = int(os.getenv("PORT", "65515"))
WINDOW = 0.25       # seconds to wait for other mics
IDLE_TIMEOUT = 3    # give up on a connection that goes quiet
OUT_DIR = Path("recordings")

candidates = []
busy = False


async def receive_audio(reader):
    audio = bytearray()
    try:
        while chunk := await asyncio.wait_for(reader.read(4096), IDLE_TIMEOUT):
            audio.extend(chunk)
    except (asyncio.TimeoutError, ConnectionError):
        print("Connection dropped, keeping what arrived")
    return bytes(audio)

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
        audio = await receive_audio(win_reader)
        await asyncio.to_thread(handle_audio, winner, audio)
    finally:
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