"""An in-memory GitHub REST double for the feedback tests. It replaces only the HTTP call."""

from urllib.parse import parse_qs, unquote, urlsplit

OWNER = "octo-owner"
BOT = "github-actions[bot]"


def user(login):
    return {"login": login, "type": "Bot" if login.endswith("[bot]") else "User"}


class FakeGitHub:
    def __init__(self):
        self.issues, self.comments, self.pulls, self.labels = {}, {}, [], {"bug", "enhancement", "tracking-only"}
        self.writes, self.reads, self.now, self.failing = [], [], "2026-12-20T00:00:00Z", set()
        self.remaining, self.failing_labels, self.before = 1000, set(), lambda method, path: None
        self.edited, self.failing_edit_check = set(), False

    def issue(self, body, author="reporter", title="Wrong summary", created="2026-12-01T10:00:00Z", labels=(), **more):
        number = more.pop("number", max(self.issues, default=0) + 1)
        self.issues[number] = {
            "number": number, "title": title, "body": body, "user": user(author), "state": "open",
            "state_reason": None, "created_at": created, "updated_at": created, "closed_at": None,
            "labels": [{"name": name} for name in labels], "author_association": "NONE", **more,
        }
        self.comments[number] = []
        return number

    def comment(self, number, body, author, created="2026-12-02T10:00:00Z", updated=None, edited=False):
        key = 1000 + sum(map(len, self.comments.values()))
        self.comments[number].append({
            "id": key, "node_id": f"IC_{key}", "body": body, "user": user(author),
            "created_at": created, "updated_at": updated or created,
        })
        if edited or updated:
            self.edited.add(f"IC_{key}")

    def pull(self, body, merged="2026-12-10T10:00:00Z", base="main", number=90):
        self.pulls.append({
            "number": number, "body": body, "merged_at": merged, "updated_at": merged, "user": user("builder"),
            "base": {"ref": base, "repo": {"default_branch": "main"}},
        })

    def names(self, number):
        return {label["name"] for label in self.issues[number]["labels"]}

    def bot_comments(self, number):
        return [c["body"] for c in self.comments[number] if c["user"]["login"] == BOT]

    def written_text(self):
        return repr([(method, path, data) for method, path, data in self.writes])

    def send(self, method, path, data=None):
        self.before(method, path)
        url = urlsplit(path)
        query = {key: values[0] for key, values in parse_qs(url.query).items()}
        if url.path == "/rate_limit":
            return 200, {"resources": {"core": {"limit": 1000, "remaining": self.remaining}}}
        if url.path == "/graphql":
            if self.failing_edit_check:
                return 200, {"data": None, "errors": [{"message": "SERVER-TEXT"}]}
            return 200, {"data": {"nodes": [{"id": node, "lastEditedAt": self.now if node in self.edited else None}
                                            for node in data["variables"]["ids"]]}}
        self.remaining -= 1
        if self.remaining < 0:
            return 403, None
        parts = [unquote(part) for part in url.path.split("/")][4:]
        if method != "GET":
            self.writes.append((method, url.path, data))
        else:
            self.reads.append(url.path)
        page, size = int(query.get("page", 1)), int(query.get("per_page", 30))

        def paged(rows):
            return 200, rows[(page - 1) * size:page * size]

        def add(number, text):
            self.comment(number, text, BOT, self.now)
            return 201, self.comments[number][-1]

        number = int(parts[1]) if len(parts) > 1 and parts[1].isdigit() else None
        route = (method, *("N" if part.isdigit() else part for part in parts))
        if route == ("GET", "issues"):
            rows = [i for i in self.issues.values() if query["state"] in (i["state"], "all")
                    and query.get("creator", i["user"]["login"]) == i["user"]["login"]
                    and ("labels" not in query or query["labels"] in self.names(i["number"]))]
            return paged(sorted(rows, key=lambda i: i[query["sort"] + "_at"], reverse=query["direction"] == "desc"))
        if route == ("GET", "pulls"):
            return paged(sorted(self.pulls, key=lambda p: p["updated_at"], reverse=True))
        if route == ("GET", "labels"):
            return paged([{"name": name} for name in sorted(self.labels)])
        if route == ("GET", "issues", "N"):
            return (200, self.issues[number]) if number in self.issues else (404, None)
        if route == ("GET", "issues", "N", "comments"):
            return (502, None) if number in self.failing else paged(self.comments[number])
        if route == ("POST", "labels"):
            if data["name"].casefold() in {name.casefold() for name in self.labels}:
                return 422, None
            self.labels.add(data["name"])
            return 201, {"name": data["name"]}
        if route == ("POST", "issues"):
            created = self.issue(data["body"], BOT, data["title"], self.now, data["labels"])
            return 201, self.issues[created]
        if route == ("PATCH", "issues", "comments", "N"):
            row = next(c for rows in self.comments.values() for c in rows if c["id"] == int(parts[2]))
            row.update(body=data["body"], updated_at=self.now)
            return 200, row
        if route == ("PATCH", "issues", "N"):
            self.issues[number].update(data)
            return 200, self.issues[number]
        if route == ("POST", "issues", "N", "comments"):
            return add(number, data["body"])
        if route == ("POST", "issues", "N", "labels"):
            if not set(data["labels"]) <= self.labels:
                raise AssertionError(f"label was not created first: {data['labels']}")
            new = [{"name": name} for name in data["labels"] if name not in self.names(number)]
            self.issues[number]["labels"] += new
            return 200, []
        if method == "DELETE" and parts[2] == "labels":
            if parts[3] in self.failing_labels:
                return 502, None
            kept = [label for label in self.issues[number]["labels"] if label["name"] != parts[3]]
            found = len(kept) < len(self.issues[number]["labels"])
            self.issues[number]["labels"] = kept
            return (200, []) if found else (404, None)
        raise AssertionError(f"unexpected request: {method} {url.path}")
