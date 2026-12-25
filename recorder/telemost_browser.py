"""Join Telemost as a visible guest and directly capture the audio it hears."""
import re
import time
from urllib.parse import urlsplit
from telemost_bridge import MAX_BYTES, write_json
from telemost_connection import MEETING_HOSTS, meeting_origin, RTC_OBSERVER, rtc_health, has_connection, post_call

ORIGIN = "https://" + MEETING_HOSTS[0]
END_CALL = "Выйти из встречи"
WAITING = re.compile(r"комнат[аеуы] ожидания|организатор.*впустит|ожидайте допуска", re.I)
ENDED = re.compile(r"^(?:(?:встреча|звонок|созвон) заверш[её]н[ао]?|"
                   r"организатор завершил (?:встречу|звонок|созвон)(?: для всех)?)[.!]?$", re.I)


def recording_is_partial(reason, monitor, reconnect_attempts):
    # A rating screen ends our capture. Preserve the observed reason without
    # inferring a gap when others joined and connectivity remained intact.
    if reason == "call_closed":
        return (not monitor.seen_others or monitor.had_gap or
                monitor.disconnected_since is not None or reconnect_attempts != 0)
    return reason in {"duration_limit", "connection_lost", "connection_gap", "removed"}


class CaptureError(RuntimeError):
    pass


def frames(page):
    return [frame for frame in page.frames if meeting_origin(urlsplit(frame.url))]


def visible(locator):
    try:
        matches = [item for item in locator.all() if item.is_visible()]
        return matches[0] if len(matches) == 1 else None
    except Exception:
        return None


def button(frame, label):
    return visible(frame.get_by_role("button", name=label, exact=True))


def mute_devices(frame, wait):
    # The sidebar call widget has a separate microphone. Only operate on
    # meeting controls and fail closed if their state is still ambiguous.
    controls = frame.locator("button:not(.yamb-call-widget-placement *)")
    for device in ("микрофон", "камеру"):
        off = "Включить " + device
        on = "Выключить " + device
        toggle = controls.and_(frame.get_by_role("button", name=re.compile(f"^({off}|{on})$")))
        active = controls.and_(frame.get_by_role("button", name=on, exact=True))
        muted = controls.and_(frame.get_by_role("button", name=off, exact=True))
        wait(lambda: visible(toggle), 8, "device_state")
        if visible(active) is not None:
            active.click(timeout=3000)
        wait(lambda: visible(toggle) and visible(muted), 5, "device_state")


def guest_form(page):
    for frame in frames(page):
        field = visible(frame.get_by_role("textbox"))
        if field is not None and button(frame, "Подключиться") is not None:
            return frame, field
    return None


def find_call(page):
    return next((frame for frame in frames(page) if button(frame, END_CALL) is not None), None)


def participant_count(frame):
    control = button(frame,re.compile(r'^(?:Участники|Participants)(?:\s*[:(]?\s*\d+\)?)?$',re.I))
    if control is None:
        return None
    values = []
    for read in (lambda:control.inner_text(timeout=500),lambda:control.get_attribute('aria-label',timeout=500)):
        try:values.append(read() or '')
        except Exception:pass
    numbers = {int(n) for value in values for n in re.findall(r'\b(\d{1,4})\b',value)}
    return next(iter(numbers)) if len(numbers)==1 and 1<=next(iter(numbers))<=1000 else None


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
    def __init__(self, initial_wait=300, empty_after_join=60):
        self.initial_wait = initial_wait
        self.empty_after_join = empty_after_join
        self.seen_others = False
        self.peak_humans = 0
        self.alone_since = None
        self.disconnected_since = None
        self.had_gap = False

    def observe(self, has_call, count, now, *, ended=False):
        if ended and not has_call:
            return "meeting_ended"
        if not has_call:
            self.had_gap = True
            if self.disconnected_since is None:
                self.disconnected_since = now
            return "connection_lost" if now - self.disconnected_since >= 45 else None
        self.disconnected_since = None
        if count is not None and count >= 2:
            self.seen_others = True
            self.peak_humans = max(self.peak_humans,count-1)
            self.alone_since = None
        elif count == 1:
            if self.alone_since is None:
                self.alone_since = now
            threshold = self.empty_after_join if self.seen_others else self.initial_wait
            if now - self.alone_since >= threshold:
                return "participants_left" if self.seen_others else "empty_meeting"
        else:
            self.alone_since = None
        return None


