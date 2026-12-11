"""A page shared with other accounts on this machine: it answers them and its owner and no one
else, tells the page who is looking, keeps what acts as the owner on Overleaf or on the install
to the owner, and writes each comment under its writer's account."""

from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest
import yaml
from aiohttp import WSMsgType
from aiohttp.test_utils import TestClient, TestServer

from tex_mcp_web.config import load_config
from tex_mcp_web.server import TexMcpWebServer
from tex_mcp_web.shared import accounts

pytestmark = pytest.mark.skipif(not sys.platform.startswith("linux"), reason="sharing needs Linux")

OWNER, MATE, STRANGER = getattr(os, "getuid", lambda: 0)(), 5001, 5002
NAMES = {OWNER: "boss", MATE: "mate", STRANGER: "stranger"}
PAPER = ("\\documentclass{article}\n\\begin{document}\n\\section{Introduction}\nSome prose.\n"
         "\\section{Methods}\nSome methods.\n\\end{document}\n")


@pytest.fixture
def who(monkeypatch):
    """The account the next requests come from, as /proc/net would name it."""
    now = {"uid": OWNER}
    monkeypatch.setattr(accounts, "peer_uid", lambda peer, proc_net=None, sockname=None: now["uid"])
    monkeypatch.setattr(accounts, "name_of", lambda uid: NAMES.get(uid, str(uid)))

    def uid_of(name: str) -> int:
        for uid, known in NAMES.items():
            if known == name:
                return uid
        raise ValueError(f"no account {name} on this machine")

    monkeypatch.setattr(accounts, "uid_of", uid_of)
    return now


def paper(tmp_path: Path, extra: str = "share: [mate]\n") -> Path:
    (tmp_path / "paper.tex").write_text(PAPER, encoding="utf-8", newline="")
    config = tmp_path / ".tex-mcp-web.yaml"
    config.write_text(f"main: paper.tex\n{extra}", encoding="utf-8", newline="")
    return config


async def started(config: Path):
    server = TexMcpWebServer(load_config(config))
    from tex_mcp_web.structure import parse_structure
    server.structure = parse_structure(config.parent)
    client = TestClient(TestServer(server.app))
    await client.start_server()
    return client, server


@pytest.fixture
async def shared(tmp_path: Path, who):
    client, server = await started(paper(tmp_path))
    try:
        yield client, server, tmp_path
    finally:
        await client.close()


COMMENT = {"anchor": {"kind": "source_range", "file": "paper.tex", "line_start": 4, "line_end": 4},
           "text": "Say more."}


async def test_without_share_any_account_is_answered(tmp_path: Path, who) -> None:
    client, _ = await started(paper(tmp_path, ""))
    try:
        who["uid"] = STRANGER
        assert (await client.get("/comments")).status == 200
        assert await (await client.get("/account")).json() == {"account": None, "owner": "boss", "owner_view": True,
                                                                 "sharing": False, "can_share": True}
    finally:
        await client.close()


async def test_a_shared_account_reads_and_comments(shared, who) -> None:
    client, _, _ = shared
    who["uid"] = MATE
    assert (await client.get("/comments")).status == 200
    assert (await client.post("/comments", json=COMMENT)).status == 201
    assert await (await client.get("/account")).json() == {"account": "mate", "owner": "boss", "owner_view": False,
                                                             "sharing": True, "can_share": True}


@pytest.mark.parametrize("path", ["/", "/ws", "/comments", "/pdf", "/account"])
async def test_an_account_not_shared_with_gets_403_everywhere(shared, who, path) -> None:
    client, _, _ = shared
    who["uid"] = STRANGER
    response = await client.get(path)
    assert response.status == 403 and "boss" in await response.text()


async def test_a_teammate_saves_the_source(shared, who) -> None:
    client, _, folder = shared
    who["uid"] = MATE
    opened = await (await client.get("/source", params={"path": "paper.tex"})).json()
    response = await client.put("/source", params={"path": "paper.tex"},
                                json={"text": opened["text"].replace("Some methods.", "Better methods."),
                                      "revision": opened["revision"]})
    assert response.status == 200 and "Better methods." in (folder / "paper.tex").read_text(encoding="utf-8")


async def test_a_teammate_may_apply_and_reject_suggestions_and_press_call_agent(shared, who) -> None:
    client, _, _ = shared
    who["uid"] = MATE
    # No such comment: answered as anyone would be, not refused for being a teammate.
    assert (await client.post("/comments/none/apply-suggestion", json={})).status != 403
    assert (await client.post("/comments/none/reject-suggestion", json={})).status != 403
    assert (await client.post("/review-request")).status == 200


