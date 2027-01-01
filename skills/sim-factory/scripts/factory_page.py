"""Write the board as one offline HTML page or as Markdown for an issue.

All repository text goes through `clean` and then through one escape function for each format. The page has
no script, and its policy forbids each network request.
"""

from __future__ import annotations

from html import escape
import unicodedata
from typing import Any

from factory_board import Link, Raw, Text
from factory_queue import format_time

MARKDOWN_START = "<!-- sim-factory board -->\n"
HTML_START = "<!doctype html>\n" + MARKDOWN_START
HTML_LIMIT, CARD_LIMIT = 100, 5
ISSUE_SIZE = 60_000  # GitHub accepts 65,536 characters.
MAX_TITLE = 160
PATHS = {"issue": "issues", "pull": "pull", "milestone": "milestone"}
NEEDS = (("merge", "Ready to merge"), ("gate", "Needs a person"), ("approve", "Wait for your approval"))
NOTHING = "Nothing waits for you."
JOINER = "\u200d"  # Emoji use it. All other invisible characters can hide or reorder text.

STYLE = """
:root{color-scheme:light dark;--page:#f6f7f9;--card:#fff;--line:#d5d9df;--text:#1b2027;--dim:#59636f;
--link:#0a58ca;--you:#8a4b00;--you-bg:#fff4e0;--you-line:#e8b566;--good:#18703a;--bad:#b3261e;--bar:#18703a}
@media (prefers-color-scheme: dark){:root{--page:#0f1318;--card:#181d24;--line:#333c47;--text:#e6e9ed;
--dim:#9aa5b1;--link:#7db4ff;--you:#ffc46b;--you-bg:#2b2112;--you-line:#7a5a20;--good:#69cf8d;--bad:#ff8f86;
--bar:#3f9d61}}
*{box-sizing:border-box}
body{margin:0 auto;max-width:1500px;padding:20px 24px 48px;background:var(--page);color:var(--text);
font:15px/1.45 system-ui,sans-serif}
a{color:var(--link);text-decoration:none}a:hover,a:focus-visible{text-decoration:underline}
h1{font-size:22px;margin:0}h2{font-size:17px;margin:32px 0 10px}h3{font-size:14px;margin:0 0 8px}
p{margin:4px 0}ul{list-style:none;margin:0;padding:0}.dim{color:var(--dim)}.good{color:var(--good)}
.bad{color:var(--bad)}bdi{overflow-wrap:anywhere}
.counts{display:flex;flex-wrap:wrap;gap:6px 22px;margin:14px 0 0}.counts a{color:var(--text)}
.counts b{font-size:20px;margin-right:5px;font-variant-numeric:tabular-nums}
.first{margin-top:10px}
.notice{border:1px solid var(--line);background:var(--card);padding:10px 14px;margin-top:14px;border-radius:6px}
.you{background:var(--you-bg);border:1px solid var(--you-line);border-radius:8px;padding:14px 16px;margin-top:18px}
.you h2{margin:0 0 10px;color:var(--you)}.groups{display:grid;gap:16px}
.list{display:grid;gap:0 28px;grid-template-columns:repeat(auto-fill,minmax(min(100%,400px),1fr))}
.list li{padding:6px 0;border-top:1px solid var(--line)}.list p{font-size:13px;margin:0}
.you .list li{border-color:var(--you-line)}
.flow{display:grid;gap:12px;grid-template-columns:repeat(auto-fit,minmax(min(100%,220px),1fr));align-items:start}
.card{background:var(--card);border:1px solid var(--line);border-radius:6px;padding:9px 11px;margin-bottom:8px}
.card p{font-size:13px}.rank{font-weight:600}.rank0{color:var(--bad)}.rank1{color:var(--you)}
.miles{display:grid;gap:10px 28px;grid-template-columns:repeat(auto-fit,minmax(min(100%,300px),1fr))}
.bar{height:8px;border-radius:4px;background:var(--line);overflow:hidden;margin:5px 0}
.bar div{height:100%;background:var(--bar)}
.next{background:var(--card);border:1px solid var(--line);border-radius:6px;padding:11px 14px;margin-bottom:12px}
@media (max-width:600px){body{padding:14px 14px 40px}}
@media print{body{max-width:none}.card,.you{break-inside:avoid}}
"""


