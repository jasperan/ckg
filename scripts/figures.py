"""Draw the figures of the README and docs/index.html from real ckg output.

    uv run --with fonttools python scripts/figures.py --checkouts DIR --fonts DIR

``--checkouts`` holds clones of pallets/flask, psf/requests and honojs/hono;
``--fonts`` holds Overpass.ttf and OverpassMono.ttf (the variable fonts of
Google Fonts). Text in images is drawn as outlines: GitHub shows SVG images
without loading fonts.
"""

from __future__ import annotations

import argparse
import json
import math
import subprocess
import sys
import tempfile
from html import escape
from pathlib import Path, PurePosixPath

ROOT = Path(__file__).resolve().parent.parent
OUT = ROOT / "docs" / "assets"

TASK = "Session cookie is not refreshed on each request"

# One color per relation, as on a transit map.
THEMES = {
    "light": {
        "ink": "#16232c",
        "muted": "#5b6b76",
        "track": "#d3dce2",
        "station": "#a9b7c0",
        "paper": "#ffffff",
        "call": "#1666c5",
        "history": "#d9730d",
        "import": "#7d929e",
        "test": "#16232c",
    },
    "dark": {
        "ink": "#e8eef2",
        "muted": "#93a4b0",
        "track": "#2b3841",
        "station": "#55656f",
        "paper": "#0d1117",
        "call": "#5aa2f5",
        "history": "#f09a3e",
        "import": "#8299a6",
        "test": "#e8eef2",
    },
}


class Type:
    """Sets text as SVG path data in a variable font."""

    def __init__(self, path: Path) -> None:
        from fontTools.ttLib import TTFont
        from fontTools.varLib import instancer

        self._load = lambda weight: instancer.instantiateVariableFont(TTFont(path), {"wght": weight})
        self._weights: dict[int, tuple] = {}

    def _font(self, weight: int) -> tuple:
        if weight not in self._weights:
            font = self._load(weight)
            self._weights[weight] = (font.getGlyphSet(), font.getBestCmap(), font["head"].unitsPerEm)
        return self._weights[weight]

    def width(self, text: str, size: float, weight: int = 400) -> float:
        glyphs, cmap, em = self._font(weight)
        return sum(glyphs[cmap.get(ord(c), ".notdef")].width for c in text) * size / em

    def __call__(
        self,
        text: str,
        x: float,
        y: float,
        size: float,
        fill: str,
        *,
        weight: int = 400,
        anchor: str = "start",
        rotate: float = 0,
    ) -> str:
        from fontTools.pens.svgPathPen import SVGPathPen
        from fontTools.pens.transformPen import TransformPen

        glyphs, cmap, em = self._font(weight)
        scale = size / em
        cursor = {"start": 0.0, "middle": -0.5, "end": -1.0}[anchor] * self.width(text, size, weight)
        pen = SVGPathPen(glyphs, ntos=lambda v: f"{v:.1f}".rstrip("0").rstrip("."))
        for char in text:
            glyph = glyphs[cmap.get(ord(char), ".notdef")]
            glyph.draw(TransformPen(pen, (scale, 0, 0, -scale, cursor, 0)))
            cursor += glyph.width * scale
        turn = f" rotate({rotate})" if rotate else ""
        return f'<path transform="translate({x:.1f} {y:.1f}){turn}" fill="{fill}" d="{pen.getCommands()}"/>'


def svg(width: int, height: int, label: str, body: list[str], name: str = "") -> str:
    return (
        f'<svg{f' class="{name}"' if name else ""} xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {width} {height}" width="{width}" '
        f'height="{height}" role="img" aria-label="{escape(label, quote=True)}">\n<title>{escape(label)}</title>\n'
        + "\n".join(body)
        + "\n</svg>\n"
    )


