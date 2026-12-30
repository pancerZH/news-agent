import re
import shutil
import subprocess

import pytest

from news_agent import cli
from news_agent.archive import archive, fill_parts, split_thesis_evidence
from news_agent.propose import propose
from news_agent.runner import verify

THESIS = "invest/theses/t"
SECTIONS = ("- **核心假设 (Premise)**: p", "- **当前状态与置信度 (Conviction)**: [2026-11-01] c", "- **预设证伪条件 (Kill Criteria)**: k")


def ms(ws, *args):
    return subprocess.run([shutil.which("mindslice"), "-w", str(ws), *args], check=True, capture_output=True, text=True)


def write(ws, card, content, *extra):
    ms(ws, "write", card, "--title", card, "--summary", "s", "--tag", "invest", "--content", content, "--reason", "r", *extra)


def text(date, n=0):
    return f"fact {date} #{n} " + "x" * 80


def thesis(dates):
    evidence = " ".join(f"[{d}] {text(d)}" for d in sorted(dates, reverse=True))
    return "\n".join([*SECTIONS[:2], f"- **关键验证记录 (Evidence)**: {evidence}", SECTIONS[2]])


def body(ws, card):
    return (ws / f"overlay/{card}.md").read_text().split("+++", 2)[2]


def archives(ws):
    return {p.stem: p.read_text() for p in (ws / "overlay/invest/archive").glob("*.md")}


@pytest.fixture
def mem(workspace):
    return {"workspace": workspace, "mindslice": shutil.which("mindslice"), "max_card_chars": 600, "keep_evidence_chars": 250}


def test_thesis_evidence_is_split_by_entry_and_quoted_dates_stay_inside():
    label, entries = split_thesis_evidence(
        "- **E**: [2026-12-05] a, see [2026-12-01] note [2026-12-03 晚] b [2026-12-03] c [2026-12-03] d")
    assert label == "- **E**: "
    assert entries == [("2026-12-05", "[2026-12-05] a, see [2026-12-01] note "), ("2026-12-03 晚", "[2026-12-03 晚] b "),
                       ("2026-12-03", "[2026-12-03] c [2026-12-03] d")]
    misplaced = "- **E**: [2026-12-01] a [2026-12-05] b"
    label, entries = split_thesis_evidence(misplaced)
    assert [d for d, _ in entries] == ["2026-12-05", "2026-12-01"]


def test_a_full_part_is_followed_by_a_new_one():
    assert fill_parts([], ["a" * 60, "b" * 60, "c" * 30], 100) == {1: ["a" * 60], 2: ["b" * 60, "c" * 30]}
    assert fill_parts([100, 90], ["a" * 60], 100) == {3: ["a" * 60]}
    assert fill_parts([20], ["a" * 60], 100) == {1: ["a" * 60]}


def test_old_evidence_moves_word_for_word_and_the_rest_stays(workspace, mem):
    dates = ["2026-11-20", "2026-11-28 晚", "2026-12-01", "2026-12-03", "2026-12-08", "2026-12-09"]
    write(workspace, THESIS, thesis(dates))
    bullets = [f"- **补充验证 [{d}]**: {text(d)}" for d in dates]
    write(workspace, "invest/entities/e", "\n".join(["- **Ticker**: E", "- **当前状态**: [2026-10-01] now", *bullets]))
    write(workspace, "invest/entities/short", bullets[0])

    moved, problems = archive(mem)
    assert problems == [] and len(moved) == 2
    done = archives(workspace)
    assert set(done) == {"t-2026-11", "t-2026-12", "e-2026-11", "e-2026-12"}
    main, entity = body(workspace, THESIS), body(workspace, "invest/entities/e")
    for d in dates:  # each entry is in exactly one place, the newest two on the card
        t_places = [main, done["t-2026-11"], done["t-2026-12"]]
        e_places = [entity, done["e-2026-11"], done["e-2026-12"]]
        assert [f"[{d}] {text(d)}" in p for p in t_places].count(True) == 1
        assert [f"- **补充验证 [{d}]**: {text(d)}" in p for p in e_places].count(True) == 1
        assert (text(d) in main) == (text(d) in entity) == (d >= "2026-12-08")
    assert all(s in main for s in SECTIONS) and "- **当前状态**: [2026-10-01] now" in entity
    links = "- **历史证据归档**: [[invest/archive/t-2026-11]]、[[invest/archive/t-2026-12]]\n"
    assert main.index("[2026-12-08]") < main.index(links) < main.index("Kill Criteria")
    assert "- **主卡**: [[invest/theses/t]]" in done["t-2026-11"]
    assert verify(mem) == []
    assert archive(mem) == ([], [])


