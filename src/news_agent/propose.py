"""`news-agent propose`: the harness's only way to change invest/* memory. Every change is checked here, then staged
for the memory review: staging is enforced by this code, not asked for in the prompt."""

import json
import re
from collections import Counter
from pathlib import Path

from mindslice import MindSliceError, Workspace
from mindslice.model.card import parse_card
from mindslice.operations.writer import mounted_base

from .runner import invest_slice_dir

ID = re.compile(r"invest/watchlist|invest/(macro|theses|entities)/[a-z0-9][a-z0-9-]*")
OPS = ("create", "replace", "patch", "append")
LINK = re.compile(r"\[\[([^\]|]+)")
LISTS = {"tags", "aliases", "extends", "supersedes"}
SECTIONS = ("**核心假设 (Premise)**", "**当前状态与置信度 (Conviction)**", "**关键验证记录 (Evidence)**",
            "**预设证伪条件 (Kill Criteria)**")
DATED = re.compile(r"\[\d{4}-\d{2}-\d{2}\]")
ARCHIVED = re.compile(r"invest/archive/[a-z0-9-]+")


def _texts(w: dict) -> list[str]:
    content = w.get("content") or ""
    texts = content if isinstance(content, list) else [content]
    return [*texts, w.get("summary") or "", *(e.get("new", "") for e in w.get("edits") or [])]


def check_links(w: dict, ws: Path, baked: Path | None, batch: set[str]) -> list[str]:
    """Links between invest cards must resolve: cards already in @invest are linked `[[@invest/invest/...]]` (an
    unqualified link only searches @overlay, and a staged change to such a card may be discarded)."""
    problems = []
    for target in (m.strip() for t in _texts(w) for m in LINK.findall(t)):
        if target.startswith("@invest/"):
            path = target.removeprefix("@invest/")
            if not (baked and (baked / f"{path}.md").exists()):
                problems.append(f"{w['id']}: 链接 [[{target}]] 指向不存在的卡片")
        elif target.startswith("invest/"):
            if baked and (baked / f"{target}.md").exists():
                problems.append(f"{w['id']}: 链接 [[{target}]] 要写成 [[@invest/{target}]]")
            elif not (target in batch or any((ws / d / f"{target}.md").exists() for d in ("overlay", "staging"))):
                problems.append(f"{w['id']}: 链接 [[{target}]] 指向不存在的卡片")
    return problems


def check(w: dict, ws: Path, baked: Path | None, batch: set[str]) -> list[str]:
    if not isinstance(w, dict) or not isinstance(w.get("id"), str):
        return [f"每条变更必须是带 id 的 JSON 对象: {w!r}"[:200]]
    card, op = w["id"], w.get("op", "create")
    problems = []
    if not ID.fullmatch(card):
        problems.append(f"{card}: id 只能是 invest/watchlist、invest/macro|theses|entities/<小写 slot>")
    if op not in OPS:
        problems.append(f"{card}: op 只能是 {' / '.join(OPS)}")
    if op == "append" and card.startswith("invest/theses/"):
        problems.append(f"{card}: 主线卡不能 append（会加到 Kill Criteria 之后），改用 patch")
    if op == "patch" and not w.get("edits"):
        problems.append(f"{card}: patch 需要 edits")
    if not w.get("reason"):
        problems.append(f"{card}: 缺少 reason")
    if w.get("load", "as-needed") != "as-needed":
        problems.append(f"{card}: invest 卡片不能设置 load=\"{w['load']}\"")
    unknown = set(w) - {"id", "op", "title", "summary", "content", "edits", "reason", "load", *LISTS}
    if unknown:
        problems.append(f"{card}: 不认识的字段 {sorted(unknown)}")
    return problems + check_links(w, ws, baked, batch)


def _body(w: dict) -> str:
    content = w.get("content") or ""
    return "\n".join(content) if isinstance(content, list) else content


def current_body(engine, table, card: str) -> str:
    raw, _ = engine.staging.prospective_state(card, table.overlay.root)
    if raw is None:
        base = mounted_base(engine, table, card)
        raw = base[1] if base else ""
    return parse_card(raw).body


def check_thesis(engine, table, w: dict) -> list[str]:
    """Thesis cards keep their four sections, and no change drops a section, a dated evidence entry or a link to the
    archived evidence: a rewrite is compared with the current card, a patch edit with the text it replaces."""
    card, op = w["id"], w.get("op", "create")
    if not card.startswith("invest/theses/"):
        return []
    if op == "patch":
        pairs = [(e.get("old", ""), e.get("new", "")) for e in w["edits"]]
    else:
        text = _body(w)
        missing = [s for s in SECTIONS if s not in text]
        if missing:
            return [f"{card}: 主线卡正文要有这四段：{'、'.join(SECTIONS)}；缺少 {'、'.join(missing)}"]
        pairs = [(current_body(engine, table, card), text)] if op == "replace" else []
    problems = []
    for old, new in pairs:
        lost = [s for s in SECTIONS if s in old and s not in new]
        lost += sorted((Counter(DATED.findall(old)) - Counter(DATED.findall(new))).elements())
        lost += sorted(set(ARCHIVED.findall(old)) - set(ARCHIVED.findall(new)))
        if lost:
            problems.append(f"{card}: 改动丢掉了原有的 {'、'.join(lost)}；四段结构、带日期的历史证据和归档链接要原样保留")
    return problems


class ProposalRejected(ValueError):
    """Abort the journalled batch after collecting validation errors."""


def propose(mem: dict, writes: list[dict]) -> tuple[list[str], list[str]]:
    """Validate each proposal against its predecessor. Publish all staging changes together."""
    ws = Path(mem["workspace"]).expanduser()
    batch = {w["id"] for w in writes if isinstance(w, dict) and isinstance(w.get("id"), str)}
    problems, staged = [], []
    with Workspace(ws) as engine, engine._writing() as table:
        baked = invest_slice_dir(ws)
        try:
            with engine.history.batch():
                for w in writes:
                    try:
                        issues = check(w, ws, baked, batch) or check_thesis(engine, table, w)
                        if issues:
                            problems.extend(issues)
                            continue
                        spec = {k: v for k, v in w.items() if v not in (None, "", [])}  # empty = leave as is
                        op = spec.get("op", "create")
                        if op == "create" or "tags" in w:
                            tags = list(spec.get("tags") or [])
                            spec["tags"] = tags if "invest" in tags else ["invest", *tags]
                        if "content" in spec:
                            spec["content"] = _body(spec)
                        out = engine.write(**spec, stage=True)
                    except (MindSliceError, AttributeError, KeyError, TypeError, ValueError) as exc:
                        card = w.get("id") if isinstance(w, dict) else "?"
                        problems.append(f"{card}: 写入失败: {exc}")
                        continue
                    staged.append(f"staged: {out['address']} ({op})" + "".join(
                        f"\n  warning: {x.get('message', x) if isinstance(x, dict) else x}"
                        for x in out.get("warnings") or []))
                if problems:
                    raise ProposalRejected
        except ProposalRejected:
            return [], problems
    return staged, []


def load(source: str, stdin) -> list[dict]:
    value = json.loads(stdin.read() if source == "-" else Path(source).read_text(encoding="utf-8"))
    return value if isinstance(value, list) else [value]
