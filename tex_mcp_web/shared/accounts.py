"""The account a connection to a review page comes from, for a page shared on one machine.

People who log in to one Linux machine can work on one paper or deck. The page belongs to the
account that runs it, the owner, whose agent answers Call agent, and the configuration names the
other accounts it is shared with. A request reaches the page over a loopback connection, and
Linux lists every TCP socket in /proc/net/tcp and /proc/net/tcp6 with the account that owns it:
the socket whose own address is the request's peer is the other end of the connection, opened
by the browser, the SSH session that forwards the port, or the tool that relays the page, each
run by the person looking. No password or token is asked for.

Shared by the review tools. It is written in tex-mcp-web, and scripts/share_page.py copies it to
the others. A copy is never edited by hand.
"""

from __future__ import annotations

import ipaddress
import sys
from collections.abc import Awaitable, Callable
from pathlib import Path

from aiohttp import web

PROC_NET = Path("/proc/net")

Handler = Callable[[web.Request], Awaitable[web.StreamResponse]]


def _hex_address(peer: tuple) -> tuple[str, str] | None:
    """The file and the address:port of *peer* as /proc/net writes them: each 32-bit word of
    the address in the machine's byte order, the port in hex."""
    try:
        address = ipaddress.ip_address(peer[0].split("%")[0])
        port = int(peer[1])
    except (TypeError, ValueError, IndexError):
        return None
    packed = address.packed
    words = [packed[i:i + 4] for i in range(0, len(packed), 4)]
    if sys.byteorder == "little":
        words = [word[::-1] for word in words]
    return ("tcp" if address.version == 4 else "tcp6"), f"{b''.join(words).hex().upper()}:{port:04X}"


ESTABLISHED = "01"


def peer_uid(peer: tuple | None, proc_net: Path = PROC_NET, sockname: tuple | None = None) -> int | None:
    """The uid of the account whose socket is *peer*, the far end of a loopback connection
    as the transport's peername gives it, or None when this machine lists no such socket.
    Only an open connection counts, to *sockname*, this end, when it is given: a connection
    that ended waits with no account on a port the browser may use again, and the same port
    may hold a connection to another server."""
    found = _hex_address(peer) if peer else None
    if found is None:
        return None
    name, local = found
    here = _hex_address(sockname) if sockname else None
    try:
        lines = (proc_net / name).read_text(encoding="ascii").splitlines()[1:]
    except OSError:
        return None
    for line in lines:
        fields = line.split()
        if (len(fields) > 7 and fields[1] == local and fields[3] == ESTABLISHED
                and (here is None or fields[2] == here[1])):
            return int(fields[7])
    return None


def uid_of(name: str) -> int:
    """The uid of the account *name*. ValueError names an account this machine lacks."""
    import pwd  # Not on Windows, where nothing is shared.

    try:
        return pwd.getpwnam(name).pw_uid
    except KeyError:
        raise ValueError(f"no account {name} on this machine") from None


def name_of(uid: int) -> str:
    """The name of the account *uid*, or the number when it has none."""
    import pwd

    try:
        return pwd.getpwuid(uid).pw_name
    except KeyError:
        return str(uid)


def is_owner(request: web.Request) -> bool:
    """Whether *request* comes from the page's owner: always, while the page is not shared."""
    return request.get("owner", True)


def only_shared(owner: int, shared: Callable[[], frozenset[int] | None]) -> Callable[[web.Request, Handler], Awaitable[web.StreamResponse]]:
    """The middleware that, while *shared()* names accounts (an empty set included), answers
    only the account *owner* and those, and tells the handlers who asks: request["account"],
    the account's name, and request["owner"]. While *shared()* is None, as on a page that is
    not shared, it passes every request on as before. The set is read on every request, so an
    account taken off the list is turned away at its next one."""

    @web.middleware
    async def middleware(request: web.Request, handler: Handler) -> web.StreamResponse:
        allowed = shared()
        if allowed is None:
            return await handler(request)
        transport = request.transport
        uid = None if transport is None else peer_uid(transport.get_extra_info("peername"),
                                                      sockname=transport.get_extra_info("sockname"))
        if uid is None or (uid != owner and uid not in allowed):
            raise web.HTTPForbidden(text=f"This review page is {name_of(owner)}'s, and the owner shares it "
                                         "only with the accounts they chose.")
        request["account"] = name_of(uid)
        request["owner"] = uid == owner
        return await handler(request)

    return middleware
