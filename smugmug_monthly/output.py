import sys
from collections import Counter
from datetime import datetime
from threading import Event, Lock, Thread

OUTPUT_LOCK = Lock()


def timestamped(message):
    timestamp = datetime.now().astimezone().isoformat(timespec="seconds")
    return f"{timestamp} {message}"


def emit(message, *, error=False):
    with OUTPUT_LOCK:
        print(timestamped(message), file=sys.stderr if error else sys.stdout, flush=True)


def fraction(done, total):
    return f"{done}/{total} ({done / total:.2%})"


class Progress:
    def __init__(self, interval, emit_message):
        self.interval = interval
        self.emit = emit_message
        self.stopped = Event()
        self.thread = None
        self.line = None
        self.emitted = None

    def prepare(self, plan, todo):
        self.month_totals = {month: len(group["photos"]) for month, group in plan["months"].items()}
        self.month_done = {month: total - len(todo[month]) for month, total in self.month_totals.items()}
        self.year_totals = Counter()
        self.year_done = Counter()
        for month, total in self.month_totals.items():
            self.year_totals[month[:4]] += total
            self.year_done[month[:4]] += self.month_done[month]
        self.total = sum(self.month_totals.values())
        self.done = sum(self.month_done.values())

    def update(self, month, moved=0):
        year = month[:4]
        self.month_done[month] += moved
        self.year_done[year] += moved
        self.done += moved
        # Publish one complete snapshot for the reporter thread.
        self.line = (f"Postup · celkem {fraction(self.done, self.total)} · "
                     f"rok {year} {fraction(self.year_done[year], self.year_totals[year])} · "
                     f"měsíc {month} {fraction(self.month_done[month], self.month_totals[month])}")

    def start(self):
        self.print_current()
        self.thread = Thread(target=self.report, name="smugmug-progress", daemon=True)
        self.thread.start()

    def print_current(self):
        line = self.line
        if line is not None:
            self.emit(line)
            self.emitted = line

    def report(self):
        while not self.stopped.wait(self.interval):
            self.print_current()

    def finish(self):
        self.stopped.set()
        if self.thread is not None:
            self.thread.join()
        if self.line != self.emitted:
            self.print_current()