def route(points: list[tuple[float, float]], radius: float = 12) -> str:
    """Orthogonal path through ``points`` with rounded corners."""
    out = [f"M{points[0][0]:.1f} {points[0][1]:.1f}"]
    for before, corner, after in zip(points, points[1:], points[2:], strict=False):

        def toward(target: tuple[float, float], corner: tuple[float, float] = corner) -> str:
            dx, dy = target[0] - corner[0], target[1] - corner[1]
            length = math.hypot(dx, dy) or 1
            step = min(radius, length / 2) / length
            return f"{corner[0] + dx * step:.1f} {corner[1] + dy * step:.1f}"

        out.append(f"L{toward(before)}Q{corner[0]:.1f} {corner[1]:.1f} {toward(after)}")
    out.append(f"L{points[-1][0]:.1f} {points[-1][1]:.1f}")
    return "".join(out)


# --------------------------------------------------------------------------- #
# What one task touches, as a transit map
# --------------------------------------------------------------------------- #


def journey(root: Path, task: str, *, starts: int = 3, connected: int = 3, tests: int = 3) -> dict:
    """The parts of a structure map worth drawing, from the real ranking.

    Every stop after the first gets one route, to the best-ranked start file it
    is linked to by its strongest relation.
    """
    from ckg.context import MAX_TESTS, inject_context
    from ckg.graph.discovery import is_test_path
    from ckg.graph.structure_map import _reason, signature_of
    from ckg.project import load_project_graph
    from ckg.retrieval.hybrid import hybrid_retrieve
    from ckg.retrieval.lexical import Query
    from ckg.retrieval.related import related_tests

    graph = load_project_graph(root, refresh="sync")
    assert graph is not None
    found = hybrid_retrieve(task, graph, root=root, top_k=8, max_symbols=3)
    scores = found["file_scores"]
    ranked = [r["node_id"] for r in found["results"]]
    first = ranked[:starts]

    def route_to(file: str, origins: list[str]) -> dict | None:
        """``from`` calls, changed with or imports ``to``, or the other way round."""
        linked = [(a, graph.links[a][file]) for a in origins if file in graph.links.get(a, {})]
        for kind, holds in (
            ("call", lambda link: link.calls or link.called_by),
            ("history", lambda link: link.co_edits > 1),
            ("import", lambda link: True),
        ):
            for origin, link in linked:
                if holds(link):
                    back = kind == "call" and not link.calls  # the arrow points at what is called
                    return {"from": origin[5:], "to": file[5:], "kind": kind, "back": back}
        return None

    near = {f for a in first for f in graph.links.get(a, {}) if not is_test_path(f[5:])} - set(first)
    affinity = {f: max(graph.co_edit_affinity(a, f) for a in first) for f in near}
    near_ranked = sorted(near, key=lambda f: (-scores.get(f, 0.0) - 0.3 * affinity[f], f))[:connected]
    covering = related_tests(
        graph, {a: scores[a] ** 2 for a in ranked[:5]}, query=Query(task), limit=MAX_TESTS
    )
    covering = covering[:tests]
    stops = {
        r["node_id"][5:]: {
            "role": "Read first",
            "rank": i + 1,
            "why": "",
            "symbols": [(s["line"], signature_of(graph, s["node_id"]), s["name"]) for s in r["symbols"]],
        }
        for i, r in enumerate(found["results"][:starts])
    }
    stops |= {
        f[5:]: {"role": "Connected", "why": _reason(graph, f, first), "symbols": []} for f in near_ranked
    }
    stops |= {
        t.test[5:]: {"role": "Test", "why": t.reason("the files to read first"), "symbols": []}
        for t in covering
    }
    routes = [route_to(f, first[:i]) for i, f in enumerate(first) if i]
    routes += [route_to(f, first) for f in (*near_ranked, *(t.test for t in covering))]
    return {
        "task": task,
        "files": sorted(f[5:] for f in graph.files),
        "stops": stops,
        "routes": [r for r in routes if r],
        "text": inject_context(task, root, refresh="sync"),
    }


class Pen:
    """Draws text as outlines in fixed colors, for images."""

    def __init__(self, theme: dict, sans: Type, mono: Type) -> None:
        self.colors, self.sans, self.mono = theme, sans, mono

    def text(
        self, text: str, x: float, y: float, size: float, color: str, *, mono: bool = False, **how
    ) -> str:
        return (self.mono if mono else self.sans)(text, x, y, size, self.colors[color], **how)


