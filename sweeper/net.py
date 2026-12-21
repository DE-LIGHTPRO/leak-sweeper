import logging
import time

import requests

log = logging.getLogger("sweeper.net")

USER_AGENT = "leak-sweeper/1.0 (leaked-key watcher)"


def make_session():
    s = requests.Session()
    s.headers.update({"User-Agent": USER_AGENT})
    return s


class HttpError(RuntimeError):
    def __init__(self, msg, status=None, body=None):
        super().__init__(msg)
        self.status = status
        self.body = body


def request_json(session, method, url, retries=2, timeout=25, backoff=1.0, allow_status=(), **kw):
    """HTTP request returning parsed JSON. Retries on transient errors/5xx/429."""
    last = None
    headers = kw.pop("headers", None)
    for attempt in range(retries + 1):
        try:
            r = session.request(method, url, timeout=timeout, headers=headers, **kw)
            if r.status_code in (429, 500, 502, 503, 504) and r.status_code not in allow_status:
                raise HttpError("HTTP %s" % r.status_code, r.status_code, r.text[:300])
            if r.status_code >= 400 and r.status_code not in allow_status:
                raise HttpError("HTTP %s" % r.status_code, r.status_code, r.text[:300])
            if r.status_code in allow_status and not r.content:
                return None
            return r.json()
        except Exception as e:  # noqa: BLE001
            last = e
            if attempt < retries:
                time.sleep(backoff * (2 ** attempt))
    raise last


def request_text(session, method, url, retries=2, timeout=25, backoff=1.0, **kw):
    last = None
    headers = kw.pop("headers", None)
    for attempt in range(retries + 1):
        try:
            r = session.request(method, url, timeout=timeout, headers=headers, **kw)
            if r.status_code >= 400:
                raise HttpError("HTTP %s" % r.status_code, r.status_code, r.text[:300])
            return r.text
        except Exception as e:  # noqa: BLE001
            last = e
            if attempt < retries:
                time.sleep(backoff * (2 ** attempt))
    raise last


def rpc_batch(session, url, calls, timeout=30, retries=1):
    """JSON-RPC batch. calls = [(method, params), ...]. Returns {id: result_or_None}, errors in 'errors'."""
    payload = [{"jsonrpc": "2.0", "id": i, "method": m, "params": p} for i, (m, p) in enumerate(calls)]
    last = None
    for attempt in range(retries + 1):
        try:
            r = session.post(url, json=payload, timeout=timeout, headers={"Content-Type": "application/json"})
            if r.status_code >= 400:
                raise HttpError("HTTP %s" % r.status_code, r.status_code, r.text[:200])
            data = r.json()
            out, errors = {}, {}
            if isinstance(data, dict):
                data = [data]
            for item in data:
                if not isinstance(item, dict):
                    continue
                i = item.get("id")
                if "error" in item and item["error"]:
                    errors[i] = item["error"]
                else:
                    out[i] = item.get("result")
            return out, errors
        except Exception as e:  # noqa: BLE001
            last = e
            if attempt < retries:
                time.sleep(1.0 * (attempt + 1))
    raise last


def rpc_call(session, url, method, params, timeout=30, retries=2):
    res, errors = rpc_batch(session, url, [(method, params)], timeout=timeout, retries=retries)
    if 0 in errors:
        raise RuntimeError("RPC error: %s" % (errors[0],))
    return res.get(0)