@pytest.mark.parametrize(("method", "path"), [
    ("post", "/overleaf/cookie"), ("delete", "/overleaf/cookie"), ("post", "/overleaf/comments"),
    ("post", "/overleaf/changes/accept"), ("post", "/overleaf/git/push"), ("post", "/overleaf/files/send"),
    ("post", "/overleaf/sync"), ("post", "/overleaf/connect"), ("get", "/overleaf/upstream"),
    ("post", "/update"), ("post", "/translation/model"), ("post", "/translations/again"),
])
async def test_what_acts_as_the_owner_is_the_owners_alone(shared, who, method, path) -> None:
    client, _, _ = shared
    who["uid"] = MATE
    response = await getattr(client, method)(path, json={})
    assert response.status == 403 and "Only boss" in await response.text()


async def test_the_page_token_is_not_asked_for_on_a_shared_page(tmp_path: Path, who, monkeypatch) -> None:
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config-home"))
    client, _ = await started(paper(tmp_path, "share: [mate]\npage_token: true\n"))
    try:
        who["uid"] = MATE
        assert (await client.get("/comments")).status == 200
    finally:
        await client.close()


async def test_an_account_taken_off_the_list_is_closed_and_refused(shared, who) -> None:
    client, server, folder = shared
    who["uid"] = MATE
    ws = await client.ws_connect("/ws")
    await ws.receive_json()
    (folder / ".tex-mcp-web.yaml").write_text("main: paper.tex\nshare: []\n", encoding="utf-8", newline="")
    await server.apply_config()
    while (message := await ws.receive()).type not in (WSMsgType.CLOSE, WSMsgType.CLOSED, WSMsgType.CLOSING):
        pass
    assert (await client.get("/comments")).status == 403
    who["uid"] = OWNER
    assert (await client.get("/comments")).status == 200


async def test_the_owners_own_programs_still_reach_a_shared_page(shared, who) -> None:
    client, _, _ = shared
    who["uid"] = OWNER
    assert (await client.post("/review-request")).status == 200
    assert (await client.get("/comments")).status == 200
    assert (await client.get("/account")).status == 200


def writers(comment: dict) -> list:
    return [entry.get("account") for entry in comment["thread"]]


async def test_a_comment_and_its_replies_name_their_writers(shared, who) -> None:
    client, _, _ = shared
    who["uid"] = MATE
    made = await (await client.post("/comments", json=COMMENT)).json()
    who["uid"] = OWNER
    replied = await (await client.post(f"/comments/{made['id']}/reply", json={"text": "Agreed."})).json()
    assert writers(replied) == ["mate", "boss"]


async def test_entries_carry_no_account_on_a_page_not_shared(tmp_path: Path, who) -> None:
    client, _ = await started(paper(tmp_path, ""))
    try:
        made = await (await client.post("/comments", json=COMMENT)).json()
        assert "account" not in made["thread"][0]
    finally:
        await client.close()


async def test_only_its_writer_rewrites_or_deletes_an_entry(shared, who) -> None:
    client, _, _ = shared
    who["uid"] = OWNER
    made = await (await client.post("/comments", json=COMMENT)).json()
    await client.post(f"/comments/{made['id']}/reply", json={"text": "One more thing."})
    who["uid"] = MATE
    assert (await client.post(f"/comments/{made['id']}/edit", json={"index": 1, "text": "Changed."})).status == 403
    assert (await client.post(f"/comments/{made['id']}/delete-entry", json={"index": 1})).status == 403
    mine = await (await client.post(f"/comments/{made['id']}/reply", json={"text": "Mine."})).json()
    assert (await client.post(f"/comments/{made['id']}/edit", json={"index": 2, "text": "Mine, better."})).status == 200
    assert writers(mine) == ["boss", "boss", "mate"]


async def test_a_teammate_cannot_change_an_entry_that_is_on_overleaf(shared, who) -> None:
    client, server, _ = shared
    who["uid"] = OWNER
    made = await (await client.post("/comments", json=COMMENT)).json()
    server.comments.reply(made["id"], "From a co-author.", "human", name="Kim")
    who["uid"] = MATE
    assert (await client.post(f"/comments/{made['id']}/edit", json={"index": 1, "text": "x"})).status == 403
    assert (await client.post(f"/comments/{made['id']}/delete-entry", json={"index": 1})).status == 403