class PagePen(Pen):
    """Draws selectable text in the page's own fonts and colors."""

    def __init__(self, sans: Type, mono: Type) -> None:
        super().__init__({k: f"var(--{k})" for k in THEMES["light"]}, sans, mono)

    def text(
        self, text: str, x: float, y: float, size: float, color: str, *, mono: bool = False, **how
    ) -> str:
        turn = f' transform="rotate({how["rotate"]} {x:.1f} {y:.1f})"' if how.get("rotate") else ""
        return (
            f'<text x="{x:.1f}" y="{y:.1f}" font-size="{size}" fill="{self.colors[color]}" '
            f'font-weight="{how.get("weight", 400)}" text-anchor="{how.get("anchor", "start")}"'
            f"{' class=mono' if mono else ''}{turn}>{escape(text)}</text>"
        )


SLOPE = 28  # degrees of the station names


def transit(trip: dict, pen: Pen, top: float) -> tuple[list[str], float, float]:
    """Directories as lines, files as stations, relations as routes.

    ``top`` is where the names of the first line may begin. Returns the drawing
    with its width, 1000 or more, and the y below it.
    """
    from ckg.graph.discovery import is_test_path

    left, right = 150.0, 930.0
    colors, stops = pen.colors, trip["stops"]
    first = {f for f, stop in stops.items() if stop["role"] == "Read first"}
    folders: dict[str, list[str]] = {}
    for file in trip["files"]:
        folders.setdefault(str(PurePosixPath(file).parent), []).append(file)
    lines = [folders[d] for d in {str(PurePosixPath(stop).parent): None for stop in stops}]
    lines.sort(key=lambda files: is_test_path(files[0]))  # code above, tests below
    line_of = {file: i for i, files in enumerate(lines) for file in files}
    x_of: dict[str, float] = {}
    clear = left
    for files in lines:  # evenly spaced, with more room around a start file
        room = [0.7 if f in first else 0.0 for f in files]
        steps = [0.0, *(1 + a + b for a, b in zip(room, room[1:], strict=False))]
        scale = min((right - left) / max(sum(steps), 1), 48.0)
        # A short line stands right of the short ones above it, out of the way
        # of the routes that pass them.
        length = scale * sum(steps)
        start = clear if x_of and clear + length <= right else left
        x_of |= {file: start + scale * sum(steps[: n + 1]) for n, file in enumerate(files)}
        if len(x_of) > len(files):
            clear = start + length + 110

    # Horizontal parts run in lanes between two lines. Nesting them by length
    # keeps routes from crossing: those that return to their line above those
    # that leave it, short before long, then long before short.
    def nesting(r: dict) -> tuple[bool, float]:
        length = abs(x_of[r["to"]] - x_of[r["from"]])
        leaves = line_of[r["to"]] != line_of[r["from"]]
        return leaves, -length if leaves else length

    drawn = sorted((r for r in trip["routes"]), key=nesting)
    lanes = [0] * len(lines)
    lane_of = []
    for r in drawn:
        gap = min(line_of[r["from"]], line_of[r["to"]])
        lane_of.append((gap, lanes[gap]))
        lanes[gap] += 1

    # Where routes dock at a start file: outer docks for upper lanes.
    docks: dict[tuple[int, str], float] = {}
    for file in first:
        here = [
            (n, r["to"] if r["from"] == file else r["from"])
            for n, r in enumerate(drawn)
            if file in (r["from"], r["to"])
        ]
        west = [n for n, other in here if x_of[other] < x_of[file]]
        east = [n for n, other in here if x_of[other] >= x_of[file]]
        order = west + east[::-1]
        for i, n in enumerate(order):
            docks[n, file] = x_of[file] + (i - (len(order) - 1) / 2) * 14

    def name_width(file: str) -> float:
        return pen.mono.width(station_name(file), 17 if file in first else 15, 700 if file in first else 400)

    sin, cos = math.sin(math.radians(SLOPE)), math.cos(math.radians(SLOPE))
    # Names hang below a line that routes only reach from above.
    hanging = [i > 0 and not lane for i, lane in enumerate(lanes)]
    y_of, y = [], top
    width = 1000.0
    for i, files in enumerate(lines):
        named = [f for f in files if f in stops]
        names = max(name_width(f) for f in named) * sin + 34
        y += 24 if hanging[i] else names
        width = max(width, *(x_of[f] + name_width(f) * cos + 14 for f in named))
        y_of.append(y)
        y += names if hanging[i] else 20 + lanes[i] * 13

    bottom = y + 6

    out = []
    for files, y in zip(lines, y_of, strict=True):
        folder = str(PurePosixPath(files[0]).parent)
        short = folder if len(folder) <= 15 else "…/" + folder.rpartition("/")[2]
        short = short if len(short) <= 15 else short[:14] + "…"
        out.append(pen.text(short, 0, y + 5, 15, "muted", mono=True))
        out.append(
            f'<path d="M{x_of[files[0]]:.1f} {y:.1f}H{x_of[files[-1]]:.1f}" stroke="{colors["track"]}" stroke-width="6" stroke-linecap="round"/>'
        )
        out += [
            f'<circle cx="{x_of[f]:.1f}" cy="{y:.1f}" r="4" fill="{colors["station"]}"/>'
            for f in files
            if f not in stops
        ]

    for n, (r, (gap, lane)) in enumerate(zip(drawn, lane_of, strict=True)):
        y = y_of[gap] + 26 + lane * 13
        source, target = (r["to"], r["from"]) if r["back"] else (r["from"], r["to"])
        x1, x2 = docks.get((n, source), x_of[source]), docks.get((n, target), x_of[target])
        y1, y2 = y_of[line_of[source]], y_of[line_of[target]]
        color = colors[r["kind"]]
        head = ""
        if r["kind"] == "call":  # an arrow at what is called
            up = 1 if y2 < y else -1
            tip = y2 + up * (15 if target in first else 11)
            head = f'<path d="M{x2 - 6:.1f} {tip + up * 10:.1f}L{x2:.1f} {tip:.1f}L{x2 + 6:.1f} {tip + up * 10:.1f}Z" fill="{color}"/>'
            y2 = tip + up * 8
        path = route([(x1, y1), (x1, y), (x2, y), (x2, y2)])
        out.append(
            f'<g class="route" data-ends="{escape(r["from"])}|{escape(r["to"])}">'
            f'<path d="{path}" stroke="{color}" stroke-width="3.5" fill="none"/>{head}</g>'
        )

    for file, stop in stops.items():
        x, y = x_of[file], y_of[line_of[file]]
        big, below = file in first, hanging[line_of[file]]
        out.append(f'<g class="stop" data-file="{escape(file)}">')
        if big:  # an interchange, as wide as the routes that dock there
            reach = 13 + max((abs(d - x) for (_, f), d in docks.items() if f == file), default=0)
            out.append(
                f'<rect x="{x - reach:.1f}" y="{y - 13:.1f}" width="{2 * reach:.1f}" height="26" rx="13" fill="{colors["ink"]}"/>'
            )
            out.append(pen.text(str(stop["rank"]), x, y + 5.5, 16, "paper", weight=700, anchor="middle"))
        else:
            out.append(
                f'<circle cx="{x:.1f}" cy="{y:.1f}" r="7" fill="{colors["paper"]}" stroke="{colors["ink"]}" stroke-width="3"/>'
            )
        out.append(
            pen.text(
                station_name(file),
                x + (-3 if below else 4),
                y + (24 if below else -20 if big else -15),
                17 if big else 15,
                "ink",
                mono=True,
                weight=700 if big else 400,
                rotate=SLOPE if below else -SLOPE,
            )
        )
        out.append("</g>")
    return out, width, bottom


