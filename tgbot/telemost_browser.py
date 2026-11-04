"""Guest recording with the supported Telemost browser controls."""
from pathlib import Path
import re
import subprocess
import time
from urllib.parse import urlsplit

from telemost_bridge import MAX_BYTES, RECORDING, write_json

ORIGIN = "https://telemost.yandex.ru"
END_CALL = "Выйти из встречи"
WAITING = re.compile(r"комнат[аеуы] ожидания|организатор.*впустит|ожидайте допуска", re.I)


class CaptureError(RuntimeError):
    pass


def frames(page):
    return [frame for frame in page.frames if urlsplit(frame.url).netloc == "telemost.yandex.ru"]


def visible(locator):
    matches = [item for item in locator.all() if item.is_visible()]
    return matches[0] if len(matches) == 1 else None


def button(frame, label):
    return visible(frame.get_by_role("button", name=label, exact=True))


def guest_form(page):
    for frame in frames(page):
        field = visible(frame.get_by_role("textbox"))
        if field is not None and button(frame, "Подключиться") is not None:
            return frame, field
    return None


def find_call(page):
    return next((frame for frame in frames(page) if button(frame, END_CALL) is not None), None)


def wait_for(page, condition, seconds, error, *, cancelled=lambda: False):
    until = time.monotonic() + seconds
    while time.monotonic() < until:
        if cancelled():
            raise CaptureError("cancelled")
        if (value := condition()) is not None:
            return value
        page.wait_for_timeout(300)
    raise CaptureError(error)


def capture(url, run, limit, max_bytes=MAX_BYTES):
    from playwright.sync_api import sync_playwright

    def state(phase):
        write_json(run / "status.json", {"phase": phase})

    def cancelled():
        return (run / "stop.json").is_file()

    def wait(page, condition, seconds, error):
        return wait_for(page, condition, seconds, error, cancelled=cancelled)

    with sync_playwright() as pw:
        browser = pw.chromium.launch(channel="chrome", headless=False, chromium_sandbox=True,
                                    args=["--use-fake-device-for-media-stream"])
        try:
            context = browser.new_context(locale="ru-RU", accept_downloads=True)
            context.grant_permissions(["microphone", "camera"], origin=ORIGIN)
            page = context.new_page()
            downloads = []
            page.on("download", lambda download: downloads.append(download))
            state("connecting")
            page.goto(url, wait_until="domcontentloaded", timeout=25000)
            initial = wait(page, lambda: guest_form(page) or button(page, "Продолжить в браузере"),
                           20, "guest_form")
            if not isinstance(initial, tuple):
                initial.click(timeout=5000)
            frame, field = wait(page, lambda: guest_form(page), 20, "guest_form")
            field.fill("Транскрибатор", timeout=5000)
            for device in ("микрофон", "камеру"):
                enabled = button(frame, "Выключить " + device)
                if enabled is not None:
                    enabled.click(timeout=3000)
                wait(page, lambda: button(frame, "Включить " + device), 5, "device_state")
            wait(page, lambda: button(frame, "Подключиться"), 5, "guest_form").click(timeout=5000)

            reported_wait = False

            def in_call():
                nonlocal reported_wait
                if (call := find_call(page)) is not None:
                    return call
                if not reported_wait and any(visible(candidate.get_by_text(WAITING)) is not None
                                             for candidate in frames(page)):
                    reported_wait = True
                    state("waiting_admission")
                return None

            frame = wait(page, in_call, 120, "admission_timeout")
            state("waiting_participants")

            def participants():
                control = button(frame, "Участники")
                if control is None:
                    return None
                match = re.search(r"\d+", control.inner_text(timeout=2000))
                return int(match.group()) if match else None

            wait(page, lambda: True if (participants() or 0) >= 2 else None, 120, "empty_meeting")
            wait(page, lambda: button(frame, "Ещё"), 5, "record_unavailable").click(timeout=5000)
            record = wait(page, lambda: visible(frame.get_by_text("Записать на компьютер", exact=True)),
                          8, "record_unavailable")
            if not record.is_enabled():
                raise CaptureError("record_unavailable")
            record.click(timeout=5000)
            badge = frame.get_by_text("Запись", exact=True)
            direct = frame.get_by_role("button", name="Остановить запись", exact=True)
            wait_for(page, lambda: visible(direct) or visible(badge), 15, "record_unconfirmed")
            state("recording")
            until = time.monotonic() + limit
            alone_since = None
            while time.monotonic() < until and not cancelled() and not downloads:
                if find_call(page) is None:
                    break
                count = participants()
                if count == 1:
                    alone_since = alone_since or time.monotonic()
                    if time.monotonic() - alone_since >= 12:
                        break
                else:
                    alone_since = None
                page.wait_for_timeout(1000)
            if not downloads and find_call(page) is not None:
                if (stop := visible(direct)) is not None:
                    stop.click(timeout=5000)
                else:
                    marker = visible(badge)
                    if marker is None:
                        raise CaptureError("file_unavailable")
                    marker.hover(timeout=5000)
                    frame.get_by_text("Остановить", exact=True).click(timeout=5000)
            state("saving")
            download = wait_for(page, lambda: downloads[0] if downloads else None, 40, "file_unavailable")
            # Wait for completion before accessing the browser's temporary file.
            source = Path(download.path())
            if not 0 < source.stat().st_size <= max_bytes:
                raise CaptureError("recording_size")
            temporary = run / "recording.part"
            download.save_as(temporary)
            audio = subprocess.run([
                "ffprobe", "-v", "error", "-select_streams", "a:0", "-show_entries",
                "stream=codec_name", "-of", "csv=p=0", str(temporary),
            ], check=True, capture_output=True, timeout=15)
            if not audio.stdout.strip():
                raise CaptureError("no_audio")
            temporary.chmod(0o660)
            temporary.replace(run / RECORDING)
            write_json(run / "status.json", {"phase": "ready", "size": source.stat().st_size})
        finally:
            browser.close()
