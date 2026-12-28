"""Shared behavior for outbound urllib requests."""
from socket import gaierror
from urllib.error import URLError
from urllib.request import HTTPRedirectHandler


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def url_request_not_sent(exc):
    return isinstance(exc.reason if isinstance(exc, URLError) else exc, (gaierror, ConnectionRefusedError))
