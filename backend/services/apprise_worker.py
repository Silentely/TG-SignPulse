"""Run one Apprise delivery with a public-only socket policy."""

import errno
import ipaddress
import json
import os
import socket
import sys


# Keep the policy local to the delivery process. The original hostname remains
# in the HTTP request and TLS handshake, while connect receives a numeric IP.
class PublicSocket(socket.socket):
    def connect(self, address):
        if self.family not in (socket.AF_INET, socket.AF_INET6):
            raise OSError("Apprise requires a public IP destination")
        host, port = address[:2]
        candidates = socket.getaddrinfo(host, port, self.family, self.type, self.proto)
        if not candidates:
            raise OSError("Apprise destination could not be resolved")
        for _, _, _, _, target in candidates:
            ip = ipaddress.ip_address(target[0])
            if isinstance(ip, ipaddress.IPv6Address):
                embedded = [ip.ipv4_mapped, ip.sixtofour]
                if ip.teredo:
                    embedded.extend(ip.teredo)
            else:
                embedded = []
            if any(
                not item.is_global or item.is_multicast or item.is_reserved
                for item in (ip, *(item for item in embedded if item is not None))
            ):
                raise OSError("Apprise requires a public IP destination")
        return super().connect(candidates[0][4])

    def connect_ex(self, address):
        try:
            self.connect(address)
        except OSError as exc:
            return exc.errno or errno.EACCES
        return 0

    def sendto(self, *args):
        raise OSError("Apprise requires a connected socket")

    if hasattr(socket.socket, "sendmsg"):

        def sendmsg(self, buffers, ancdata=(), flags=0, address=None):
            if address is not None:
                raise OSError("Apprise requires a connected socket")
            return super().sendmsg(buffers, ancdata, flags)


def main() -> int:
    url, title, body = json.load(sys.stdin)
    # A proxy could resolve the destination again outside the socket policy.
    for name in tuple(os.environ):
        if name.lower().endswith("_proxy"):
            os.environ.pop(name)
    os.environ["NO_PROXY"] = "*"
    socket.socket = PublicSocket

    import apprise

    notifier = apprise.Apprise()
    if not notifier.add(url) or len(notifier) != 1:
        return 2
    next(iter(notifier)).verify_certificate = True
    return 0 if notifier.notify(title=title, body=body) else 1


if __name__ == "__main__":
    raise SystemExit(main())