def clean(value: str) -> str:
    """Put text on one line, and remove characters that a person cannot see or that change its direction."""
    text = "".join(c if c == JOINER or unicodedata.category(c)[0] != "C" else " " if c.isspace() else ""
                   for c in str(value))
    text = " ".join(text.split())
    return text if len(text) <= MAX_TITLE else text[:MAX_TITLE - 1].rstrip() + "\u2026"


def _url(board: dict[str, Any], link: Link) -> str:
    return f"https://{board['host']}/{board['repo']}/{PATHS[link.kind]}/{int(link.number)}"


def _times(board: dict[str, Any]) -> tuple[str, str]:
    local = board["at"].astimezone()
    return board["at"].strftime("%Y-%m-%d %H:%M UTC"), local.strftime("%H:%M") + f" {clean(local.tzname() or '')}"


def _others(values: list[Any]) -> list[str]:
    hidden = _more(values, CARD_LIMIT)
    return [f"{hidden} more"] if hidden else []


def _progress(value: dict[str, Any]) -> str:
    if value["ended"]:
        return "closed with open issues" if value["open"] else "complete"
    return f"{value['percent']} %" if value["open"] + value["closed"] else "no issues"


def _more(rows: list[Any], limit: int) -> int:
    return max(0, len(rows) - limit)


# ---------------------------------------------------------------------------
# HTML
# ---------------------------------------------------------------------------

PAGE = HTML_START + """<html lang="en"><head><meta charset="utf-8">
<meta http-equiv="Content-Security-Policy" content="default-src 'none'; style-src 'unsafe-inline'; \
base-uri 'none'; form-action 'none'">
<meta name="viewport" content="width=device-width,initial-scale=1"><meta name="referrer" content="no-referrer">
<title>Board: {title}</title><style>{style}</style></head><body>
<header><h1>{name}</h1><p>Data from <time datetime="{iso}"><b>{utc}</b></time>
<span class="dim">({local} on the computer that made this page). The page does not update.</span></p>
<nav class="counts">{counts}</nav>{first}</header>
{notices}
<section class="you" id="you"><h2>Needs you</h2>{needs}</section>
<section id="milestones"><h2>Milestones</h2>{milestones}</section>
<section id="flow"><h2>Flow</h2><div class="flow">{columns}</div>{others}{trackers}</section>
<section id="next"><h2>Next</h2>{next}{waiting}</section>
<section id="problems"><h2>Problems</h2>{problems}</section>
</body></html>
"""


