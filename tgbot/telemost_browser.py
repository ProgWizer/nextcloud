"""Join Telemost as a visible guest and directly capture the audio it hears."""
import re
import time
from urllib.parse import urlsplit
from telemost_bridge import MAX_BYTES, write_json

ORIGIN = "https://telemost.yandex.ru"
END_CALL = "Выйти из встречи"
WAITING = re.compile(r"комнат[аеуы] ожидания|организатор.*впустит|ожидайте допуска", re.I)


class CaptureError(RuntimeError):
    pass


def frames(page):
    return [frame for frame in page.frames if urlsplit(frame.url).netloc == "telemost.yandex.ru"]


def visible(locator):
    try:
        matches = [item for item in locator.all() if item.is_visible()]
        return matches[0] if len(matches) == 1 else None
    except Exception:
        return None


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


class CallMonitor:
    """UI gaps are not an end signal; an empty call is allowed before others join."""
    def __init__(self):
        self.seen_others = False
        self.alone_since = None
        self.disconnected_since = None
        self.had_gap = False

    def observe(self, has_call, count, now):
        if not has_call:
            self.had_gap = True
            if self.disconnected_since is None:
                self.disconnected_since = now
            return "connection_lost" if now - self.disconnected_since >= 45 else None
        self.disconnected_since = None
        if count is not None and count >= 2:
            self.seen_others = True
            self.alone_since = None
        elif count == 1 and self.seen_others:
            if self.alone_since is None:
                self.alone_since = now
            if now - self.alone_since >= 90:
                return "participants_left"
        else:
            self.alone_since = None
        return None


def record_in_context(context, url, run, limit, max_bytes, audio):
    from telemost_audio import recover
    def state(phase):
        write_json(run / "status.json", {"phase": phase, "updated_at": int(time.time()),
                                         "capture": audio.mode})
    def cancelled():
        return (run / "stop.json").is_file()
    def wait(page, condition, seconds, error):
        return wait_for(page, condition, seconds, error, cancelled=cancelled)

    page = context.new_page()
    state("connecting")
    page.goto(url, wait_until="domcontentloaded", timeout=25000)
    initial = wait(page, lambda: guest_form(page) or button(page, "Продолжить в браузере"),20,"guest_form")
    if not isinstance(initial,tuple):
        initial.click(timeout=5000)
    frame, field = wait(page,lambda:guest_form(page),20,"guest_form")
    # The participant name makes the recording bot's purpose visible in the call.
    field.fill("Транскрибатор — запись",timeout=5000)
    for device in ("микрофон","камеру"):
        enabled = button(frame,"Выключить "+device)
        if enabled is not None:
            enabled.click(timeout=3000)
        wait(page,lambda:button(frame,"Включить "+device),5,"device_state")
    # Warm the local encoder before joining, so the first audible words are
    # captured too. Lobby-only audio is never published as a recorded meeting.
    (run/"prejoin-audio").touch()
    audio.start()
    wait(page,lambda:button(frame,"Подключиться"),5,"guest_form").click(timeout=5000)
    reported_wait = False
    def in_call():
        nonlocal reported_wait
        current = find_call(page)
        if current is not None:
            return current
        if not reported_wait and any(visible(f.get_by_text(WAITING)) is not None for f in frames(page)):
            reported_wait = True
            state("waiting_admission")
        return None
    wait(page,in_call,120,"admission_timeout")
    (run/"admitted").touch()
    # Local capture starts immediately after admission. No provider recording
    # control, participant-count prerequisite, download event or recording badge.
    state("recording")
    monitor = CallMonitor()
    until = time.monotonic()+limit
    reason = "duration_limit"
    previous_phase = "recording"
    while time.monotonic()<until:
        if cancelled():
            reason = "user_stop"
            break
        audio.checkpoint()
        frame = find_call(page)
        count = None
        if frame is not None:
            control = button(frame,"Участники")
            if control is not None:
                match = re.search(r"\d+",control.inner_text(timeout=2000))
                count = int(match.group()) if match else None
        end = monitor.observe(frame is not None,count,time.monotonic())
        phase = "recording" if frame is not None else "reconnecting"
        if phase != previous_phase:
            state(phase)
            previous_phase = phase
        if end:
            reason = end
            break
        page.wait_for_timeout(1000)
    if monitor.had_gap and reason in {"user_stop","participants_left"}:
        reason = "connection_gap"
    state("saving")
    audio.stop()
    partial = reason in {"duration_limit","connection_lost","connection_gap"}
    result = recover(run,max_bytes,reason,partial=partial)
    if result is None:
        raise CaptureError("local_screen_unavailable" if audio.display else "local_audio_unavailable")
    return result


def launch_screen_browser(playwright, environment):
    from telemost_audio import SCREEN_SIZE
    return playwright.chromium.launch(channel="chrome", headless=False, chromium_sandbox=True,
        args=["--use-fake-device-for-media-stream", "--kiosk", "--window-position=0,0",
              "--window-size=" + SCREEN_SIZE.replace('x', ',')], env=environment)


def capture(url, run, limit, max_bytes=MAX_BYTES):
    from playwright.sync_api import sync_playwright
    from telemost_audio import AudioCapture, isolated_display, recover
    try:
        with isolated_display() as display, AudioCapture(run,max_bytes,display=display) as audio, sync_playwright() as pw:
            browser = launch_screen_browser(pw, audio.environment)
            try:
                context = browser.new_context(locale="ru-RU",accept_downloads=False,no_viewport=True)
                context.grant_permissions(["microphone","camera"],origin=ORIGIN)
                return record_in_context(context,url,run,limit,max_bytes,audio)
            finally:
                browser.close()
    except BaseException as error:
        reason = str(error) if isinstance(error,CaptureError) else "interrupted"
        if recover(run,max_bytes,reason):
            return
        raise
