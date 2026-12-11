"""The account a connection to the review page comes from, read from /proc/net, and the
middleware that answers only the owner and the accounts the page is shared with."""

import os
import socket
import sys
from pathlib import Path

import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from tex_mcp_web.shared import accounts

pytestmark = pytest.mark.skipif(not sys.platform.startswith("linux"), reason="sharing needs Linux")

HEAD = "  sl  local_address rem_address   st tx_queue rx_queue tr tm->when retrnsmt   uid  timeout inode\n"


def row(local: str, remote: str, uid: int, state: str = "01") -> str:
    return f"   0: {local} {remote} {state} 00000000:00000000 00:00000000 00000000  {uid}        0 1 1\n"


def proc_net(tmp_path: Path, tcp: list[str], tcp6: list[str] = ()) -> Path:
    folder = tmp_path / "net"
    folder.mkdir()
    (folder / "tcp").write_text(HEAD + "".join(tcp), encoding="utf-8")
    (folder / "tcp6").write_text(HEAD + "".join(tcp6), encoding="utf-8")
    return folder


def test_an_ipv4_peer_is_the_account_of_its_socket(tmp_path: Path) -> None:
    # The server's socket 127.0.0.1:8765 and the browser's 127.0.0.1:35388, owned by 1002.
    net = proc_net(tmp_path, [row("0100007F:223D", "0100007F:8A3C", 1003), row("0100007F:8A3C", "0100007F:223D", 1002)])
    assert accounts.peer_uid(("127.0.0.1", 0x8A3C), net) == 1002


def test_a_closed_connection_on_the_same_port_is_not_the_account(tmp_path: Path) -> None:
    # A connection that ended waits in TIME_WAIT (06), owned by no account (0), and its port
    # may already be the browser's again; and a socket of the same port to another server is
    # someone else's connection.
    net = proc_net(tmp_path, [row("0100007F:8A3C", "0100007F:223D", 0, "06"),
                              row("0100007F:8A3C", "0100007F:1F90", 1018),
                              row("0100007F:8A3C", "0100007F:223D", 1002)])
    assert accounts.peer_uid(("127.0.0.1", 0x8A3C), net, ("127.0.0.1", 0x223D)) == 1002


def test_ipv6_loopback_and_mapped_peers_are_found(tmp_path: Path) -> None:
    loopback = "00000000000000000000000001000000"
    mapped = "0000000000000000FFFF00000100007F"
    net = proc_net(tmp_path, [], [row(f"{loopback}:1F90", f"{loopback}:223D", 1018),
                                  row(f"{mapped}:1F91", f"{mapped}:223D", 1002)])
    assert accounts.peer_uid(("::1", 0x1F90, 0, 0), net) == 1018
    assert accounts.peer_uid(("::ffff:127.0.0.1", 0x1F91, 0, 0), net) == 1002


def test_a_peer_with_no_socket_here_is_none(tmp_path: Path) -> None:
    net = proc_net(tmp_path, [row("0100007F:223D", "0100007F:8A3C", 1003)])
    assert accounts.peer_uid(("127.0.0.1", 0x8A3C), net) is None
    assert accounts.peer_uid(None, net) is None


def test_a_real_connection_is_this_account() -> None:
    server = socket.socket()
    server.bind(("127.0.0.1", 0))
    server.listen()
    client = socket.create_connection(server.getsockname())
    try:
        _, peer = server.accept()
        assert accounts.peer_uid(peer, sockname=server.getsockname()) == os.getuid()
    finally:
        client.close()
        server.close()


def test_names_and_uids() -> None:
    import pwd
    me = pwd.getpwuid(os.getuid()).pw_name
    assert accounts.uid_of(me) == os.getuid()
    assert accounts.name_of(os.getuid()) == me
    assert accounts.name_of(4_000_000_000) == "4000000000"
    with pytest.raises(ValueError, match="no-such-account-here"):
        accounts.uid_of("no-such-account-here")


async def answering(monkeypatch, uid: int | None, shared):
    """A page behind only_shared, its owner 1003, with the connection's account given."""
    monkeypatch.setattr(accounts, "peer_uid", lambda peer, proc_net=None, sockname=None: uid)
    monkeypatch.setattr(accounts, "name_of", lambda u: {1003: "owner", 1002: "ghpark"}.get(u, str(u)))
    seen = {}

    async def page(request: web.Request) -> web.Response:
        seen.update(account=request.get("account"), owner=accounts.is_owner(request))
        return web.Response(text="ok")

    app = web.Application(middlewares=[accounts.only_shared(1003, lambda: shared)])
    app.router.add_get("/", page)
    client = TestClient(TestServer(app))
    await client.start_server()
    try:
        response = await client.get("/")
        return response.status, await response.text(), seen
    finally:
        await client.close()


async def test_the_owner_is_answered(monkeypatch) -> None:
    status, _, seen = await answering(monkeypatch, 1003, frozenset({1002}))
    assert status == 200 and seen == {"account": "owner", "owner": True}


async def test_a_shared_account_is_answered_by_name(monkeypatch) -> None:
    status, _, seen = await answering(monkeypatch, 1002, frozenset({1002}))
    assert status == 200 and seen == {"account": "ghpark", "owner": False}


async def test_another_account_is_refused(monkeypatch) -> None:
    status, text, seen = await answering(monkeypatch, 1018, frozenset({1002}))
    assert status == 403 and "owner" in text and seen == {}


async def test_a_connection_from_nowhere_known_is_refused(monkeypatch) -> None:
    status, _, seen = await answering(monkeypatch, None, frozenset({1002}))
    assert status == 403 and seen == {}


async def test_without_sharing_every_account_is_answered_as_before(monkeypatch) -> None:
    status, _, seen = await answering(monkeypatch, 1018, None)
    assert status == 200 and seen == {"account": None, "owner": True}