class _Html:
    """Build the parts of the page for one board."""

    def __init__(self, board: dict[str, Any]):
        self.board = board

    @staticmethod
    def raw(value: str) -> str:
        return f"<bdi>{escape(clean(value))}</bdi>"

    def anchor(self, link: Link, label: str) -> str:
        return f'<a href="{escape(_url(self.board, link))}" rel="noreferrer">{label}</a>'

    def text(self, parts: Text) -> str:
        return "".join(self.anchor(p, f"#{p.number}") if isinstance(p, Link)
                       else self.raw(p) if isinstance(p, Raw) else escape(p) for p in parts)

    def title(self, row: dict[str, Any]) -> str:
        prefix = "PR " if row["link"].kind == "pull" else ""
        return self.anchor(row["link"], f"{prefix}#{row['link'].number} {self.raw(row['title'])}")

    def item(self, row: dict[str, Any]) -> str:
        detail = f'<p class="dim">{self.text(row["text"])}</p>' if row["text"] else ""
        return f"<li>{self.title(row)}{detail}</li>"

    @staticmethod
    def rest(values: list[Any]) -> str:
        hidden = _more(values, HTML_LIMIT)
        return f'<li class="dim">{hidden} more on GitHub</li>' if hidden else ""

    def rows(self, values: list[dict[str, Any]], empty: str = "") -> str:
        if not values:
            return f'<p class="dim">{escape(empty)}</p>' if empty else ""
        return f'<ul class="list">{"".join(map(self.item, values[:HTML_LIMIT]))}{self.rest(values)}</ul>'

    def pull(self, value: dict[str, Any]) -> str:
        link = self.anchor(value["link"], f"PR #{value['link'].number}")
        return f'{link} <span class="{value["tone"]}">{self.text(value["text"])}</span>'

    def card(self, value: dict[str, Any]) -> str:
        labels = [self.raw(tag) for tag in value["tags"][:CARD_LIMIT]] + _others(value["tags"])
        if value["priority"]:
            labels.insert(0, f'<span class="rank rank{min(value["rank"], 9)}">{self.raw(value["priority"])}</span>')
        facts = [" \u00b7 ".join(labels)] if labels else []
        if value["worker"]:
            tone = "bad" if value["late"] else "dim"
            facts.append(f'<span class="{tone}">{self.text(value["worker"])}</span>')
        facts += [*map(self.pull, value["pulls"][:CARD_LIMIT]), *_others(value["pulls"])]
        return f'<li class="card">{self.title(value)}{"".join(f"<p>{fact}</p>" for fact in facts)}</li>'

    def column(self, value: dict[str, Any]) -> str:
        cards = "".join(map(self.card, value["cards"][:HTML_LIMIT])) or '<li class="dim">None</li>'
        head = f'<h3>{escape(value["name"])} <span class="dim">{len(value["cards"])}</span></h3>'
        return f"<section>{head}<ul>{cards}{self.rest(value['cards'])}</ul></section>"

    def milestone(self, value: dict[str, Any]) -> str:
        percent = int(value["percent"])
        due = f", due {value['due']:%Y-%m-%d}" if value["due"] else ""
        late = ' <span class="bad">late</span>' if value["late"] else ""
        bar = f'<div class="bar" role="img" aria-label="{percent} percent complete">' \
              f'<div style="width:{percent}%"></div></div>'
        counts = f"{_progress(value)}: {value['closed']} closed, {value['open']} open{due}"
        title = self.anchor(value["link"], self.raw(value["title"]))
        return f'<div>{title}{late}{bar}<p class="dim">{counts}</p></div>'

    def counts(self) -> str:
        counts = self.board["counts"]
        tiles = (("you", "needs you", "needs", "needs"), ("flow", "in progress", "progress", ""),
                 ("flow", "verifying", "verifying", ""), ("flow", "blocked", "blocked", ""),
                 ("problems", "problems", "problems", "bad"))
        return "".join(f'<a href="#{target}"><b class="{tone if counts[key] else ""}">{counts[key]}</b>{name}</a>'
                       for target, name, key, tone in tiles)

    def needs(self) -> str:
        groups = "".join(f"<section><h3>{title} ({len(self.board['needs'][key])})</h3>"
                         f"{self.rows(self.board['needs'][key])}</section>"
                         for key, title in NEEDS if self.board["needs"][key])
        return f'<div class="groups">{groups}</div>' if groups else f"<p>{NOTHING}</p>"

    def following(self) -> str:
        row = self.board["next"]
        if not row:
            return '<p class="dim">No issue can start now.</p>'
        detail = f'<p class="dim">{self.text(row["text"])}</p>' if row["text"] else ""
        return f'<div class="next">{self.title(row)}{detail}</div>'

    def line(self, name: str, values: list[dict[str, Any]], show: Any) -> str:
        hidden = _more(values, HTML_LIMIT)
        shown = "; ".join([*map(show, values[:HTML_LIMIT]), *([f"{hidden} more"] if hidden else [])])
        return f"<p><b>{name}:</b> {shown}</p>" if values else ""


def render_html(board: dict[str, Any]) -> str:
    html, (utc, local) = _Html(board), _times(board)
    milestones = "".join(map(html.milestone, board["milestones"]))
    waiting = html.rows(board["waiting"])
    return PAGE.format(
        title=escape(clean(board["repo"])), style=STYLE, name=html.raw(board["repo"]),
        iso=format_time(board["at"]), utc=utc, local=escape(local), counts=html.counts(),
        first=f'<p class="first"><b>Next:</b> {html.title(board["next"])}</p>' if board["next"] else "",
        notices="".join(f'<p class="notice">{html.text(n)}</p>' for n in board["notices"]), needs=html.needs(),
        milestones=f'<div class="miles">{milestones}</div>' if milestones
        else '<p class="dim">The repository has no milestones.</p>',
        columns="".join(map(html.column, board["columns"])),
        others=html.line("Other open pull requests", board["otherPulls"],
                         lambda p: f"{html.pull(p)} {html.raw(p['title'])}"),
        trackers=html.line("Tracking only", board["tracking"], html.title), next=html.following(),
        waiting=f"<h3>Why the others wait</h3>{waiting}" if waiting else "",
        problems=html.rows(board["problems"], "No problem was found."))


