"""Private, killable HTTP transport for delivery; requests enter on stdin only.

This helper deliberately emits neither request headers nor exception diagnostics.
The parent enforces the whole-operation deadline and owns the process group.
"""
from __future__ import annotations

import json
import sys


def main():
    import httpx
    try:
        raw = sys.stdin.buffer.read(256 * 1024 + 1)
        if len(raw) > 256 * 1024:
            raise ValueError()
        request = json.loads(raw)
        file = request.get("markdown")
        upload = {}
        if file is not None:
            # The payload is generated reply text; never open a caller-supplied path.
            upload = {"files": {"media": (file["name"], file["text"].encode("utf-8"), "text/markdown")},
                      "data": {"type": "file"}}
        with httpx.Client(trust_env=False, follow_redirects=False, timeout=10) as client:
            with client.stream("POST", request["url"], headers=request.get("headers"),
                               params=request.get("params"), json=request.get("json"), **upload) as response:
                body = bytearray()
                for chunk in response.iter_bytes():
                    body.extend(chunk)
                    if len(body) > 64 * 1024:
                        raise ValueError()
                result = {"status": response.status_code, "body": json.loads(body)}
        sys.stdout.write(json.dumps(result, ensure_ascii=False))
    except Exception:
        sys.stdout.write('{"transport_error":true}')


if __name__ == "__main__":
    main()
