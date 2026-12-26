"""Response headers and payload limits shared by local routes and the phone gateway."""

import json

from starlette.responses import Response

from veil.brain.memory_native import MERGED_MEMORY_LIMIT_BYTES, TITLE_LIMIT, WHY_LIMIT
from veil.chat.attachment_utils import MAX_ATTACHMENT_BYTES, MAX_VIDEO_UPLOAD_BYTES

MAX_MEDIA_BYTES = MAX_VIDEO_UPLOAD_BYTES
MAX_GENERATED_VOICE_BYTES = 25 * 1024 * 1024
MAX_BODY = 200_000
# The profile page carries the optional identity reference image as one base64 data URI.
PETER_PAGE_BODY_LIMIT = MAX_ATTACHMENT_BYTES * 2
# JSON can escape each control byte as six ASCII bytes. Content limits still apply after parsing.
MEMORY_EDIT_BODY_LIMIT = 6 * MERGED_MEMORY_LIMIT_BYTES + 12 * (TITLE_LIMIT + WHY_LIMIT) + 1024

SECURITY_HEADERS = {
    'Cache-Control': 'no-store',
    'X-Content-Type-Options': 'nosniff',
    'Referrer-Policy': 'no-referrer',
}


def http_response(code, body, ctype='application/json; charset=utf-8', extra_headers=None):
    data = body if isinstance(body, bytes) else json.dumps(body, ensure_ascii=False).encode('utf-8')
    headers = {'Content-Type': ctype, **SECURITY_HEADERS}
    if extra_headers:
        headers.update(extra_headers)
    return Response(data, status_code=code, headers=headers)