def test_the_agent_reads_who_wrote_each_entry() -> None:
    from tex_mcp_web.comments import ThreadEntry
    from tex_mcp_web.mcp_server import _agent_entry
    assert _agent_entry(ThreadEntry(author="human", at="2026-12-11T10:00:00+00:00", text="Why?", account="mate"))["account"] == "mate"
    assert "account" not in _agent_entry(ThreadEntry(author="agent", at="2026-12-11T10:00:00+00:00", text="Because."))


async def test_the_press_line_names_a_teammate_who_pressed(shared, who) -> None:
    client, server, _ = shared
    who["uid"] = MATE
    press = (await (await client.post("/review-request")).json())["calls"]
    assert server._review_line(press).endswith(" -- pressed by mate")
    who["uid"] = OWNER
    press = (await (await client.post("/review-request")).json())["calls"]
    assert "pressed by" not in server._review_line(press)


async def test_the_press_line_is_as_before_on_a_page_not_shared(tmp_path: Path, who) -> None:
    client, server = await started(paper(tmp_path, ""))
    try:
        press = (await (await client.post("/review-request")).json())["calls"]
        assert "pressed by" not in server._review_line(press)
    finally:
        await client.close()


async def test_the_owner_does_not_rewrite_a_teammates_words_either(shared, who) -> None:
    client, _, _ = shared
    who["uid"] = MATE
    made = await (await client.post("/comments", json=COMMENT)).json()
    who["uid"] = OWNER
    assert (await client.post(f"/comments/{made['id']}/edit", json={"index": 0, "text": "Changed."})).status == 403


def test_the_people_of_this_machine_are_listed_without_the_owner(tmp_path: Path, monkeypatch) -> None:
    import types
    homes = tmp_path / "home"
    for name in ("boss", "mate", "intern"):
        (homes / name).mkdir(parents=True)
    users = [types.SimpleNamespace(pw_name=name, pw_uid=uid, pw_dir=str(homes / name))
             for name, uid in (("boss", OWNER), ("mate", MATE), ("intern", STRANGER), ("daemon", 2),
                               ("nobody", 65534), ("gone", 5003))]
    monkeypatch.setattr(accounts, "_users", lambda: users)
    monkeypatch.setattr(accounts, "_logged_in", lambda: {"mate"})
    proc = tmp_path / "proc"
    for pid, uid, comm, cmdline in ((10, STRANGER, "python3", b"python\0-m\0tex_mcp_web.cli\0mcp\0"),
                                    (11, MATE, "bash", b"bash\0")):
        (proc / str(pid)).mkdir(parents=True)
        (proc / str(pid) / "status").write_text(f"Name:\t{comm}\nUid:\t{uid}\t{uid}\t{uid}\t{uid}\n")
        (proc / str(pid) / "comm").write_text(f"{comm}\n")
        (proc / str(pid) / "cmdline").write_bytes(cmdline)
    assert accounts.people(OWNER, frozenset({MATE}), proc) == [
        {"name": "intern", "online": False, "tools": True, "shared": False},
        {"name": "mate", "online": True, "tools": False, "shared": True},
    ]


async def test_the_owner_shares_from_the_page_and_it_applies_at_once(shared, who, monkeypatch) -> None:
    client, server, folder = shared
    monkeypatch.setattr(accounts, "people", lambda owner, shared, proc=None: [
        {"name": "mate", "online": True, "tools": False, "shared": True}])
    assert (await (await client.get("/share/accounts")).json())[0]["name"] == "mate"
    answer = await client.post("/share", json={"accounts": ["mate", "stranger"]})
    assert answer.status == 200 and (await answer.json())["share"] == ["mate", "stranger"]
    assert yaml.safe_load((folder / ".tex-mcp-web.yaml").read_text(encoding="utf-8"))["share"] == ["mate", "stranger"]
    who["uid"] = STRANGER
    assert (await client.get("/comments")).status == 200
    who["uid"] = OWNER
    assert (await client.post("/share", json={"accounts": ["nobody-here"]})).status == 400
    assert (await client.post("/share", json={"accounts": "mate"})).status == 400


@pytest.mark.parametrize(("method", "path"), [("get", "/share/accounts"), ("post", "/share")])
async def test_the_share_list_is_the_owners_alone(shared, who, method, path) -> None:
    client, _, _ = shared
    who["uid"] = MATE
    assert (await getattr(client, method)(path, json={"accounts": ["mate"]})).status == 403


