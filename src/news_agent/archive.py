"""Keep the invest/* cards short: once a card outgrows `[memory] max_card_chars`, its older dated evidence moves word for
word to invest/archive/<card>-<YYYY-MM>, which the card links to. Nothing is judged or reworded, so it needs no review."""

import re
from itertools import groupby
from pathlib import Path

from mindslice import MindSliceError, Workspace
from mindslice.model.card import parse_card

from .runner import invest_slice_dir

DATE = r"\d{4}-\d{2}-\d{2}(?: 晚)?"
# `- **关键验证记录 (Evidence)**: [2026-12-03] ...` or `- **补充验证 [2026-12-03 晚]**: ...`; 当前状态 is no evidence
DATED_BULLET = re.compile(rf"- \*\*(?!当前状态)[^*\[]*(?:\*\*[:：] ?)?\[({DATE})\]")
EVIDENCE = "- **关键验证记录 (Evidence)**"
LINKS = "- **历史证据归档**: "

Entry = tuple[str, str]  # (date, text)


def split_thesis_evidence(bullet: str) -> tuple[str, list[Entry]]:
    """A thesis card's single Evidence bullet as (label, entries), newest first as it is written.

    A date out of that order is one quoted inside an entry, so it stays part of the entry before it."""
    head, *pieces = re.split(rf"(?=\[{DATE}\] )", bullet)
    entries, quoted = [], ""
    for text in reversed(pieces):
        date = text[1:text.index("]")]
        if entries and date < entries[0][0]:
            quoted = text + quoted
            continue
        if entries and date == entries[0][0]:
            entries[0] = (date, text + quoted + entries[0][1])
        else:
            entries.insert(0, (date, text + quoted))
        quoted = ""
    if quoted:  # the bullet does not start with its newest entry
        entries.append((quoted[1:quoted.index("]")], quoted))
    return head, entries


def count_newest(entries: list[Entry], room: int) -> int:
    """How many entries (newest first) fit in `room` characters; at least one."""
    kept = used = 0
    for _, text in entries:
        used += len(text)
        if kept and used > room:
            break
        kept += 1
    return kept


def split_card(card: str, body: str, room: int) -> tuple[list[str], list[Entry], int]:
    """(bullets that stay, bullets to archive oldest first, index where the links to the archive go)."""
    bullets = [b for b in re.split(r"\n(?=- )", body.strip("\n")) if not b.startswith(LINKS)]
    if card.startswith("invest/theses/"):
        at = next((i for i, b in enumerate(bullets) if b.startswith(EVIDENCE)), None)
        if at is None:
            return bullets, [], 0
        head, entries = split_thesis_evidence(bullets[at])
        n = count_newest(entries, room)
        bullets[at] = (head + "".join(text for _, text in entries[:n])).rstrip()
        return bullets, [(date, f"- {text.strip()}") for date, text in reversed(entries[n:])], at + 1
    dated = sorted(((m[1], i) for i, b in enumerate(bullets) if (m := DATED_BULLET.match(b))), reverse=True)
    old = sorted(dated[count_newest([(date, bullets[i]) for date, i in dated], room):])
    moved = {i for _, i in old}
    return ([b for i, b in enumerate(bullets) if i not in moved], [(date, bullets[i]) for date, i in old],
            min((i for _, i in dated), default=0))


def fill_parts(sizes: list[int], bullets: list[str], limit: int) -> dict[int, list[str]]:
    """Which part of a month's archive each bullet goes to (1, 2, ...), given the sizes of the parts there are."""
    out: dict[int, list[str]] = {}
    n, used = max(len(sizes), 1), sizes[-1] if sizes else 0
    for bullet in bullets:
        if used and used + len(bullet) > limit:
            n, used = n + 1, 0
        out.setdefault(n, []).append(bullet)
        used += len(bullet)
    return out


def archive(mem: dict) -> tuple[list[str], list[str]]:
    """Archive the older evidence of every oversized card, one transaction per card: (what moved, problems)."""
    ws, limit = Path(mem["workspace"]).expanduser(), mem["max_card_chars"]
    moved, problems = [], []
    with Workspace(ws) as engine:
        baked = invest_slice_dir(ws)
        roots = [r for r in (baked, ws / "overlay") if r]  # an overlay copy replaces the baked card
        files = {str(p.relative_to(r).with_suffix("")): p for r in roots for p in (r / "invest").rglob("*.md")}
        pending = {i["address"].removeprefix("@overlay/") for i in engine.diff()["items"]}

        def size(card: str) -> int:
            parsed = parse_card(files[card].read_text(encoding="utf-8"))
            return len(parsed.summary) + len(parsed.body)

        def link(card: str) -> str:
            return f"[[@invest/{card}]]" if baked and (baked / f"{card}.md").exists() else f"[[{card}]]"

        for card in sorted(c for c in files if c.startswith(("invest/theses/", "invest/entities/", "invest/macro/"))):
            if size(card) <= limit or card in pending:  # a staged change only applies to the card it was made for
                continue
            now = engine.read(f"./{card}")
            bullets, old, at = split_card(card, now["body"], mem["keep_evidence_chars"])
            if not old:
                continue
            base, writes = f"invest/archive/{card.rsplit('/', 1)[1]}", []
            archives = sorted(c for c in files if re.fullmatch(rf"{base}-\d{{4}}-\d{{2}}(-\d+)?", c))
            for month, entries in groupby(old, key=lambda e: e[0][:7]):
                parts = [c for c in archives if c.startswith(f"{base}-{month}")]
                for n, chunk in fill_parts([size(c) for c in parts], [text for _, text in entries], limit).items():
                    if n <= len(parts):
                        writes.append({"id": parts[n - 1], "op": "append", "content": chunk})
                        continue
                    title = f"{now['title']} · 历史证据 {month}" + (f"（{n}）" if n > 1 else "")
                    writes.append({"id": f"{base}-{month}" + (f"-{n}" if n > 1 else ""), "op": "create", "title": title,
                                   "summary": f"{title}：按时间先后排列，原文照搬；最新进展和当前判断见主卡。",
                                   "tags": ["invest", "archive"], "content": [f"- **主卡**: {link(card)}", *chunk]})
            archives = sorted({*archives, *(w["id"] for w in writes)})
            bullets.insert(at, LINKS + "、".join(map(link, archives)))
            writes.append({"id": card, "op": "replace", "content": "\n".join(bullets), "if_match": now["sha256"]})
            first, *rest = writes
            try:
                engine.write(**first, also=rest, stage=False,
                             reason=f"news-agent archive: {card} 超过 {limit} 字符，较早的 {len(old)} 条证据原文搬到归档卡")
            except MindSliceError as exc:
                problems.append(f"{card}: 归档失败，卡片未改动: {exc}")
                continue
            moved.append(f"{card}: {len(old)} 条证据 -> {', '.join(w['id'] for w in writes[:-1])}")
    return moved, problems