def station_name(file: str) -> str:
    """The file's name, with its directory when the name alone says nothing."""
    path = PurePosixPath(file)
    plain = path.name.partition(".")[0] in ("index", "__init__", "mod", "main")
    return f"{path.parent.name}/{path.name}" if plain and path.parent.name else path.name


KIND_LABELS = (("call", "calls"), ("history", "often changed in the same commits"), ("import", "imports"))


def legend(trip: dict, pen: Pen, y: float) -> list[str]:
    out = []
    x = 0.0
    for kind, label in KIND_LABELS:
        if any(kind == r["kind"] for r in trip["routes"]):
            out.append(
                f'<path d="M{x:.1f} {y - 5:.1f}h28" stroke="{pen.colors[kind]}" stroke-width="3.5" stroke-linecap="round"/>'
            )
            out.append(pen.text(label, x + 36, y, 15, "muted"))
            x += 36 + pen.sans.width(label, 15) + 28
    return out


def headline(trip: dict) -> str:
    roles = [s["role"] for s in trip["stops"].values()]
    starts, tests = roles.count("Read first"), roles.count("Test")
    return f"{len(trip['files'])} files. Read these {starts} first, then run these {tests} tests."


def hero(trip: dict, pen: Pen) -> str:
    """The README figure: the Flask journey with its task and answer."""
    body = [
        pen.text(f'$ ckg map "{trip["task"]}"', 0, 18, 16, "muted", mono=True),
        pen.text(headline(trip), 0, 64, 32, "ink", weight=600),
    ]
    drawing, width, bottom = transit(trip, pen, 76)
    height = int(bottom + 40)
    body += drawing + legend(trip, pen, height - 10)
    label = f"ckg map for the task “{trip['task']}” in Flask. " + " ".join(
        f"{role}: {', '.join(f for f, s in trip['stops'].items() if s['role'] == role)}."
        for role in ("Read first", "Connected", "Test")
    )
    return svg(math.ceil(width), height, label, body)


