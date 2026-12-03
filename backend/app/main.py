"""FastAPI entry point.

    uvicorn app.main:app --host 0.0.0.0 --port 8000

Run a SINGLE worker: rooms live in this process's memory.
"""
from __future__ import annotations

import os
from pathlib import Path

from fastapi import FastAPI, WebSocket
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles

from .rooms import RoomManager
from .server import handle_socket

manager = RoomManager()
app = FastAPI(title="Bluff Check", docs_url=None, redoc_url=None)

origins = [o.strip() for o in os.getenv("ALLOWED_ORIGINS", "*").split(",") if o.strip()]
app.add_middleware(CORSMiddleware, allow_origins=origins, allow_methods=["GET"], allow_headers=["*"])


@app.get("/health")
async def health() -> dict:
    return {"ok": True, "rooms": len(manager.rooms)}


@app.websocket("/ws")
async def websocket_endpoint(websocket: WebSocket) -> None:
    await handle_socket(websocket, manager)


# Serve the web client from the same server (simplest deploy). If you host the
# frontend separately (Vercel / Cloudflare Pages), this mount is simply unused.
FRONTEND_DIR = Path(os.getenv("FRONTEND_DIR", Path(__file__).resolve().parents[2] / "frontend"))
if FRONTEND_DIR.is_dir():
    app.mount("/", StaticFiles(directory=FRONTEND_DIR, html=True), name="frontend")
