import json
import threading

from .store import stamp


class Trace:
    def __init__(self, path):
        self.path = path
        self.lock = threading.Lock()
        path.parent.mkdir(parents=True, exist_ok=True)

    def write(self, state, event, **data):
        row = {
            "ts": stamp(),
            "session_id": state.session_id,
            "request_id": state.run.request_id if state.run else None,
            "step": state.run.steps if state.run else 0,
            "event": event,
            **data,
        }
        with self.lock, self.path.open("a", encoding="utf-8") as file:
            file.write(json.dumps(row, ensure_ascii=False) + "\n")