def record_in_context(context, url, run, limit, max_bytes, audio, *, presence_settings=None):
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
    mute_devices(frame, lambda condition, seconds, error: wait(page, condition, seconds, error))
    # Warm the local encoder before joining, so the first audible words are
    # captured too. Lobby-only audio is never published as a recorded meeting.
    (run/"prejoin-audio").touch()
    from telemost_speaking import SpeakerLog
    speakers=SpeakerLog(run)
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
    try:
        meeting_title = " ".join(page.title().split())[:160]
        meeting_title = re.sub(r"\s+[—–|]\s+(?:Яндекс\s+)?(?:Телемост|Telemost)$", "", meeting_title, flags=re.I)
        if meeting_title and not re.search(r"телемост|telemost|^[\d\s-]+$", meeting_title, re.I):
            write_json(run / "meeting.json", {"title": meeting_title})
    except Exception:
        # Titles are optional metadata and must not interrupt capture.
        pass
    # Local capture starts immediately after admission. No provider recording
    # control, participant-count prerequisite, download event or recording badge.
    state("recording")
    presence_settings=presence_settings or {}
    monitor = CallMonitor(initial_wait=presence_settings.get('wait_for_people_seconds',300),empty_after_join=presence_settings.get('leave_empty_seconds',60))
    recovery_deadline = None
    reconnect_attempts = 0
    last_health = 0
    until = time.monotonic()+limit
    reason = "duration_limit"
    previous_phase = "recording"
    count = None
    while time.monotonic()<until:
        if cancelled():
            reason = "user_stop"
            break
        audio.checkpoint()
        frame = find_call(page)
        rtc = rtc_health(page)
        removed = any(visible(f.get_by_text(re.compile(r'^Вас (?:удалили|исключили) из встречи[.!]?$',re.I))) is not None for f in frames(page))
        if removed:
            reason = 'removed'
            break
        if post_call(page):
            # Never silently rejoin after an organiser ended/removed the bot.
            # A rating page alone cannot establish that the whole meeting ended.
            reason = 'call_closed'
            break
        count = None
        if frame is not None:
            count = participant_count(frame)
            speakers.observe(frame)
        ended = frame is None and any(visible(f.get_by_text(ENDED)) is not None for f in frames(page))
        if ended:
            reason = 'meeting_ended'
            break
        connected = has_connection(frame is not None, rtc)
        end = monitor.observe(connected,count,time.monotonic(),ended=ended)
        phase = "recording" if connected else "reconnecting"
        if time.monotonic() - last_health >= 5:
            presence={'total':count,'peak_humans':monitor.peak_humans,'seen_others':monitor.seen_others,'updated_at':int(time.time()),'wait_seconds':monitor.initial_wait,'leave_seconds':monitor.empty_after_join}
            write_json(run/'status.json',{'phase':phase,'updated_at':int(time.time()),'capture':audio.mode,'presence':presence})
            write_json(run/'connection-health.json', {'updated_at':int(time.time()),
                'controls':frame is not None, 'rtc':rtc, 'reconnect_attempts':reconnect_attempts,
                'phase':phase, 'participant_count':count, 'seen_others':monitor.seen_others,
                'alone_seconds':max(0,time.monotonic()-monitor.alone_since) if monitor.alone_since is not None else None})
            last_health = time.monotonic()
        if end == 'connection_lost':
            if recovery_deadline is None:recovery_deadline=min(until,time.monotonic()+180)
            if reconnect_attempts < 3 and time.monotonic() < recovery_deadline:
                reconnect_attempts += 1
                state('reconnecting')
                page, joined = reconnect(context,page,url,cancelled=cancelled,audio=audio,deadline=recovery_deadline)
                if joined:
                    monitor.disconnected_since=None
                    previous_phase='reconnecting'
                    state('recording')
                continue
        if phase != previous_phase:
            state(phase)
            previous_phase = phase
        if end:
            reason = end
            break
        try:
            page.wait_for_timeout(1000)
        except Exception:
            # A closed/crashed page enters the same bounded rejoin path.
            if monitor.disconnected_since is None:monitor.disconnected_since=time.monotonic()-45
    if monitor.had_gap and reason in {"user_stop","participants_left","meeting_ended"}:
        reason = "connection_gap"
    write_json(run/'connection-health.json', {'updated_at':int(time.time()),
        'reason':reason,'reconnect_attempts':reconnect_attempts,'had_gap':monitor.had_gap,
        'seen_others':monitor.seen_others})
    state("saving")
    if reason == 'empty_meeting':
        (run/'empty-meeting').touch()
    audio.stop()
    partial = recording_is_partial(reason, monitor, reconnect_attempts)
    result = recover(run,max_bytes,reason,partial=partial)
    if reason == 'empty_meeting':
        # Preserve the local artifact for diagnostics, but never offer an empty
        # call as a ready recording to the main bot's ASR queue.
        result = {'phase':'failed','reason':'empty_meeting','capture':audio.mode,
                  'seen_others':False,'saved_locally':result is not None,
                  'presence':{'total':1,'peak_humans':monitor.peak_humans,'seen_others':False,'updated_at':int(time.time()),'wait_seconds':monitor.initial_wait,'leave_seconds':monitor.empty_after_join}}
        write_json(run/'status.json',result)
        return result
    if result is None:
        raise CaptureError("local_screen_unavailable" if audio.display else "local_audio_unavailable")
    speakers.finish()
    result['presence']={'total':count,'peak_humans':monitor.peak_humans,'seen_others':monitor.seen_others,'updated_at':int(time.time()),'wait_seconds':monitor.initial_wait,'leave_seconds':monitor.empty_after_join}
    write_json(run/'status.json',result)
    return result