def test_later_evidence_joins_the_archive_already_baked(workspace, mem):
    write(workspace, THESIS, thesis(["2026-12-01", "2026-12-02", "2026-12-03", "2026-12-04", "2026-12-05"]))
    archive(mem)
    ms(workspace, "bake", "@invest", "--prefix", "invest/", "--yes")
    label = "**关键验证记录 (Evidence)**: "
    new = " ".join(f"[2026-12-{d}] {text(d)}" for d in ("09", "08", "07"))
    ms(workspace, "write", THESIS, "--op", "patch", "--edit", label, f"{label}{new} ", "--reason", "r")
    moved, problems = archive(mem)
    assert problems == [] and len(moved) == 1
    together = body(workspace, THESIS) + "".join(archives(workspace).values())
    for d in ("01", "02", "03", "04", "05"):
        assert together.count(f"[2026-12-{d}] {text(f'2026-12-{d}')}") == 1
    assert "- **历史证据归档**: [[@invest/invest/archive/t-2026-12]]" in body(workspace, THESIS)
    assert verify(mem) == []


def test_a_card_with_a_staged_change_waits(workspace, mem):
    write(workspace, THESIS, thesis([f"2026-12-0{d}" for d in range(1, 8)]))
    ms(workspace, "write", THESIS, "--op", "patch", "--edit", "(Premise)**: p", "(Premise)**: q", "--stage", "--reason", "r")
    assert archive(mem) == ([], [])
    ms(workspace, "apply", f"@overlay/{THESIS}")
    assert len(archive(mem)[0]) == 1


def test_propose_keeps_the_archive_links(workspace, mem):
    write(workspace, THESIS, thesis([f"2026-12-0{d}" for d in range(1, 8)]))
    archive(mem)
    now = body(workspace, THESIS).split("\n\ns\n\n", 1)[-1]
    dropped = re.sub(r"- \*\*历史证据归档.*\n", "", now)
    staged, problems = propose(mem, [{"id": THESIS, "op": "replace", "content": dropped, "reason": "r"}])
    assert staged == [] and "invest/archive/t-2026-12" in problems[0]
    label = "**关键验证记录 (Evidence)**: "
    staged, problems = propose(mem, [{"id": THESIS, "op": "patch", "summary": "new", "reason": "r",
                                      "edits": [{"old": label, "new": f"{label}[2026-12-09] new（C1，x） "}]}])
    assert problems == [] and staged == [f"staged: @overlay/{THESIS} (patch)"]


def test_run_archives_after_the_review(project, workspace, monkeypatch, capsys):
    from conftest import fake_encode
    from news_agent import embed_cluster

    config = project / "config.toml"
    config.write_text(config.read_text().replace("max_card_chars = 5000", "max_card_chars = 600")
                      .replace("keep_evidence_chars = 4000", "keep_evidence_chars = 250"))
    monkeypatch.setattr(embed_cluster, "encode", fake_encode)
    monkeypatch.chdir(project)
    args = ["--config", str(config)]
    cli.main([*args, "init-memory"])
    write(workspace, "invest/entities/e", "\n".join(f"- **补充验证 [2026-12-0{d}]**: {text(d)}" for d in range(1, 8)))
    assert cli.main([*args, "run", "--edition", "am"]) == 0
    assert "archive: invest/entities/e: 5 条证据 -> invest/archive/e-2026-12" in capsys.readouterr().out
    assert cli.main([*args, "archive"]) == 0
    assert "archive: no oversized cards" in capsys.readouterr().out