# --------------------------------------------------------------------------- #
# Benchmark chart
# --------------------------------------------------------------------------- #

METHODS = {"ckg": "ckg", "bm25": "BM25", "grep": "grep, ranked by hits"}


def benchmark(results: dict, theme: dict, sans: Type, *, narrow: bool = False) -> str:
    """Dot plot of Acc@k: one row per k, one dot per method."""
    summary = results["summary"]
    n = summary["ckg"]["n"]
    width, left, right = (360, 6, 330) if narrow else (1000, 190, 960)
    top, step = (76, 78) if narrow else (80, 62)
    height = top + 2 * step + 62
    colors = {"ckg": theme["call"], "bm25": theme["station"], "grep": theme["station"]}

    def at(value: float) -> float:
        return left + (right - left) * value / 100

    body = []
    for value in range(0, 101, 25 if narrow else 20):
        body.append(
            f'<path d="M{at(value):.1f} {top - 14}V{height - 34}" stroke="{theme["track"]}" stroke-width="1"/>'
        )
        body.append(
            sans(f"{value}%" if value else "0", at(value), height - 14, 14, theme["muted"], anchor="middle")
        )
    for row, k in enumerate((1, 5, 10)):
        y = top + 10 + row * step
        name = f"in the first {k}" if k > 1 else "ranked first"
        body.append(
            sans(name, 0, y - 30 if narrow else y + 5, 15 if narrow else 17, theme["ink"], weight=600)
        )
        values = {m: summary[m][f"acc@{k}"] for m in METHODS if m in summary}
        low, high = min(values.values()), max(values.values())
        body.append(
            f'<path d="M{at(low):.1f} {y}H{at(high):.1f}" stroke="{theme["track"]}" stroke-width="6"/>'
        )
        for method, value in sorted(values.items(), key=lambda kv: kv[0] == "ckg"):
            big = method == "ckg"
            ink = theme["ink"] if big else theme["muted"]
            body.append(
                f'<circle cx="{at(value):.1f}" cy="{y}" r="{9 if big else 7}" fill="{colors[method]}"/>'
            )
            if big:
                name = "ckg " if row == 0 else ""
                body.append(sans(f"{name}{value:.0f}%", at(value) + 16, y + 6, 18, ink, weight=600))
            else:
                name = f"{method.replace('bm', 'BM')} " if row == 0 else ""
                lowest = value == low  # the two may be close: one reads leftwards, one rightwards
                x, anchor = (at(value) + 3, "end") if lowest else (at(value) - 3, "start")
                text = f"{name}{value:.0f}" if lowest else f"{value:.0f} {name}".strip()
                body.append(sans(text, x, y - 14, 14, ink, anchor=anchor))
    label = f"Share of {n} issues where every file of the real fix is found. " + "; ".join(
        f"{METHODS[m]}: " + ", ".join(f"{summary[m][f'acc@{k}']}% in the first {k}" for k in (1, 5, 10))
        for m in METHODS
        if m in summary
    )
    return svg(width, height, label, body, "narrow" if narrow else "wide")


