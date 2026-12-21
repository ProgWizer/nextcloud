"""Failure isolation inside the legacy process; not a process or memory boundary."""
import asyncio
from dataclasses import dataclass
import json
import logging
import os
from pathlib import Path
import signal
import time
from typing import Awaitable, Callable

@dataclass(frozen=True)
class Worker:
    name: str
    start: Callable[[], Awaitable[None]]

async def supervise(worker, states, *, retry_seconds=1., maximum_seconds=30., stable_seconds=60.):
    if retry_seconds <= 0 or maximum_seconds < retry_seconds:
        raise ValueError('Invalid retry interval')
    delay = retry_seconds
    while True:
        started = time.monotonic()
        states[worker.name] = {'state': 'running', 'error_class': None}
        try:
            await worker.start()
            kind = 'UnexpectedWorkerExit'
        except asyncio.CancelledError:
            states[worker.name] = {'state': 'stopped', 'error_class': None}
            raise
        except MemoryError:
            # The shared process cannot safely contain exhaustion of its own heap.
            raise
        except Exception as error:
            kind = type(error).__name__
        if time.monotonic() - started >= stable_seconds:
            delay = retry_seconds
        states[worker.name] = {'state': 'retrying', 'error_class': kind}
        logging.warning('Worker restarting: component=%s error_class=%s', worker.name, kind)
        try:
            await asyncio.sleep(delay)
        except asyncio.CancelledError:
            states[worker.name] = {'state': 'stopped', 'error_class': None}
            raise
        delay = min(maximum_seconds, delay * 2)

async def run_workers(workers, states):
    if len({w.name for w in workers}) != len(workers):
        raise ValueError('Duplicate worker names')
    tasks = [asyncio.create_task(supervise(w, states), name='worker:' + w.name) for w in workers]
    try:
        await asyncio.gather(*tasks)
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

def telegram_worker(dispatcher, bot):
    resumed = False
    async def start():
        nonlocal resumed
        if not resumed:
            await dispatcher.resume_received(bot)
            resumed = True
        await dispatcher.start_polling(bot, handle_signals=False, close_bot_session=False)
    return start

class ShutdownSignals:
    """One signal owner even while Telegram is down or backing off."""
    def __init__(self):
        self.event = asyncio.Event()
        self.previous = {}
        self.loop = asyncio.get_running_loop()
    def install(self):
        for sig in (signal.SIGTERM, signal.SIGINT):
            previous = signal.getsignal(sig)
            try:
                self.loop.add_signal_handler(sig, self.event.set)
            except (NotImplementedError, ValueError):
                continue
            self.previous[sig] = previous
    def close(self):
        for sig, previous in self.previous.items():
            self.loop.remove_signal_handler(sig)
            signal.signal(sig, previous)
        self.previous.clear()

async def wait_for_workers(tasks, stop):
    signal_task = asyncio.create_task(stop.wait())
    try:
        done, _ = await asyncio.wait(set(tasks) | {signal_task}, return_when=asyncio.FIRST_COMPLETED)
        for task in done - {signal_task}:
            await task
    finally:
        signal_task.cancel()
        await asyncio.gather(signal_task, return_exceptions=True)

async def publish_states(states, destination='/tmp/meetingbot-workers.json'):
    path = Path(destination)
    temporary = path.with_suffix('.tmp')
    while True:
        try:
            fd = os.open(temporary, os.O_CREAT | os.O_WRONLY | os.O_TRUNC, 0o600)
            with os.fdopen(fd, 'w', encoding='utf-8') as stream:
                json.dump({'pid': os.getpid(), 'updated': time.time(), 'workers': states}, stream)
            temporary.replace(path)
        except OSError as error:
            logging.warning('Worker status unavailable: error_class=%s', type(error).__name__)
        try:
            from service_status_export import export
            export(states)
        except (OSError,ValueError,TypeError,AttributeError) as error:
            logging.warning('Shared status unavailable: error_class=%s',type(error).__name__)
        await asyncio.sleep(5)
