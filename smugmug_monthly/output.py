import sys
from collections import Counter
from contextlib import contextmanager
from datetime import datetime, timedelta
from math import ceil
from threading import Event, Lock, Thread
from time import monotonic

from .i18n import format_decimal, format_timestamp, tr


OUTPUT_LOCK = Lock()


def timestamped(message):
    timestamp = format_timestamp(datetime.now().astimezone())
    return f"{timestamp} {message}"


def emit(message, *, error=False):
    with OUTPUT_LOCK:
        print(timestamped(message), file=sys.stderr if error else sys.stdout, flush=True)


def fraction(done, total):
    percentage = format_decimal(f"{done / total:.2%}")
    return f"{done}/{total} ({percentage})"


class Progress:
    def __init__(self, interval, emit_message):
        self.interval = interval
        self.emit = emit_message
        self.stopped = Event()
        self.line = None
        self.emitted = None
        self.started_at = None
        self.batches_done = 0
        self.estimated_duration = None

    def prepare(self, plan, todo, size):
        self.month_totals = {month: len(group["photos"]) for month, group in plan["months"].items()}
        self.month_done = {month: total - len(todo[month]) for month, total in self.month_totals.items()}
        self.year_totals = Counter()
        self.year_done = Counter()
        for month, total in self.month_totals.items():
            self.year_totals[month[:4]] += total
            self.year_done[month[:4]] += self.month_done[month]
        self.total = sum(self.month_totals.values())
        self.done = sum(self.month_done.values())
        self.batches = sum((len(photos) + size - 1) // size for photos in todo.values())

    def begin(self):
        self.started_at = monotonic()

    def update(self, month, moved=0, *, completed=False):
        year = month[:4]
        self.month_done[month] += moved
        self.year_done[year] += moved
        self.done += moved
        if completed:
            self.batches_done += 1
            self.estimated_duration = (monotonic() - self.started_at) * self.batches / self.batches_done
        self.line = tr("Postup · celkem {total} · rok {year} {year_progress} · měsíc {month} {month_progress}").format(
            total=fraction(self.done, self.total), year=year,
            year_progress=fraction(self.year_done[year], self.year_totals[year]), month=month,
            month_progress=fraction(self.month_done[month], self.month_totals[month]))

    @contextmanager
    def reporting(self):
        self.stopped.clear()
        if self.line != self.emitted:
            self.print_current()
        thread = Thread(target=self.report, name="smugmug-progress", daemon=True)
        thread.start()
        try:
            yield
        finally:
            self.stopped.set()
            thread.join()

    def print_current(self):
        line = self.line
        if line is not None:
            self.emitted = line
            if self.started_at is not None:
                elapsed = monotonic() - self.started_at
                line += tr(" · uplynulo {elapsed}").format(elapsed=timedelta(seconds=int(elapsed)))
                if self.batches_done == self.batches:
                    line += tr(" · do konce plánu 0:00:00")
                elif self.estimated_duration is None or self.estimated_duration <= elapsed:
                    line += tr(" · odhad do konce plánu čeká na ověření dávky")
                else:
                    remaining = ceil(self.estimated_duration - elapsed)
                    line += tr(" · odhad do konce plánu {remaining}").format(remaining=timedelta(seconds=remaining))
            self.emit(line)

    def report(self):
        while not self.stopped.wait(self.interval):
            self.print_current()

    def finish(self):
        if self.line != self.emitted:
            self.print_current()
