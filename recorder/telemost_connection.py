"""Content-free browser connection observations; no SDP, names or network addresses."""
import re
import json
from urllib.parse import urlsplit

MEETING_HOSTS = ("telemost.yandex.ru", "telemost.360.yandex.ru")


def meeting_origin(url):
    return url.scheme == "https" and url.netloc in MEETING_HOSTS


RTC_OBSERVER = r'''(() => {
    if (window.__meetingRtc || !window.RTCPeerConnection) return;
    const peers = [];
    const Native = window.RTCPeerConnection;
    Object.defineProperty(window, '__meetingRtc', {value: peers});
    window.RTCPeerConnection = new Proxy(Native, {
        construct(target, args, constructor) {
            const peer = Reflect.construct(target, args, constructor);
            for (let i = peers.length - 1; i >= 0; --i) {
                if (peers[i].connectionState === 'closed') peers.splice(i, 1);
            }
            if (peers.length >= 256) peers.shift();
            peers.push(peer);
            return peer;
        }
    });
})()'''

RTC_SNAPSHOT = r'''() => {
    const peers = window.__meetingRtc;
    if (!peers) return {known: false, connected: 0, failed: 0, disconnected: 0};
    const result = {known: true, connected: 0, failed: 0, disconnected: 0};
    for (const p of peers) {
        const state = p.connectionState || p.iceConnectionState;
        if (state === 'connected' || state === 'completed') result.connected++;
        else if (state === 'failed') result.failed++;
        else if (state === 'disconnected') result.disconnected++;
    }
    return result;
}'''

# Sampling runs on the page. A bounded attribute read avoids waiting forever on
# page.evaluate when the page's JavaScript thread stalls.
RTC_OBSERVER += "\nsetInterval(() => { try { if (document.documentElement) " \
    "document.documentElement.setAttribute('data-meeting-rtc', JSON.stringify((" \
    + RTC_SNAPSHOT + ")())); } catch (_) {} }, 500);"


def rtc_health(page):
    total = {'known': False, 'connected': 0, 'failed': 0, 'disconnected': 0}
    try:
        for frame in page.frames:
            if not meeting_origin(urlsplit(frame.url)):
                continue
            raw = frame.locator('html').get_attribute('data-meeting-rtc', timeout=500)
            sample = json.loads(raw) if raw and len(raw)<1024 else {}
            if isinstance(sample, dict):
                total['known'] |= sample.get('known') is True
                for key in ('connected', 'failed', 'disconnected'):
                    value = sample.get(key)
                    if type(value) is int and 0 <= value <= 1000:
                        total[key] += value
    except Exception:
        pass  # Unknown telemetry is not proof of disconnection.
    return total


def has_connection(has_controls, rtc):
    if rtc.get('connected', 0) > 0:
        return True
    if rtc.get('failed', 0) > 0 or rtc.get('disconnected', 0) > 0:
        return False
    return has_controls


def post_call(page):
    """The rating screen proves participation ended, not why or completeness."""
    try:
        url = urlsplit(page.url)
        if not meeting_origin(url) or not re.fullmatch(r'/@/chats/?', url.path):
            return False
        return page.get_by_text('Оцените качество связи', exact=True).is_visible()
    except Exception:
        return False
