"""Advisory, in-memory sizing of planned handoff writes; never a write permission."""
from copy import deepcopy
import json

LIMIT = 8192


def encoded_size(value):
    """Estimate compact UTF-8 JSON with conservative HTML-safe string escaping."""
    body = json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
    for char, escaped in (("<", "\\u003c"), (">", "\\u003e"), ("&", "\\u0026"),
                          ("\u2028", "\\u2028"), ("\u2029", "\\u2029")):
        body = body.replace(char, escaped)
    return len(body.encode("utf8"))


class MetadataBudget:
    def __init__(self, metadata):
        if not isinstance(metadata, dict) or not all(isinstance(key, str) for key in metadata):
            raise ValueError("Unsupported metadata")
        self.metadata = deepcopy(metadata)
        self.baseline = self.peak = encoded_size(self.metadata)
        self.steps = []
        self.count = 0
        self.error = None
        self.first_over = None

    def update(self, operation, key, value=None):
        if self.error:
            return
        if not isinstance(key, str) or operation not in ("set", "delete") or (
                operation == "set" and not isinstance(value, str)):
            self.error = "unsupported_write"
            return
        if operation == "delete":
            self.metadata.pop(key, None)
        else:
            self.metadata[key] = value
        try:
            size = encoded_size(self.metadata)
        except (ValueError, TypeError, UnicodeError):
            self.error = "unsupported_metadata"
            return
        self.count += 1
        self.peak = max(self.peak, size)
        step = dict(operation=operation, key=key, bytes=size, excess_bytes=max(0, size - LIMIT))
        if size > LIMIT and self.first_over is None:
            self.first_over = dict(step)
        if len(self.steps) < 128:
            self.steps.append(step)

    def summary(self):
        status = "unavailable" if self.error else "forecast" if self.count else "not_executed"
        return dict(estimate_only=True, status=status, limit_bytes=LIMIT,
                    basis="compact_utf8_html_safe_json", baseline_bytes=self.baseline,
                    peak_bytes=self.peak,
                    final_bytes=encoded_size(self.metadata) if not self.error else None,
                    within_limit=self.peak <= LIMIT if self.count and not self.error else None,
                    first_over_limit=deepcopy(self.first_over), steps=deepcopy(self.steps),
                    steps_omitted=max(0, self.count - len(self.steps)), reason=self.error)
