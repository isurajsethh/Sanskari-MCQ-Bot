import asyncio
import os
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

_MAIN_LOOP = asyncio.new_event_loop()
asyncio.set_event_loop(_MAIN_LOOP)

from telegram import Update
from telegram.ext import ApplicationBuilder

from bot_core.engine import QuizEngine
from bot_core.handlers import QuizBotHandlers, register_all_handlers
from bot_core.storage import BotStorage


class _HealthHandler(BaseHTTPRequestHandler):
    def do_GET(self) -> None:
        self.send_response(200)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(b"OK - Sanskari MCQ All in One Alive")

    def do_HEAD(self) -> None:
        self.send_response(200)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.end_headers()

    def log_message(self, format: str, *args: object) -> None:
        return


def _start_health_server() -> None:
    port_raw = os.getenv("PORT", "10000").strip()
    try:
        port = int(port_raw)
    except ValueError:
        port = 10000
    server = ThreadingHTTPServer(("0.0.0.0", port), _HealthHandler)
    t = threading.Thread(target=server.serve_forever, daemon=True)
    t.start()


async def _periodic_cleanup(storage: BotStorage, engine: QuizEngine) -> None:
    while True:
        await asyncio.sleep(90)
        storage.cleanup_temp_files(max_age_seconds=60)
        engine.purge_expired_entries()


async def _post_init(application) -> None:
    storage: BotStorage = application.bot_data["storage"]
    engine: QuizEngine = application.bot_data["engine"]
    asyncio.create_task(_periodic_cleanup(storage, engine))


def main() -> None:
    token = (os.getenv("BOT_TOKEN") or os.getenv("TOKEN") or "").strip()
    if not token:
        raise RuntimeError("BOT_TOKEN (या TOKEN) environment variable सेट नहीं है।")

    asyncio.set_event_loop(_MAIN_LOOP)
    _start_health_server()

    data_dir = (os.getenv("DATA_DIR") or "/tmp/sanskari_mcq_all_data").strip()
    storage = BotStorage(data_dir=data_dir)
    storage.cleanup_temp_files(max_age_seconds=0)
    engine = QuizEngine(storage=storage)
    handlers = QuizBotHandlers(storage=storage, engine=engine)

    app = (
        ApplicationBuilder()
        .token(token)
        .concurrent_updates(True)
        .post_init(_post_init)
        .build()
    )
    app.bot_data["storage"] = storage
    app.bot_data["engine"] = engine

    register_all_handlers(app, handlers)

    app.run_polling(
        allowed_updates=Update.ALL_TYPES,
        drop_pending_updates=True,
        stop_signals=None,
    )


if __name__ == "__main__":
    main()