def reconnect(context, old_page, url, *, cancelled, audio, deadline):
    """Close the old connection before a normal guest rejoin; never bypass lobby."""
    try:
        page = context.new_page()
    except Exception:
        return old_page, False
    try:
        old_page.close()
    except Exception:
        if not old_page.is_closed():
            page.close()
            return old_page, False
    def wait(condition, seconds, error):
        until = min(deadline, time.monotonic() + seconds)
        while time.monotonic() < until:
            if cancelled():raise CaptureError('cancelled')
            audio.checkpoint()
            value = condition()
            if value is not None:return value
            page.wait_for_timeout(300)
        raise CaptureError(error)
    try:
        page.goto(url, wait_until='domcontentloaded', timeout=max(1,min(25000,int((deadline-time.monotonic())*1000))))
        initial = wait(lambda: guest_form(page) or button(page, 'Продолжить в браузере') or find_call(page),20,'guest_form')
        current = find_call(page)
        if current is not None:
            mute_devices(current, wait)
            return page, True
        if not isinstance(initial,tuple):initial.click(timeout=3000)
        frame, field = wait(lambda:guest_form(page),20,'guest_form')
        field.fill('Транскрибатор — запись',timeout=3000)
        mute_devices(frame, wait)
        wait(lambda:button(frame,'Подключиться'),5,'guest_form').click(timeout=3000)
        current = wait(lambda:find_call(page),120,'admission_timeout')
        mute_devices(current, wait)
        return page, True
    except CaptureError as error:
        if str(error) in {'cancelled','interrupted'}:raise
        page.close()
        return page, False
    except RuntimeError:
        raise
    except Exception:
        page.close()
        return page, False


def launch_screen_browser(playwright, environment):
    from telemost_audio import SCREEN_SIZE
    return playwright.chromium.launch(channel="chrome", headless=False, chromium_sandbox=True,
        args=["--use-fake-device-for-media-stream", "--kiosk", "--window-position=0,0",
              "--window-size=" + SCREEN_SIZE.replace('x', ',')], env=environment)


def capture(url, run, limit, max_bytes=MAX_BYTES, *, presence_settings=None):
    from playwright.sync_api import sync_playwright
    from telemost_audio import AudioCapture, isolated_display, recover
    try:
        with isolated_display() as display, AudioCapture(run,max_bytes,display=display) as audio, sync_playwright() as pw:
            browser = launch_screen_browser(pw, audio.environment)
            try:
                context = browser.new_context(locale="ru-RU",accept_downloads=False,no_viewport=True)
                from telemost_speaking import SAMPLE
                context.add_init_script(RTC_OBSERVER)
                context.add_init_script(SAMPLE)
                for host in MEETING_HOSTS:
                    context.grant_permissions(["microphone","camera"],origin="https://" + host)
                return record_in_context(context,url,run,limit,max_bytes,audio,presence_settings=presence_settings)
            finally:
                browser.close()
    except BaseException as error:
        reason = str(error) if isinstance(error,CaptureError) else "interrupted"
        if recover(run,max_bytes,reason):
            return
        raise