# --------------------------------------------------------------------------- #
# Excerpts
# --------------------------------------------------------------------------- #

RENAMED = ("src/click/utils.py", "format_filename", "display_filename")  # in click


def map_excerpt(trip: dict) -> str:
    """The start of each part of a map, cut to a readable width."""
    out = [f'$ ckg map "{trip["task"]}"']
    for part, files, symbols in (("Start here", 3, 2), ("Connected files", 2, 0), ("Tests", 3, 0)):
        rows = trip["text"].partition(f"### {part}\n\n")[2].partition("\n\n")[0].splitlines()
        out += [f"### {part}", ""]
        taken = listed = 0
        for row in rows:
            if row.startswith("- "):
                taken, listed = taken + 1, 0
            else:
                listed += 1
            if taken <= files and listed <= symbols:
                out.append(row if len(row) <= 104 else row[:103].rstrip() + "…")
        out += ["  …", ""]
    return "\n".join(out[:-1])


def impact_excerpt(root: Path) -> str:
    """What ``ckg impact`` says after a function was renamed and its users were not."""
    from ckg.project import load_project_graph
    from ckg.report import impact_report

    path, old, new = RENAMED
    with tempfile.TemporaryDirectory() as tmp:
        tree = Path(tmp) / root.name
        subprocess.run(["git", "clone", "-q", str(root), str(tree)], check=True)
        source = (tree / path).read_text(encoding="utf-8")
        assert source.count(f"def {old}(") == 1
        (tree / path).write_text(source.replace(f"def {old}(", f"def {new}("), encoding="utf-8")
        graph = load_project_graph(tree, refresh="sync", cache_dir=Path(tmp) / "cache")
        assert graph is not None
        report = impact_report(graph, tree, files=[], symbols=[], since=None)
    parts = report.replace(f", gone from {path}", "").strip().split("\n\n")
    shown = []
    for part in parts:  # the first rows of what comes after the news
        title, *rows = part.split("\n")
        few = 7 if title.startswith(("Change", "Broken")) else 3
        shown.append("\n".join([title, *rows[:few], *(["  …"] if len(rows) > few else [])]))
    return "$ ckg impact\n" + "\n\n".join(shown)


# --------------------------------------------------------------------------- #
# The page
# --------------------------------------------------------------------------- #

JOURNEYS = (
    ("flask", "Flask", TASK),
    ("requests", "Requests", "Session.request drops the timeout when following a redirect"),
    ("hono", "Hono", "JWT middleware accepts expired tokens"),
)


