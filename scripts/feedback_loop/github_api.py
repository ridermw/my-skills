"""A small GitHub REST client that can make only the writes that the feedback loop needs."""

from __future__ import annotations

import json
import re
import time
from typing import Any, Callable
import urllib.error
from urllib.parse import quote
import urllib.request

NUMBER = r"[1-9][0-9]{0,9}"
# Each write names its exact data fields. PATCH on an issue can change only the body.
WRITES = (
    ("POST", re.compile(r"labels"), {"name", "color", "description"}),
    ("POST", re.compile(r"issues"), {"title", "body", "labels"}),
    ("PATCH", re.compile(rf"issues/{NUMBER}"), {"body"}),
    ("POST", re.compile(rf"issues/{NUMBER}/comments"), {"body"}),
    ("PATCH", re.compile(rf"issues/comments/{NUMBER}"), {"body"}),
    ("POST", re.compile(rf"issues/{NUMBER}/labels"), {"labels"}),
    ("DELETE", re.compile(rf"issues/{NUMBER}/labels/[A-Za-z0-9%._-]+"), set()),
)
Send = Callable[[str, str, Any], "tuple[int, Any]"]
EDITS_QUERY = "query($ids: [ID!]!) { nodes(ids: $ids) { ... on IssueComment { id lastEditedAt } } }"


class ApiError(Exception):
    """A request that failed or is not permitted. The message never contains response text."""


def http_send(token: str, base: str = "https://api.github.com", pause: float = 0) -> Send:
    """Send requests. A pause before each write keeps a long run below the content limit of GitHub."""
    def send(method: str, path: str, data: Any = None) -> tuple[int, Any]:
        request = urllib.request.Request(
            base + path, method=method, data=None if data is None else json.dumps(data).encode(),
            headers={"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json",
                     "X-GitHub-Api-Version": "2022-11-28", "User-Agent": "my-skills-feedback"})
        if method != "GET" and path != "/graphql":
            time.sleep(pause)
        try:
            with urllib.request.urlopen(request, timeout=30) as response:
                text = response.read()
                return response.status, json.loads(text) if text else None
        except urllib.error.HTTPError as exc:
            return exc.code, None
        except (OSError, ValueError) as exc:
            raise ApiError(f"{method} {path.partition('?')[0]}: {type(exc).__name__}") from None
    return send


class Api:
    def __init__(self, repo: str, send: Send):
        if not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repo):
            raise ApiError("the repository name is not valid")
        self.root, self.send = f"/repos/{repo}/", send

    def _call(self, method: str, path: str, data: Any = None, accept: tuple[int, ...] = ()) -> Any:
        status, result = self.send(method, self.root + path, data)
        if not 200 <= status < 300 and status not in accept:
            raise ApiError(f"{method} {path.partition('?')[0]}: HTTP {status}")
        return result if 200 <= status < 300 else None

    def get(self, path: str) -> Any:
        return self._call("GET", path, accept=(404, 410))

    def pages(self, path: str, limit: int) -> tuple[list[Any], bool]:
        """Return the rows and whether GitHub can have more rows after the page limit."""
        rows: list[Any] = []
        for page in range(1, limit + 1):
            found = self._call("GET", f"{path}{'&' if '?' in path else '?'}per_page=100&page={page}")
            rows += found
            if len(found) < 100:
                return rows, False
        return rows, True

    def remaining(self) -> int:
        """Return the requests that all jobs of this repository can still make in this hour. This call is free."""
        status, result = self.send("GET", "/rate_limit", None)
        if status != 200:
            raise ApiError(f"GET rate_limit: HTTP {status}")
        return result["resources"]["core"]["remaining"]

    def unedited(self, comments: list[str]) -> set[str]:
        """Return the comment node IDs that nobody edited. REST times cannot show an edit in the first second."""
        status, result = self.send("POST", "/graphql", {"query": EDITS_QUERY, "variables": {"ids": comments}})
        if status != 200 or not isinstance(result, dict) or result.get("errors") or not result.get("data"):
            raise ApiError("the comment edit check failed")
        return {node["id"] for node in result["data"]["nodes"]
                if node and "lastEditedAt" in node and node["lastEditedAt"] is None}

    def write(self, method: str, path: str, data: dict[str, Any] | None = None) -> Any:
        if not any(method == verb and pattern.fullmatch(path) and set(data or {}) <= fields
                   for verb, pattern, fields in WRITES):
            raise ApiError(f"{method} is not a permitted feedback write")
        # A removed label can be absent already. Another run can create the same label first.
        accept = (404,) if method == "DELETE" else (422,) if path == "labels" else ()
        return self._call(method, path, data, accept)

    def remove_label(self, number: int, name: str) -> None:
        self.write("DELETE", f"issues/{number}/labels/{quote(name, safe='')}")