# ---------------------------------------------------------------------------
# Markdown
# ---------------------------------------------------------------------------

def render_markdown(board: dict[str, Any]) -> str:
    """Write text that fits in an issue. Show fewer items if the text is too long."""
    for limit in (20, 10, 5, 2, 1):
        text = _markdown(board, limit)
        if len(text) <= ISSUE_SIZE:
            break
    return text


def _markdown(board: dict[str, Any], limit: int) -> str:
    """Repository text is in code, because code cannot mention, link or load anything."""
    def raw(value: str) -> str:
        text = clean(value).replace("`", "'")
        return f"`{text}`" if text else ""

    def anchor(link: Link) -> str:
        return f"[{'PR ' if link.kind == 'pull' else ''}#{link.number}]({_url(board, link)})"

    def text(parts: Text) -> str:
        return "".join(anchor(p) if isinstance(p, Link) else raw(p) if isinstance(p, Raw) else p for p in parts)

    def rows(values: list[Any], show: Any) -> list[str]:
        hidden = _more(values, limit)
        return [*(f"- {show(v)}" for v in values[:limit]), *([f"- {hidden} more"] if hidden else [])]

    def item(row: dict[str, Any]) -> str:
        return f"{anchor(row['link'])} {raw(row['title'])}" + (f": {text(row['text'])}" if row["text"] else "")

    def pull(value: dict[str, Any]) -> str:
        return f"{anchor(value['link'])} {text(value['text'])}"

    def card(value: dict[str, Any]) -> str:
        facts = [*([raw(value["priority"])] if value["priority"] else []), *map(raw, value["tags"][:CARD_LIMIT]),
                 *_others(value["tags"]), *([text(value["worker"])] if value["worker"] else []),
                 *map(pull, value["pulls"][:CARD_LIMIT]), *_others(value["pulls"])]
        return f"{anchor(value['link'])} {raw(value['title'])}" + (f" ({', '.join(facts)})" if facts else "")

    def milestone(value: dict[str, Any]) -> str:
        filled = value["percent"] // 10
        due = f", due {value['due']:%Y-%m-%d}" if value["due"] else ""
        return f"[{_progress(value).capitalize()}]({_url(board, value['link'])}) " \
               f"{'█' * filled}{'░' * (10 - filled)} {raw(value['title'])}: {value['closed']} closed, " \
               f"{value['open']} open{due}{', **late**' if value['late'] else ''}"

    counts, (utc, _) = board["counts"], _times(board)
    lines = [MARKDOWN_START + f"**{counts['needs']} need you, {counts['progress']} in progress, {counts['blocked']} "
             f"blocked, {counts['problems']} problems.** Data from {utc}.", ""]
    if board["next"]:
        lines += [f"**Next:** {item(board['next'])}", ""]
    lines += [line for notice in board["notices"] for line in (f"> {text(notice)}", "")]
    lines += ["## Needs you", ""]
    for key, title in NEEDS:
        if board["needs"][key]:
            lines += [f"**{title}** ({len(board['needs'][key])})", "", *rows(board["needs"][key], item), ""]
    if not counts["needs"]:
        lines += [NOTHING, ""]
    lines += ["## Milestones", "", *(rows(board["milestones"], milestone) or ["No milestones."]), "", "## Flow", ""]
    for column in board["columns"]:
        if column["cards"]:
            lines += [f"**{column['name']}** ({len(column['cards'])})", "", *rows(column["cards"], card), ""]
    for title, values, show in (("Other open pull requests", board["otherPulls"],
                                 lambda p: f"{pull(p)} {raw(p['title'])}"), ("Tracking only", board["tracking"], item)):
        if values:
            lines += [f"**{title}** ({len(values)})", "", *rows(values, show), ""]
    lines += ["## Next", "", item(board["next"]) if board["next"] else "No issue can start now.", ""]
    if board["waiting"]:
        lines += ["**Why the others wait**", "", *rows(board["waiting"], item), ""]
    lines += ["## Problems", "", *(rows(board["problems"], item) or ["No problem was found."])]
    return "\n".join(lines) + "\n"
