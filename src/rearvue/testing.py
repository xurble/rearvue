"""Test doubles shared by the test suites. Not used at runtime."""

import requests
from requests.structures import CaseInsensitiveDict


class FakeMediaResponse:
    """A streamed response for tests that mock ``rearvue.utils.get_public_url``.

    ``chunks`` defaults to the whole ``content`` in one chunk. ``chunks_read``
    counts the chunks a caller pulled, so a test can prove a download stopped
    early.
    """

    def __init__(self, content=b"", *, chunks=None, headers=None, status_code=200):
        self.status_code = status_code
        self.headers = CaseInsensitiveDict(headers or {})
        self._chunks = list(chunks) if chunks is not None else [content]
        self.chunks_read = 0
        self.closed = False

    def raise_for_status(self):
        if self.status_code >= 400:
            raise requests.HTTPError(f"{self.status_code} error", response=self)

    def iter_content(self, chunk_size=1):
        for chunk in self._chunks:
            self.chunks_read += 1
            yield chunk

    def close(self):
        self.closed = True
