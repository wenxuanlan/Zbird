"""Bounded direct-file staging; no proxy, credentials, retry, or application imports."""
from __future__ import annotations

import http.client
import io
import ipaddress
from pathlib import Path
import queue
import shutil
import socket
import ssl
import stat
import threading
import time
from urllib.parse import urljoin, urlsplit, urlunsplit

MAX_BYTES = 10 * 1024 * 1024
DEADLINE = 30.0
MAX_REDIRECTS = 3
KEEP_SECONDS = 24 * 60 * 60
MAX_FILES = 16
_DNS_SLOTS = threading.BoundedSemaphore(4)


class DownloadError(ValueError):
    """Messages are fixed codes, never remote input."""


def parse_url(url: str, *, allowed_ports=(80, 443)):
    try:
        if (not isinstance(url, str) or not url or len(url) > 8192
                or any(ord(c) <= 32 or ord(c) == 127 for c in url) or '\\' in url):
            raise ValueError
        p = urlsplit(url)
        if (p.scheme not in ('http', 'https') or not p.hostname or p.username is not None
                or p.password is not None or p.fragment or '%' in p.hostname):
            raise ValueError
        host = p.hostname.encode('idna').decode('ascii')
        port = p.port if p.port is not None else (443 if p.scheme == 'https' else 80)
        if port not in allowed_ports or p.netloc.endswith(':'):
            raise ValueError
        authority = f'[{host}]' if ':' in host else host
        if port != (443 if p.scheme == 'https' else 80):
            authority += f':{port}'
        target = urlunsplit(('', '', p.path or '/', p.query, ''))
        target.encode('ascii')
        return p.scheme, host, port, authority, target
    except (ValueError, UnicodeError):
        raise DownloadError('invalid_file_url') from None


def valid_name(name: str) -> bool:
    return (isinstance(name, str) and 0 < len(name) <= 200 and name not in ('.', '..')
            and name.split('.')[0].upper() not in {'CON', 'PRN', 'AUX', 'NUL', *(f'COM{i}' for i in range(1, 10)), *(f'LPT{i}' for i in range(1, 10))}
            and not name.endswith((' ', '.'))
            and not any(ord(c) < 32 or ord(c) == 127 or c in '\\/:*?"<>|' for c in name))


def _public(address: str) -> bool:
    ip = ipaddress.ip_address(address)
    # Mapped/tunnel encodings can reach a different address family; reject outright.
    return (ip.is_global and not ip.is_multicast and not ip.is_reserved
            and not (isinstance(ip, ipaddress.IPv6Address)
                     and (ip.ipv4_mapped or ip.sixtofour or ip.teredo)))


def _resolve(host, port, remaining):
    # getaddrinfo has no timeout. Bound both caller wait and abandoned resolver threads.
    if not _DNS_SLOTS.acquire(blocking=False):
        raise DownloadError('file_dns_busy')
    result = queue.Queue(maxsize=1)

    def work():
        try:
            result.put(socket.getaddrinfo(host, port, type=socket.SOCK_STREAM))
        except Exception:
            result.put(None)
        finally:
            _DNS_SLOTS.release()

    try:
        threading.Thread(target=work, daemon=True).start()
    except BaseException:
        _DNS_SLOTS.release()
        raise
    try:
        answers = result.get(timeout=remaining())
    except queue.Empty:
        raise DownloadError('file_download_deadline') from None
    remaining()
    if not answers:
        raise DownloadError('file_dns_failed')
    if any(a[0] not in (socket.AF_INET, socket.AF_INET6) or not _public(a[4][0]) for a in answers):
        raise DownloadError('file_address_blocked')
    return answers[0]


class _DeadlineReader(io.RawIOBase):
    def __init__(self, sock, remaining):
        self.sock, self.remaining = sock, remaining

    def readable(self):
        return True

    def readinto(self, buffer):
        self.sock.settimeout(self.remaining())
        n = self.sock.recv_into(buffer)
        self.remaining()
        return n


class _HTTPStream:
    def __init__(self, sock, remaining):
        self.sock, self.remaining = sock, remaining

    def makefile(self, mode):
        return io.BufferedReader(_DeadlineReader(self.sock, self.remaining))


def _linked(path: Path) -> bool:
    try:
        info = path.lstat()
        return stat.S_ISLNK(info.st_mode) or bool(getattr(info, 'st_file_attributes', 0) & 0x400)
    except FileNotFoundError:
        return False


