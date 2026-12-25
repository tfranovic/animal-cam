"""Short-lived video hosting on Cloudflare R2, using signed S3 URLs."""

import datetime as dt
import hashlib
import hmac
from urllib.parse import quote, urlsplit

import aiohttp
from yarl import URL

LINK_SECONDS = 3600


def presign(method, endpoint, bucket, key, access_key, secret, expires=LINK_SECONDS, now=None):
    """AWS Signature V4 query signing, as R2 expects it."""
    now = now or dt.datetime.now(dt.timezone.utc)
    stamp, day = now.strftime("%Y%m%dT%H%M%SZ"), now.strftime("%Y%m%d")
    scope = f"{day}/auto/s3/aws4_request"
    host = urlsplit(endpoint).netloc
    path = quote(f"/{bucket}/{key}", safe="/-_.~")
    query = "&".join(f"{k}={quote(v, safe='-_.~')}" for k, v in sorted({
        "X-Amz-Algorithm": "AWS4-HMAC-SHA256",
        "X-Amz-Credential": f"{access_key}/{scope}",
        "X-Amz-Date": stamp,
        "X-Amz-Expires": str(expires),
        "X-Amz-SignedHeaders": "host",
    }.items()))
    request = f"{method}\n{path}\n{query}\nhost:{host}\n\nhost\nUNSIGNED-PAYLOAD"
    to_sign = f"AWS4-HMAC-SHA256\n{stamp}\n{scope}\n{hashlib.sha256(request.encode()).hexdigest()}"
    signing_key = f"AWS4{secret}".encode()
    for part in (day, "auto", "s3", "aws4_request"):
        signing_key = hmac.new(signing_key, part.encode(), hashlib.sha256).digest()
    signature = hmac.new(signing_key, to_sign.encode(), hashlib.sha256).hexdigest()
    return f"{urlsplit(endpoint).scheme}://{host}{path}?{query}&X-Amz-Signature={signature}"


class R2:
    def __init__(self, http, endpoint, bucket, access_key, secret):
        parts = urlsplit(endpoint)  # the dashboard's URL may end with the bucket name
        self.http = http
        self.args = (f"{parts.scheme}://{parts.netloc}", bucket)
        self.keys = (access_key, secret)

    def _url(self, method, key):
        return presign(method, *self.args, key, *self.keys)

    async def _send(self, method, key, data=None):
        async with self.http.request(
            method, URL(self._url(method, key), encoded=True), data=data,
            timeout=aiohttp.ClientTimeout(total=300),
        ) as response:
            if response.status >= 300:
                raise RuntimeError(f"Cloudflare R2 refused the {method} ({response.status}). "
                                   "Check the R2 settings.")

    async def upload(self, path, key):
        """Upload a file and return a temporary link to it."""
        await self._send("PUT", key, path.read_bytes())
        return self._url("GET", key)

    async def delete(self, key):
        await self._send("DELETE", key)
