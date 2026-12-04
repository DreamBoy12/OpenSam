"""Private one-shot HTTP image worker; input/output only use anonymous pipes.

Run by im_attachments under a parent-enforced absolute process deadline. It
never writes credentials, signed URLs, diagnostics or original images to disk.
"""
from __future__ import annotations

import json
import ipaddress
import socket
import sys
from urllib.parse import urlsplit

import httpx

MAX_BYTES = 10 * 1024 * 1024
MAX_METADATA_BYTES = 64 * 1024


def _json_response(client, url, **kwargs):
    body = bytearray()
    with client.stream("POST", url, **kwargs) as response:
        response.raise_for_status()
        for chunk in response.iter_bytes(chunk_size=8192):
            if len(body) + len(chunk) > MAX_METADATA_BYTES:
                raise ValueError("metadata_too_large")
            body.extend(chunk)
    return json.loads(body)


def _download_target(url):
    parsed = urlsplit(url)
    host = (parsed.hostname or "").lower()
    if (parsed.scheme != "https" or parsed.username or parsed.password or parsed.fragment
            or parsed.port not in (None, 443)
            or not any(host == domain or host.endswith("." + domain)
                       for domain in ("dingtalk.com", "alicdn.com", "aliyuncs.com"))):
        raise ValueError("unsupported_platform_host")
    addresses = socket.getaddrinfo(host, 443, type=socket.SOCK_STREAM)
    ips = [info[4][0] for info in addresses]
    if not ips or any(not ipaddress.ip_address(ip).is_global for ip in ips):
        raise ValueError("non_public_download_address")
    # Connect to the checked IP, retaining signed Host and TLS hostname checks;
    # a second DNS lookup cannot replace it with an internal address.
    return httpx.URL(url).copy_with(host=ips[0]), host


def fetch_image(params):
    timeout = min(15, float(params["timeout"]))
    with httpx.Client(timeout=timeout, follow_redirects=False, trust_env=False) as client:
        token = params.get("access_token")
        if not token:
            auth = _json_response(client, "https://api.dingtalk.com/v1.0/oauth2/accessToken",
                                  json={"appKey": params["app_key"], "appSecret": params["app_secret"]})
            token = auth["accessToken"]
        response = _json_response(client, "https://api.dingtalk.com/v1.0/robot/messageFiles/download",
                                  headers={"x-acs-dingtalk-access-token": token},
                                  json={"robotCode": params["robot_code"], "downloadCode": params["download_code"]})
        target, host = _download_target(response.get("downloadUrl", ""))
        data = bytearray()
        with client.stream("GET", target, headers={"Host": host}, extensions={"sni_hostname": host}) as stream:
            stream.raise_for_status()
            size = stream.headers.get("content-length")
            if size and (not size.isdigit() or int(size) > MAX_BYTES):
                raise ValueError("image_too_large")
            for chunk in stream.iter_bytes(chunk_size=64 * 1024):
                if len(data) + len(chunk) > MAX_BYTES:
                    raise ValueError("image_too_large")
                data.extend(chunk)
            mime = stream.headers.get("content-type", "").split(";", 1)[0].strip().lower()
    return bytes(data), mime if mime in {"image/png", "image/jpeg", "image/webp"} else None


def main():
    try:
        params = json.loads(sys.stdin.buffer.read(64 * 1024))
        data, mime = fetch_image(params)
        sys.stdout.buffer.write(json.dumps({"mime": mime}).encode() + b"\n" + data)
    except Exception:
        # HTTP errors often contain signed URLs. Never print the exception.
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
