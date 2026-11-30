# logmask.py - keeps secrets (API keys, passwords, tokens) out of logs, error messages and the database.
#
# 1. scrub(text)       : removes every secret value found in config.py and any "Apikey=..." style text.
# 2. install_log_mask(): scrubs everything the app prints and everything the Python logging system writes
#                        (uvicorn error tracebacks), so a failing ERP call can never put the key in a log file.
import re
import sys
import logging
import traceback
import urllib.parse

import config

_NAME = re.compile(r"(KEY|PASS|SECRET|TOKEN|AUTH|WEBHOOK|CDKEY)", re.I)
_MASK = "***"


def _collect():
    vals = set()
    for k, v in vars(config).items():
        if not k.isupper() or not isinstance(v, str) or not _NAME.search(k):
            continue
        parts = [v]
        if v.lower().startswith("basic "):
            parts.append(v[6:])                       # "Basic abc==" -> also hide "abc=="
        if ":::" in v:
            parts += v.split(":::")                   # EWB_AUTH "user:::password" -> hide each half
        for p in parts:
            p = p.strip()
            if len(p) >= 6:
                vals.add(p)
                q = urllib.parse.quote(p, safe="")
                if q != p:
                    vals.add(q)
    return sorted(vals, key=len, reverse=True)


_VALUES = _collect()
_QUERY = re.compile(r"(?i)(?<![A-Za-z0-9])((?:api[_-]?key|access_token|token|password|passwd|pwd|pass|secret|cdkey|authorization|auth|key)=)[^&\s\"'<>)]+")
_HEADER = re.compile(r"(?i)((?:x-api-key|authorization)['\"]?\s*[:=]\s*['\"]?)(?:(?:basic|bearer)\s+)?[^\s'\",}]+")


def scrub(text):
    """Return text with secrets replaced by ***. Safe to call on anything."""
    try:
        s = text if isinstance(text, str) else str(text)
        for v in _VALUES:
            if v in s:
                s = s.replace(v, _MASK)
        s = _QUERY.sub(r"\1" + _MASK, s)
        s = _HEADER.sub(r"\1" + _MASK, s)
        return s
    except Exception:
        return "(message hidden)"


class _ScrubStream:
    """Wraps stdout/stderr so every print() and traceback is scrubbed before it reaches a file or terminal."""

    def __init__(self, stream):
        self._s = stream
        self._scrubbing = True

    def write(self, t):
        self._s.write(scrub(t))
        return len(t)

    def __getattr__(self, name):
        return getattr(self._s, name)


class _ScrubFilter(logging.Filter):
    def filter(self, record):
        try:
            msg = record.getMessage()
            if record.exc_info:
                msg += "\n" + "".join(traceback.format_exception(*record.exc_info))
                record.exc_info = None
                record.exc_text = None
            record.msg = scrub(msg)
            record.args = ()
        except Exception:
            pass
        return True


def install_log_mask():
    for name in ("stdout", "stderr"):
        s = getattr(sys, name, None)
        if s is not None and not getattr(s, "_scrubbing", False):
            setattr(sys, name, _ScrubStream(s))
    f = _ScrubFilter()
    # not "uvicorn.access": its formatter needs the original record arguments, and it never contains secrets
    for lg in (logging.getLogger(), logging.getLogger("uvicorn"), logging.getLogger("uvicorn.error")):
        for h in lg.handlers:
            if not any(isinstance(x, _ScrubFilter) for x in h.filters):
                h.addFilter(f)
