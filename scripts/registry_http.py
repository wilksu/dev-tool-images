"""Bounded ACR manifest operations; reuse auth and never transfer filesystem blobs."""
from __future__ import annotations

import base64
import json
import random
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request


ACCEPT = ", ".join(("application/vnd.oci.image.index.v1+json", "application/vnd.oci.image.manifest.v1+json",
                    "application/vnd.docker.distribution.manifest.list.v2+json",
                    "application/vnd.docker.distribution.manifest.v2+json"))


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise RuntimeError("refusing registry credential redirect")


class RegistryHTTPError(RuntimeError):
    def __init__(self, status, body):
        self.status = status
        try:
            errors = json.loads(body).get("errors", [])
            self.codes = {error.get("code") for error in errors}
            detail = "; ".join(str(error.get("message", error.get("code", ""))) for error in errors)
        except (ValueError, TypeError, AttributeError):
            self.codes, detail = set(), "invalid registry error response"
        super().__init__(f"registry HTTP {status}: {detail[:2048]}")


class RegistryHTTP:
    def __init__(self, secrets, *, read_only=False):
        self.host = secrets["ACR_REGISTRY"]
        self.hostname = urllib.parse.urlsplit("https://" + self.host).hostname
        self.repository = secrets["ACR_NAMESPACE"] + "/mirror"
        self.username, self.password = secrets["ACR_USERNAME"], secrets["ACR_PASSWORD"]
        self.scope = "repository:" + self.repository + (":pull" if read_only else ":pull,push")
        self.read_only = read_only
        self.opener = urllib.request.build_opener(NoRedirect())
        self.token, self.expires = "", 0
        self.auth_lock = threading.Lock()

    def open(self, request):
        for attempt in range(4):
            try:
                with self.opener.open(request, timeout=45) as response:
                    body = response.read(8 * 1024 * 1024 + 1)
                    if len(body) > 8 * 1024 * 1024:
                        raise RuntimeError("oversized registry metadata response")
                    return body, response.headers
            except urllib.error.HTTPError as error:
                if error.code not in {429, 500, 502, 503, 504} or attempt == 3:
                    raise
                error.close()
            except (urllib.error.URLError, TimeoutError):
                if attempt == 3:
                    raise RuntimeError("registry metadata request failed after 4 attempts") from None
            time.sleep(5 * 2 ** attempt + random.uniform(0, 2))
        raise RuntimeError("registry metadata retry budget exhausted")

    def authenticate(self):
        with self.auth_lock:
            if self.token and time.monotonic() < self.expires:
                return self.token
            try:
                self.open(urllib.request.Request("https://" + self.host + "/v2/"))
            except urllib.error.HTTPError as error:
                if error.code != 401:
                    raise RuntimeError(f"registry authentication probe failed (HTTP {error.code})") from None
                challenge = error.headers.get("WWW-Authenticate", "")
                error.close()
            else:
                raise RuntimeError("expected an authenticated private registry")
            if not challenge.lower().startswith("bearer "):
                raise RuntimeError("unsupported registry authentication challenge")
            values = dict(re.findall(r'(\w+)="([^"\r\n]*)"', challenge))
            realm = urllib.parse.urlsplit(values.get("realm", ""))
            allowed = {self.hostname}
            if self.hostname.endswith(".aliyuncs.com"):
                for label in self.hostname.split("."):
                    if re.fullmatch(r"(?:cn|ap|us|eu|me|sa|na|af)-[a-z0-9-]+", label):
                        allowed.add(f"dockerauth-{label}.aliyuncs.com")
            if (realm.scheme != "https" or realm.hostname not in allowed or realm.port not in {None, 443}
                    or realm.username or realm.password or realm.fragment or not values.get("service")):
                raise RuntimeError("untrusted registry token endpoint")
            query = urllib.parse.parse_qsl(realm.query) + [("service", values["service"]), ("scope", self.scope)]
            url = urllib.parse.urlunsplit(realm._replace(query=urllib.parse.urlencode(query)))
            basic = base64.b64encode((self.username + ":" + self.password).encode()).decode()
            try:
                raw, _ = self.open(urllib.request.Request(url, headers={"Authorization": "Basic " + basic}))
            except urllib.error.HTTPError as error:
                raise RuntimeError(f"registry token request failed (HTTP {error.code})") from None
            value = json.loads(raw)
            token = value.get("token") or value.get("access_token")
            if not isinstance(token, str) or not token or any(c in token for c in "\r\n"):
                raise RuntimeError("invalid registry token response")
            self.token = token
            expiry = value.get("expires_in", 60)
            if not isinstance(expiry, (int, float)):
                raise RuntimeError("invalid registry token expiry")
            self.expires = time.monotonic() + max(1, expiry - 30)
            return token

    def request(self, method, reference, raw=None):
        if self.read_only and method != "GET":
            raise ValueError("read-only registry client cannot publish manifests")
        prefix = self.host + "/" + self.repository + ":"
        if not reference.startswith(prefix) or not re.fullmatch(r"sha256-[0-9a-f]{64}", reference[len(prefix):]):
            raise ValueError("manifest API is restricted to mirror content tags")
        url = "https://" + self.host + "/v2/" + self.repository + "/manifests/" + reference[len(prefix):]
        for attempt in range(2):
            token = self.authenticate()
            headers = {"Accept": ACCEPT, "Authorization": "Bearer " + token}
            if raw is not None:
                headers["Content-Type"] = json.loads(raw)["mediaType"]
            try:
                return self.open(urllib.request.Request(url, data=raw, method=method, headers=headers))[0]
            except urllib.error.HTTPError as error:
                if error.code == 401 and attempt == 0:
                    with self.auth_lock:
                        if self.token == token:
                            self.token = ""
                    error.close()
                    continue
                body = error.read(8192)
                error.close()
                failure = RegistryHTTPError(error.code, body)
                if method == "GET" and error.code == 404 and failure.codes & {"MANIFEST_UNKNOWN", "NAME_UNKNOWN"}:
                    return None
                raise failure from None
        raise RuntimeError("registry authorization retry exhausted")

    def inspect(self, reference):
        return self.request("GET", reference)

    def tag(self, raw, reference):
        self.request("PUT", reference, raw)