def _reserve(root: Path) -> Path:
    if any(_linked(p) for p in (root, *root.parents)):
        raise DownloadError('file_staging_unavailable')
    root = root / 'send-file-url-v1'
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    if _linked(root):
        raise DownloadError('file_staging_unavailable')
    # Serialize expiry+reservation across processes so an old stat cannot delete a new slot.
    # ponytail: a crash leaves a fail-closed lock; operator removes it after confirming no owner.
    lock = root / '.reserve-lock'
    try:
        handle = lock.open('xb')
    except FileExistsError:
        raise DownloadError('file_staging_busy') from None
    try:
        # Fixed exclusive slots bound disk; never touch historical filebox assets.
        for i in range(MAX_FILES):
            directory = root / str(i)
            if _linked(directory):
                continue
            try:
                if directory.is_dir() and time.time() - directory.stat().st_mtime > KEEP_SECONDS:
                    shutil.rmtree(directory)
                directory.mkdir(mode=0o700)
                return directory / 'payload'
            except FileExistsError:
                continue
        raise DownloadError('file_staging_full')
    finally:
        handle.close()
        lock.unlink()


def discard(path: Path) -> None:
    path.unlink(missing_ok=True)
    path.parent.rmdir()


def download(url: str, root: Path, check=lambda: None) -> Path:
    """Return an exclusively staged path. Caller retains after any possible submission.

    Only our 16 slots are reclaimed on later downloads after 24h, not on acceptance.
    This retention window is NOT proof the gateway finished asynchronously reading.
    """
    return download_resource(url, root, check)


def download_resource(url: str, root: Path, check=lambda: None, *, max_bytes=MAX_BYTES,
                      deadline=DEADLINE, headers=None, allowed_host=None, allowed_ports=(80, 443)) -> Path:
    """Service-controlled limits/headers; each redirect still uses pinned public DNS."""
    headers = dict(headers or {})
    if any(not isinstance(k, str) or not isinstance(v, str) or
           any(ord(c) < 32 or ord(c) > 126 for c in k + v) or ':' in k
           or k.lower() in ('host', 'connection', 'accept-encoding') for k, v in headers.items()):
        raise DownloadError('invalid_headers')
    header_text = ''.join(f'{k}: {v}\r\n' for k, v in headers.items())
    end = time.monotonic() + deadline

    def remaining():
        budget = check()
        left = end - time.monotonic()
        if budget is not None:
            left = min(left, budget)
        if left <= 0:
            raise DownloadError('file_download_deadline')
        return left

    path = None
    try:
        remaining()
        parse_url(url, allowed_ports=allowed_ports)
        path = _reserve(Path(root))
        for hop in range(MAX_REDIRECTS + 1):
            scheme, host, port, authority, target = parse_url(url, allowed_ports=allowed_ports)
            if allowed_host is not None and not allowed_host(host):
                raise DownloadError('file_host_blocked')
            family, socktype, proto, _, address = _resolve(host, port, remaining)
            sock = socket.socket(family, socktype, proto)
            response = None
            try:
                sock.settimeout(remaining())
                sock.connect(address)  # Numeric sockaddr from the checked DNS snapshot; no second resolution.
                remaining()
                if scheme == 'https':
                    sock.settimeout(remaining())
                    sock = ssl.create_default_context().wrap_socket(sock, server_hostname=host)
                    remaining()
                request = (f'GET {target} HTTP/1.1\r\nHost: {authority}\r\n'
                           'Accept-Encoding: identity\r\nConnection: close\r\n\r\n')
                sock.settimeout(remaining())
                request = request.replace('Accept-Encoding:', header_text + 'Accept-Encoding:', 1)
                sock.sendall(request.encode('ascii'))
                response = http.client.HTTPResponse(_HTTPStream(sock, remaining))
                response.begin()
                remaining()
                if response.status in (301, 302, 303, 307, 308):
                    location = response.getheader('Location')
                    if not location or hop == MAX_REDIRECTS:
                        raise DownloadError('file_redirect_limit')
                    url = urljoin(url, location)
                    if scheme == 'https' and parse_url(url, allowed_ports=allowed_ports)[0] != 'https':
                        raise DownloadError('file_redirect_downgrade')
                    continue
                if response.status != 200:
                    raise DownloadError('file_http_status')
                lengths = response.headers.get_all('Content-Length', [])
                if lengths and (len(lengths) != 1 or not lengths[0].isascii()
                                or not lengths[0].isdigit() or int(lengths[0]) > max_bytes):
                    raise DownloadError('file_size_limit')
                if response.getheader('Content-Encoding', 'identity').lower() != 'identity':
                    raise DownloadError('file_encoding_blocked')
                total = 0
                with path.open('xb') as output:
                    while True:
                        remaining()
                        chunk = response.read1(min(65536, max_bytes + 1 - total))
                        remaining()
                        if not chunk:
                            break
                        total += len(chunk)
                        if total > max_bytes:
                            raise DownloadError('file_size_limit')
                        output.write(chunk)
                if lengths and total != int(lengths[0]):
                    raise DownloadError('file_incomplete')
                remaining()
                return path
            finally:
                if response is not None:
                    response.close()
                sock.close()
    except BaseException:
        if path is not None:
            discard(path)
        raise
