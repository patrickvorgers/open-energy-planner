"""Download an exact OEP solver capture over administrator-enabled HTTPS MCP."""

import argparse
import hashlib
import json
import os
import sys
from base64 import b64decode
from http.client import HTTPException
from pathlib import Path
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

_RESPONSE_LIMIT = 48 * 1024
_CAPTURE_LIMIT = 4 * 1024 * 1024
_MAX_CHUNK = 12 * 1024
_RESOURCE = "/api/open_energy_planner/mcp"


class _NoRedirect(HTTPRedirectHandler):
    """Keep the OAuth credential on the exact caller-selected HTTPS resource."""

    def redirect_request(self, request, response, code, message, headers, new_url):
        """Let the HTTP client report the redirect as an error."""


def _validate_url(url):
    """Reject alternate routes, user information and non-HTTPS recipients."""
    parts = urlsplit(url)
    if parts.scheme != "https" or not parts.hostname or parts.path != _RESOURCE:
        raise ValueError
    if parts.username is not None or parts.password is not None or parts.query or parts.fragment:
        raise ValueError
    return url


class MCPClient:
    """Call OEP's bounded stateless MCP reads with the client's existing OAuth token."""

    def __init__(self, url, token):
        """Keep the OAuth access token in the request header only."""
        self.url = _validate_url(url)
        self.opener = build_opener(_NoRedirect())
        self.headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}

    def call(self, name, **arguments):
        """Read one bounded response from the exact selected server."""
        message = {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": name, "arguments": arguments},
        }
        request = Request(self.url, json.dumps(message).encode(), self.headers, method="POST")
        with self.opener.open(request, timeout=30) as response:
            body = response.read(_RESPONSE_LIMIT + 1)
        if len(body) > _RESPONSE_LIMIT:
            raise ValueError
        return json.loads(body)["result"]["structuredContent"]


def _bounds(manifest, capture_id):
    """Check manifest sizes before allocating or requesting any chunks."""
    if manifest["capture_id"] != capture_id:
        raise ValueError
    size, chunk, count = (manifest[key] for key in ("size_bytes", "chunk_bytes", "chunks"))
    if any(type(value) is not int for value in (size, chunk, count)):
        raise TypeError
    if not 0 < size <= _CAPTURE_LIMIT or not 0 < chunk <= _MAX_CHUNK:
        raise ValueError
    if count != (size + chunk - 1) // chunk or count > 1000:
        raise ValueError
    return size, chunk, count


def _download(client, manifest, capture_id):
    """Reassemble ordered bytes and verify the full manifest checksum."""
    size, chunk, count = _bounds(manifest, capture_id)
    payload = bytearray()
    for index in range(count):
        reply = client.call(
            "read_solver_capture_chunk",
            capture_id=capture_id,
            sha256=manifest["sha256"],
            index=str(index),
        )
        if reply.get("status") != "chunk" or reply.get("index") != index:
            raise ValueError
        content = b64decode(reply["base64"], validate=True)
        if len(content) != min(chunk, size - index * chunk):
            raise ValueError
        payload.extend(content)
    if hashlib.sha256(payload).hexdigest() != manifest["sha256"]:
        raise ValueError
    return payload


def _discard_partial(output, identity):
    """Best-effort cleanup of only the file created by this invocation."""
    try:
        if identity is not None and os.path.samestat(identity, output.lstat()):
            output.unlink()
    except FileNotFoundError:
        return
    except OSError:
        print(
            "Could not remove the incomplete output. Check the file before retrying.",
            file=sys.stderr,
        )


def _save_capture(output, payload):
    """Create a private file exclusively and remove it if writing or closing fails."""
    identity = None
    try:
        with open(
            output, "xb", opener=lambda filename, flags: os.open(filename, flags, 0o600)
        ) as file:
            identity = os.fstat(file.fileno())
            file.write(payload)
    except (OSError, KeyboardInterrupt):
        _discard_partial(output, identity)
        raise


def main():
    """Write the verified file without overwriting an existing file."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("url")
    parser.add_argument("capture_id")
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    token = os.environ.get("OEP_MCP_ACCESS_TOKEN")
    if not token:
        parser.exit(2, "Set OEP_MCP_ACCESS_TOKEN to this client's current OAuth access token.\n")
    try:
        client = MCPClient(args.url, token)
        manifest = client.call("get_solver_capture_export", capture_id=args.capture_id)
        if manifest.get("status") != "available":
            raise ValueError
        payload = _download(client, manifest, args.capture_id)
        _save_capture(args.output, payload)
    except (
        OSError,
        HTTPException,
        ValueError,
        TypeError,
        KeyError,
        AttributeError,
        RecursionError,
    ):
        parser.exit(
            2, "Could not download and verify the capture. Check sharing, OAuth and output.\n"
        )
    print(f"Capture verified and saved. SHA-256: {manifest['sha256']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