def page(checkouts: Path, sans: Type, mono: Type) -> dict[str, str]:
    """Replacements for the slots of docs/index.html."""
    pen = PagePen(sans, mono)
    tabs, panels, details = [], [], {}
    for i, (repo, name, task) in enumerate(JOURNEYS):
        trip = journey(checkouts / repo, task)
        drawing, width, bottom = transit(trip, pen, 0)
        chosen = str(i == 0).lower()
        tabs.append(
            f'<button role="tab" id="tab-{repo}" aria-controls="trip-{repo}" aria-selected="{chosen}"'
            f"{'' if i == 0 else ' tabindex=-1'}><b>{name}</b><span>{escape(task)}</span></button>"
        )
        label = f"Map of {name}: " + "; ".join(f"{s['role'].lower()} {f}" for f, s in trip["stops"].items())
        height = int(bottom + 10)
        panels.append(
            f'<div role="tabpanel" id="trip-{repo}" aria-labelledby="tab-{repo}"{"" if i == 0 else " hidden"}>'
            f'<div class="scroll"><svg viewBox="0 0 {width:.0f} {height}" role="group" aria-label="{escape(label)}">'
            f"{''.join(drawing)}</svg></div>"
            f"<details><summary>What the agent receives</summary><pre>{escape(trip['text'])}</pre></details></div>"
        )
        details[repo] = {
            file: {**stop, "symbols": [{"line": line, "signature": sig} for line, sig, _ in stop["symbols"]]}
            for file, stop in trip["stops"].items()
        }
    command, _, report = impact_excerpt(checkouts / "click").partition("\n")
    return {
        "impact": f'<pre><span class="c">{escape(command)}</span>\n{escape(report)}</pre>',
        "tabs": "\n".join(tabs),
        "panels": "\n".join(panels),
        "stops": json.dumps(details, ensure_ascii=False).replace("</", "<\\/"),
    }


def social(trip: dict, pen: Pen) -> str:
    """1280x640 card for link previews."""
    drawing, width, bottom = transit(trip, pen, 0)
    return svg(
        1280,
        640,
        "ckg: a code graph for coding agents",
        [
            f'<rect width="1280" height="640" fill="{pen.colors["paper"]}"/>',
            pen.text("ckg", 72, 112, 60, "ink", weight=700),
            pen.text("A code graph for coding agents:", 72, 186, 44, "ink", weight=600),
            pen.text("where to look, what a change affects,", 72, 240, 44, "muted", weight=600),
            pen.text("which tests to run", 72, 294, 44, "muted", weight=600),
            f'<g transform="translate(72 306) scale({min(1136 / width, 320 / bottom):.3f})">{"".join(drawing)}</g>',
        ],
    )


def fill(html: str, slots: dict[str, str]) -> str:
    """Replace what is between ``<!-- slot:name -->`` and ``<!-- /slot -->``."""
    for name, content in slots.items():
        before, _, rest = html.partition(f"<!-- slot:{name} -->")
        _, _, after = rest.partition("<!-- /slot -->")
        assert after, f"no slot {name}"
        html = f"{before}<!-- slot:{name} -->\n{content}\n<!-- /slot -->{after}"
    return html


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--checkouts", type=Path, required=True)
    ap.add_argument("--fonts", type=Path, required=True)
    ap.add_argument("--results", type=Path, default=ROOT / "benchmarks" / "results" / "verified.json")
    args = ap.parse_args()
    sans, mono = Type(args.fonts / "Overpass.ttf"), Type(args.fonts / "OverpassMono.ttf")
    trip = journey(args.checkouts / "flask", TASK)
    OUT.mkdir(parents=True, exist_ok=True)
    results = json.loads(args.results.read_text()) if args.results.exists() else None
    for name, theme in THEMES.items():
        (OUT / f"map-{name}.svg").write_text(hero(trip, Pen(theme, sans, mono)), encoding="utf-8")
        if results:
            (OUT / f"benchmark-{name}.svg").write_text(benchmark(results, theme, sans), encoding="utf-8")
    (OUT / "social.svg").write_text(social(trip, Pen(THEMES["light"], sans, mono)), encoding="utf-8")
    site = ROOT / "docs" / "index.html"
    slots = page(args.checkouts, sans, mono)
    if results:
        theme = {k: f"var(--{k})" for k in THEMES["light"]}
        charts = [benchmark(results, theme, sans), benchmark(results, theme, sans, narrow=True)]
        slots["chart"] = "\n".join(charts)
    readme = ROOT / "README.md"
    excerpts = {"map": map_excerpt(trip), "impact": impact_excerpt(args.checkouts / "click")}
    excerpts = {name: f"```console\n{text}\n```" for name, text in excerpts.items()}
    readme.write_text(fill(readme.read_text(encoding="utf-8"), excerpts), encoding="utf-8")
    site.write_text(fill(site.read_text(encoding="utf-8"), slots), encoding="utf-8")
    return 0


if __name__ == "__main__":
    sys.exit(main())