async def closes(ws) -> None:
    while (await ws.receive()).type not in (WSMsgType.CLOSE, WSMsgType.CLOSED, WSMsgType.CLOSING):
        pass


async def test_a_teammate_does_nothing_on_overleaf_through_a_comment(shared, who, monkeypatch) -> None:
    client, server, _ = shared
    who["uid"] = OWNER
    made = await (await client.post("/comments", json=COMMENT)).json()
    # The thread came from Overleaf: resolving or reopening it reaches Overleaf as the owner.
    monkeypatch.setattr(server, "_overleaf_ledger", lambda: {"t1": {"comment": made["id"]}})
    who["uid"] = MATE
    sent = await client.post(f"/comments/{made['id']}/reply", json={"text": "To all.", "overleaf": True})
    assert sent.status == 409
    assert (await client.post(f"/comments/{made['id']}/resolve")).status == 409
    assert (await client.post("/comments/status", json={"ids": [made["id"]], "status": "resolved"})).status == 409
    assert [entry["text"] for entry in server.comments.get(made["id"]).to_dict()["thread"]] == ["Say more."]


@pytest.mark.parametrize("path", ["/share/accounts", "/overleaf/upstream"])
async def test_head_is_refused_where_get_is(shared, who, path) -> None:
    client, _, _ = shared
    who["uid"] = MATE
    assert (await client.head(path)).status == 403


async def test_a_teammate_deletes_only_a_thread_of_their_own(shared, who) -> None:
    client, _, _ = shared
    who["uid"] = OWNER
    owners = await (await client.post("/comments", json=COMMENT)).json()
    who["uid"] = MATE
    assert (await client.delete(f"/comments/{owners['id']}")).status == 403
    mine = await (await client.post("/comments", json=COMMENT)).json()
    assert (await client.delete(f"/comments/{mine['id']}")).status == 200


async def test_sharing_turned_on_closes_the_pages_opened_before(tmp_path: Path, who) -> None:
    config = paper(tmp_path, "")
    client, server = await started(config)
    try:
        who["uid"] = STRANGER
        ws = await client.ws_connect("/ws")
        await ws.receive_json()
        config.write_text("main: paper.tex\nshare: [mate]\n", encoding="utf-8", newline="")
        await server.apply_config()
        await closes(ws)
    finally:
        await client.close()


async def test_sharing_turned_off_under_a_page_token_closes_a_teammates_page(shared, who) -> None:
    client, server, folder = shared
    who["uid"] = MATE
    ws = await client.ws_connect("/ws")
    await ws.receive_json()
    (folder / ".tex-mcp-web.yaml").write_text("main: paper.tex\npage_token: true\n", encoding="utf-8", newline="")
    await server.apply_config()
    await closes(ws)


async def test_sharing_from_the_page_keeps_the_rest_of_the_configuration(shared, who) -> None:
    client, _, folder = shared
    config = folder / ".tex-mcp-web.yaml"
    config.write_text("# my paper\nmain: paper.tex  # the top file\nshare: [mate]\n", encoding="utf-8", newline="")
    who["uid"] = OWNER
    assert (await client.post("/share", json={"accounts": ["mate", "stranger"]})).status == 200
    assert config.read_text(encoding="utf-8").startswith("# my paper\nmain: paper.tex  # the top file\n")
    assert (await client.post("/share", json={})).status == 400
    assert "stranger" in config.read_text(encoding="utf-8")


@pytest.mark.parametrize("path", ["/overleaf/connect", "/overleaf/git/push", "/overleaf/files/send", "/overleaf/sync"])
async def test_a_shared_page_does_nothing_on_overleaf_even_for_its_owner(shared, who, path) -> None:
    client, _, _ = shared
    who["uid"] = OWNER
    answer = await client.post(path, json={"link": "https://www.overleaf.com/project/0123456789abcdef01234567"})
    assert answer.status == 409
    assert "shared" in (await answer.json())["error"]


async def test_a_machine_without_uids_still_serves_the_page(tmp_path: Path, monkeypatch) -> None:
    import getpass

    # As on Windows: no os.getuid and no pwd.
    monkeypatch.delattr(os, "getuid")
    monkeypatch.setitem(sys.modules, "pwd", None)
    client, _ = await started(paper(tmp_path, ""))
    try:
        assert (await client.get("/comments")).status == 200
        told = await (await client.get("/account")).json()
        assert (told["owner"], told["owner_view"], told["sharing"]) == (getpass.getuser(), True, False)
    finally:
        await client.close()
