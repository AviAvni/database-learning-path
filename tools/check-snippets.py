#!/usr/bin/env python3
"""Compare every quoted source line in the guides with the pinned file it names.

Why this exists
---------------
CLAUDE.md says a quoted snippet "carries the line numbers it actually
occupies". `check-reading-depth.py` checks that the numbers are *there*;
nothing checked that the text beside them is what the file says. The first run
found 33 misquoted lines in two topic 13 guides: right line numbers, code that
was a paraphrase.

A line is compared after dropping whitespace and trailing comments, because the
guides add their own comments to quoted code. Elided ranges ("...") are
skipped. A block is checked only when a file named in it, or in the prose just
above it, exists in a pinned repo the guide mentions; blocks that match no
such file at all are counted as unresolved, not reported as errors, because
most of them are worked arithmetic or diagrams.

    tools/check-snippets.py                          # every guide
    tools/check-snippets.py topics/13-graph-engines  # one topic

Exit status is 1 when a quoted line differs. Not run in CI: it needs the
clones, or one fetch per file for the pins that are not cloned (cached under
.cache/ afterwards).
"""

import importlib.util
import re
import sys
from concurrent.futures import ThreadPoolExecutor
from functools import lru_cache
from pathlib import Path

sys.dont_write_bytecode = True
HERE = Path(__file__).resolve().parent
_spec = importlib.util.spec_from_file_location("pinned", HERE / "pinned-source.py")
pinned = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(pinned)

EXT = "rs|c|h|cc|cpp|hpp|go|py|java|scala|ts|tla|lean|inl|cu|cuh|in|y|l|td|proto"
FILE = re.compile(rf"([A-Za-z0-9_./+-]+\.(?:{EXT}))\b")
BLOCK = re.compile(r"```[a-z+]*\n(.*?)```", re.S)
GUTTER = re.compile(r"^ *(\d{1,6})(?:[ |:│]+)(.*)$", re.M)
COMMENT = re.compile(r"/\*.*?\*/|//.*$|/\*.*$|\s#\s.*$|\s--\s.*$")
CONTEXT = 1200  # characters of prose above a block searched for its file name
MAX_FILES = 25  # candidates kept when a bare name such as mod.rs is ambiguous
LOOKS_QUOTED = 0.5  # mean similarity above which an unmatched block is a misquote


def squash(s: str) -> str:
    return re.sub(r"\s+", "", s)


def code(s: str) -> str:
    return squash(COMMENT.sub("", s))


@lru_cache(None)
def lines(repo: str, path: str) -> tuple:
    try:
        return tuple(pinned.source(*pinned.resolve(repo, None), path).split("\n"))
    except (pinned.Fail, OSError):
        return ()


def load_tree(repo: str):
    try:
        return repo, pinned.tree(*pinned.resolve(repo, None))
    except pinned.Fail:
        return repo, None


def same(quoted: str, actual: str) -> bool:
    q, a = code(quoted), code(actual)
    # A guide may wrap or truncate a long line, so either may contain the other.
    return squash(quoted) == squash(actual) or (
        q[:60] in squash(actual) or (len(a) > 7 and a[:60] in squash(quoted))
    )


def similarity(quoted, src) -> float:
    from difflib import SequenceMatcher

    return sum(
        SequenceMatcher(None, code(s), code(src[n - 1])).ratio()
        for n, s in quoted
        if 0 < n <= len(src)
    ) / len(quoted)


def check(guide: Path, trees: dict):
    text = guide.read_text("utf8")
    low = text.lower()
    repos = [
        r
        for r, t in trees.items()
        if t and re.search(rf"(?<![a-z0-9]){re.escape(r.lower())}(?![a-z0-9])", low)
    ]
    checked = unresolved = 0
    errors = []
    for b in BLOCK.finditer(text):
        quoted = [
            (int(m[1]), m[2])
            for m in GUTTER.finditer(b[1])
            if len(code(m[2])) >= 8 and "..." not in m[2] and "…" not in m[2]
        ]
        if len(quoted) < 2:
            continue
        found = []
        names = FILE.findall(text[max(0, b.start() - CONTEXT) : b.start()] + b[1])
        for name in dict.fromkeys(names):
            name = name.lstrip("./")
            hits = []
            for r in repos:
                tail = name[len(r) + 1 :] if name.startswith(r + "/") else name
                hits += [(r, p) for p in trees[r] if p == tail or p.endswith("/" + tail)]
            found += hits[:MAX_FILES]
        found = list(dict.fromkeys(found))
        if not found:
            unresolved += 1
            continue

        def hits_in(f):
            src = lines(*f)
            return sum(0 < n <= len(src) and same(s, src[n - 1]) for n, s in quoted)

        best = max(found, key=hits_in)
        if not hits_in(best):
            best = max(found, key=lambda f: similarity(quoted, lines(*f)))
            if similarity(quoted, lines(*best)) < LOOKS_QUOTED:
                unresolved += 1
                continue
        for n, s in quoted:
            checked += 1
            # One block may quote two files, so any candidate can own a line.
            if any(0 < n <= len(lines(*f)) and same(s, lines(*f)[n - 1]) for f in found):
                continue
            src = lines(*best)
            at = text[: b.start()].count("\n") + 1
            errors.append(
                f"{guide}:{at}: {best[0]} {best[1]}:{n}\n"
                f"    guide  {s.strip()[:110]}\n"
                f"    source {(src[n - 1].strip() if 0 < n <= len(src) else '<past end of file>')[:110]}"
            )
    return checked, unresolved, errors


def main() -> int:
    args = sys.argv[1:]
    if any(a in ("-h", "--help") for a in args):
        print(__doc__)
        return 0
    roots = [Path(a) for a in args] or [HERE.parent / "topics"]
    guides = sorted(
        {g for r in roots for g in ([r] if r.is_file() else r.rglob("*.md"))}
    )
    if not guides:
        print("no markdown files found", file=sys.stderr)
        return 2
    text = "\n".join(g.read_text("utf8") for g in guides).lower()
    mentioned = [r for r in pinned.pins() if r.lower() in text]
    with ThreadPoolExecutor(16) as ex:
        trees = dict(ex.map(load_tree, mentioned))
        results = list(ex.map(lambda g: check(g, trees), guides))
    errors = [e for r in results for e in r[2]]
    for e in errors:
        print(e)
    missing = sorted(r for r, t in trees.items() if t is None)
    if missing:
        print(f"not checked, pin could not be listed: {', '.join(missing)}")
    print(
        f"{sum(r[0] for r in results)} quoted lines checked in {len(guides)} files, "
        f"{len(errors)} differ; {sum(r[1] for r in results)} numbered blocks "
        f"name no pinned file"
    )
    return 1 if errors else 0


if __name__ == "__main__":
    sys.exit(main())
