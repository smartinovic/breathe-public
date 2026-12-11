"""Fetch device tokens from the Xiaomi cloud.

The token is the per-device AES key for the LAN protocol. Both purifiers here
hide it from the discovery handshake (one answers all-zeros, the other all-ff),
so it has to come from the account that paired them -- once. After that the
daemon never talks to Xiaomi again.

Why this is not just `micloud`: Xiaomi's login now interposes a captcha and an
email second factor, and micloud 0.6 implements neither -- it reports a flat
"Access denied" that looks exactly like a wrong password. The flow below is the
current one, and it is *resumable*: when Xiaomi asks for a captcha or a mailed
code, the session is persisted and the command exits, so the answer can be
supplied by a second invocation rather than requiring a live terminal.

The plaintext password is never written to disk. The persisted session holds
the cookie jar, the login context and the MD5 password hash -- which is exactly
what the wire protocol sends anyway -- at mode 0600, and is deleted as soon as
tokens are retrieved or the flow is restarted.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import pickle
import random
import re
import time
import dataclasses
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import requests

from .config import STATE_DIR

# Xiaomi runs regional clouds; a device exists only in the one it was paired
# against. A Serbian account is nearly always on the German server.
REGIONS = ["de", "sg", "ru", "us", "i2", "cn", "tw", "kr"]

SESSION_FILE = STATE_DIR / "xiaomi-login.pickle"
CAPTCHA_FILE = STATE_DIR / "captcha.jpg"


class LoginError(RuntimeError):
    pass


class CaptchaRequired(LoginError):
    def __init__(self, image_path: Path, rejected: bool = False):
        super().__init__(
            ("captcha rejected; a new one was issued -- image saved to "
             if rejected else "captcha required -- image saved to ") + str(image_path))
        self.image_path = image_path
        self.rejected = rejected


class TwoFactorRequired(LoginError):
    def __init__(self, where: str = "email"):
        super().__init__(f"a verification code was sent to your {where}")
        self.where = where


class _RC4:
    """Stateful RC4. Xiaomi uses the drop-1024 variant, so the keystream has to
    advance across two calls -- a one-shot function will not do."""

    def __init__(self, key: bytes):
        s = list(range(256))
        j = 0
        for i in range(256):
            j = (j + s[i] + key[i % len(key)]) & 0xFF
            s[i], s[j] = s[j], s[i]
        self.s, self.i, self.j = s, 0, 0

    def crypt(self, data: bytes) -> bytes:
        s, i, j = self.s, self.i, self.j
        out = bytearray()
        for ch in data:
            i = (i + 1) & 0xFF
            j = (j + s[i]) & 0xFF
            s[i], s[j] = s[j], s[i]
            out.append(ch ^ s[(s[i] + s[j]) & 0xFF])
        self.i, self.j = i, j
        return bytes(out)


def _encrypt_rc4(password: str, payload: str) -> str:
    cipher = _RC4(base64.b64decode(password))
    cipher.crypt(bytes(1024))
    return base64.b64encode(cipher.crypt(payload.encode())).decode()


def _decrypt_rc4(password: str, payload: str) -> bytes:
    cipher = _RC4(base64.b64decode(password))
    cipher.crypt(bytes(1024))
    return cipher.crypt(base64.b64decode(payload))


@dataclass
class XiaomiCloud:
    username: str = ""
    agent: str = ""
    device_id: str = ""
    sign: str | None = None
    ssecurity: str | None = None
    user_id: str | None = None
    service_token: str | None = None
    location: str | None = None
    context: str | None = None
    password_hash: str | None = None
    cookies: object = None

    def __post_init__(self) -> None:
        if not self.agent:
            tail = "".join(chr(random.randint(65, 69)) for _ in range(13))
            head = "".join(chr(random.randint(97, 122)) for _ in range(18))
            self.agent = f"{head}-{tail} APP/com.xiaomi.mihome APPV/10.5.201"
        if not self.device_id:
            self.device_id = "".join(chr(random.randint(97, 122)) for _ in range(6))
        self.session = requests.Session()
        if self.cookies is not None:
            # Restore the jar wholesale. Flattening it to a name->value dict
            # loses each cookie's domain, and Xiaomi's captcha key `ick` is
            # then silently not sent back with the solution.
            self.session.cookies = self.cookies
        else:
            for domain in ("mi.com", "xiaomi.com"):
                self.session.cookies.set("sdkVersion", "accountsdk-18.8.15", domain=domain)
                self.session.cookies.set("deviceId", self.device_id, domain=domain)

    # -- persistence ------------------------------------------------------
    def save(self) -> None:
        SESSION_FILE.parent.mkdir(parents=True, exist_ok=True)
        self.cookies = self.session.cookies
        blob = {k: v for k, v in self.__dict__.items() if k != "session"}
        # Created 0600 so the session cookies are never readable by others,
        # not even between the write and a later chmod. The chmod still
        # covers a file left by an older version with wider permissions.
        fd = os.open(SESSION_FILE, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "wb") as fh:
            fh.write(pickle.dumps(blob))
        SESSION_FILE.chmod(0o600)

    @classmethod
    def restore(cls) -> "XiaomiCloud":
        if not SESSION_FILE.exists():
            raise LoginError("no login in progress -- run `breathe tokens` first")
        blob = pickle.loads(SESSION_FILE.read_bytes())
        allowed = {f.name for f in dataclasses.fields(cls)}
        return cls(**{k: v for k, v in blob.items() if k in allowed})

    @staticmethod
    def clear() -> None:
        SESSION_FILE.unlink(missing_ok=True)
        CAPTCHA_FILE.unlink(missing_ok=True)

    # -- login ------------------------------------------------------------
    @property
    def _headers(self) -> dict:
        return {"User-Agent": self.agent,
                "Content-Type": "application/x-www-form-urlencoded"}

    @staticmethod
    def _json(text: str) -> dict:
        return json.loads(text.replace("&&&START&&&", ""))

    @classmethod
    def resume_or_new(cls, username: str) -> tuple["XiaomiCloud", bool]:
        """Reuse a stored password hash if one is around for this account.

        Captcha and 2FA failures are routine, and making every retry re-read
        the password is how you end up sending a clipboard's worth of something
        else as the password. The hash is all the wire protocol needs.
        """
        try:
            prior = cls.restore()
        except LoginError:
            return cls(), False
        if username and prior.username and prior.username != username:
            return cls(), False
        if prior.authenticated:
            # Fully logged in already: hand back the session itself, cookies and
            # all. Rebuilding a bare object here would throw away ssecurity and
            # the service token and force another captcha for nothing.
            return prior, True
        if prior.password_hash:
            return cls(username=prior.username,
                       password_hash=prior.password_hash), True
        return cls(), False

    def restart(self) -> None:
        """Begin a new login using the hash we already hold."""
        if not self.password_hash:
            raise LoginError("no stored password hash")
        resp = self.session.get(
            "https://account.xiaomi.com/pass/serviceLogin?sid=xiaomiio&_json=true",
            headers=self._headers, cookies={"userId": self.username})
        body = self._json(resp.text)
        if "_sign" in body:
            self.sign = body["_sign"]
        elif "ssecurity" in body:
            self._absorb(body)
            return self._finish()
        else:
            raise LoginError(f"unexpected reply to serviceLogin: {body}")
        self._auth2()

    def login(self, username: str, password: str) -> None:
        self.username = username
        # Hashed once, here. Everything downstream -- including a captcha or
        # 2FA resume in a later process -- uses this and never asks for the
        # password again. Re-reading it per step invites a clipboard that has
        # moved on between invocations.
        self.password_hash = hashlib.md5(password.encode()).hexdigest().upper()
        resp = self.session.get(
            "https://account.xiaomi.com/pass/serviceLogin?sid=xiaomiio&_json=true",
            headers=self._headers, cookies={"userId": username})
        body = self._json(resp.text)
        if "_sign" in body:
            self.sign = body["_sign"]
        elif "ssecurity" in body:
            self._absorb(body)
            return self._finish()
        else:
            raise LoginError(f"unexpected reply to serviceLogin: {body}")

        self._auth2()

    def _auth2(self, captcha: str | None = None) -> None:
        if not self.password_hash:
            raise LoginError("no password on this session -- start over with "
                             "`breathe tokens`")
        fields = {
            "sid": "xiaomiio",
            "hash": self.password_hash,
            "callback": "https://sts.api.io.mi.com/sts",
            "qs": "%3Fsid%3Dxiaomiio%26_json%3Dtrue",
            "user": self.username,
            "_sign": self.sign,
            "_json": "true",
        }
        if captcha:
            fields["captCode"] = captcha
        resp = self.session.post("https://account.xiaomi.com/pass/serviceLoginAuth2",
                                 headers=self._headers, params=fields,
                                 allow_redirects=False)
        body = self._json(resp.text)

        # 87001 means "captcha required". It is only a *rejection* when we had
        # already supplied one -- on a first attempt it arrives together with a
        # captchaUrl and simply means Xiaomi wants the image solved. Either way,
        # if a fresh captchaUrl came back we serve that image and let the caller
        # try again: the session still holds the password hash, so a wrong guess
        # costs one re-read and nothing else.
        if body.get("captchaUrl"):
            url = body["captchaUrl"]
            if url.startswith("/"):
                url = "https://account.xiaomi.com" + url
            image = self.session.get(url)
            CAPTCHA_FILE.parent.mkdir(parents=True, exist_ok=True)
            CAPTCHA_FILE.write_bytes(image.content)
            self.save()
            raise CaptchaRequired(CAPTCHA_FILE, rejected=bool(captcha))

        if "ssecurity" in body and len(str(body["ssecurity"])) > 4:
            self._absorb(body)
            return self._finish()

        if body.get("notificationUrl"):
            self._start_2fa(body["notificationUrl"])
            self.save()
            raise TwoFactorRequired()

        if body.get("code") == 87001:
            raise LoginError(
                "Xiaomi demands a captcha but returned no image URL. "
                f"Reply was: {body}")
        raise LoginError(f"login rejected: {body}")

    def _absorb(self, body: dict) -> None:
        self.ssecurity = body["ssecurity"]
        self.user_id = body.get("userId")
        self.location = body.get("location")

    def _finish(self) -> None:
        if self.location and not self.service_token:
            resp = self.session.get(self.location, headers=self._headers)
            self.service_token = resp.cookies.get("serviceToken")
        if not self.service_token:
            raise LoginError("logged in but got no serviceToken")

    # -- second factor ----------------------------------------------------
    def _start_2fa(self, notification_url: str) -> None:
        self.session.get(notification_url, headers=self._headers)
        self.context = parse_qs(urlparse(notification_url).query)["context"][0]
        self.session.get("https://account.xiaomi.com/identity/list",
                         params={"sid": "xiaomiio", "context": self.context,
                                 "_locale": "en_US"}, headers=self._headers)
        self.session.post(
            "https://account.xiaomi.com/identity/auth/sendEmailTicket",
            params={"_dc": str(int(time.time() * 1000)), "sid": "xiaomiio",
                    "context": self.context, "mask": "0", "_locale": "en_US"},
            data={"retry": "0", "icode": "", "_json": "true",
                  "ick": self.session.cookies.get("ick", "")},
            headers=self._headers)

    def submit_2fa(self, code: str) -> None:
        """Complete the email second factor.

        The interesting part is that `ssecurity` does not come back in any JSON
        body -- it arrives in an `extension-pragma` response header on the
        serviceLoginAuth2/end hop, which is only visible if redirects are *not*
        followed. Chasing the redirect chain to its end loses it and leaves you
        holding a page that just says "ok".
        """
        resp = self.session.post(
            "https://account.xiaomi.com/identity/auth/verifyEmail",
            params={"_flag": "8", "_json": "true", "sid": "xiaomiio",
                    "context": self.context, "mask": "0", "_locale": "en_US"},
            data={"_flag": "8", "ticket": code, "trust": "true", "_json": "true",
                  "ick": self.session.cookies.get("ick", "")},
            headers=self._headers)
        if resp.status_code != 200:
            raise LoginError(f"verifyEmail returned HTTP {resp.status_code}")

        finish = None
        try:
            finish = self._json(resp.text).get("location")
        except Exception:
            match = re.search(
                r"https://account\.xiaomi\.com/identity/result/check\?[^\"']+", resp.text)
            finish = match.group(0) if match else None
        if not finish:
            probe = self.session.get(
                "https://account.xiaomi.com/identity/result/check",
                params={"sid": "xiaomiio", "context": self.context, "_locale": "en_US"},
                headers=self._headers, allow_redirects=False)
            finish = probe.headers.get("Location")
        if not finish:
            raise LoginError("verification code rejected")

        # Hop 1: result/check -> the Auth2/end URL, read from the Location header.
        if "identity/result/check" in finish:
            hop = self.session.get(finish, headers=self._headers, allow_redirects=False)
            end_url = hop.headers.get("Location")
        else:
            end_url = finish
        if not end_url:
            raise LoginError("could not find the Auth2/end URL after verification")

        # Hop 2: Auth2/end carries ssecurity in a header. It sometimes serves an
        # interstitial "Tips" page on the first call and the real thing on the
        # second.
        end = self.session.get(end_url, headers=self._headers, allow_redirects=False)
        if end.status_code == 200 and "Xiaomi Account - Tips" in end.text:
            end = self.session.get(end_url, headers=self._headers, allow_redirects=False)

        pragma = end.headers.get("extension-pragma")
        if pragma:
            try:
                self.ssecurity = json.loads(pragma).get("ssecurity") or self.ssecurity
            except Exception:
                pass
        if not self.ssecurity:
            raise LoginError("Auth2/end did not carry ssecurity; start over with "
                             "`breathe tokens`")

        # Hop 3: the STS redirect is what actually mints the serviceToken cookie.
        sts = end.headers.get("Location")
        if not sts and end.text:
            idx = end.text.find("https://sts.api.io.mi.com/sts")
            if idx != -1:
                stop = end.text.find('"', idx)
                sts = end.text[idx:stop if stop != -1 else idx + 300]
        if not sts:
            raise LoginError("Auth2/end gave no STS redirect")

        final = self.session.get(sts, headers=self._headers, allow_redirects=True)
        if final.status_code != 200:
            raise LoginError(f"STS hop failed: HTTP {final.status_code}")

        self.service_token = self.session.cookies.get(
            "serviceToken", domain=".sts.api.io.mi.com")
        if not self.service_token:
            raise LoginError("completed 2FA but no serviceToken was issued")

        # Mi Cloud expects the token on its own domains, not just the STS one.
        for domain in (".api.io.mi.com", ".io.mi.com", ".mi.com"):
            self.session.cookies.set("serviceToken", self.service_token, domain=domain)
            self.session.cookies.set("yetAnotherServiceToken", self.service_token,
                                     domain=domain)

        self.user_id = (self.user_id
                        or self.session.cookies.get("userId", domain=".xiaomi.com")
                        or self.session.cookies.get("userId", domain=".sts.api.io.mi.com"))

    def submit_captcha(self, code: str) -> None:
        self._auth2(captcha=code)

    # -- API --------------------------------------------------------------
    def _signed_nonce(self, nonce: str) -> str:
        digest = hashlib.sha256(
            base64.b64decode(self.ssecurity) + base64.b64decode(nonce)).digest()
        return base64.b64encode(digest).decode()

    @staticmethod
    def _enc_signature(url: str, method: str, signed_nonce: str, params: dict) -> str:
        parts = [method.upper(), url.split("com")[1].replace("/app/", "/")]
        parts += [f"{k}={v}" for k, v in params.items()]
        parts.append(signed_nonce)
        return base64.b64encode(
            hashlib.sha1("&".join(parts).encode()).digest()).decode()

    def _call(self, region: str, path: str, data: str) -> dict | None:
        base = "https://" + ("" if region == "cn" else region + ".") + "api.io.mi.com/app"
        url = base + path
        nonce_bytes = os.urandom(8) + int(time.time() * 1000 // 60000).to_bytes(4, "big")
        nonce = base64.b64encode(nonce_bytes).decode()
        signed = self._signed_nonce(nonce)

        params = {"data": data}
        params["rc4_hash__"] = self._enc_signature(url, "POST", signed, params)
        for key in list(params):
            params[key] = _encrypt_rc4(signed, params[key])
        params.update({"signature": self._enc_signature(url, "POST", signed, params),
                       "ssecurity": self.ssecurity, "_nonce": nonce})

        try:
            resp = self.session.post(
                url, params=params, timeout=15,
                headers={"Accept-Encoding": "identity", "User-Agent": self.agent,
                         "Content-Type": "application/x-www-form-urlencoded",
                         "x-xiaomi-protocal-flag-cli": "PROTOCAL-HTTP2",
                         "MIOT-ENCRYPT-ALGORITHM": "ENCRYPT-RC4"},
                cookies={"userId": str(self.user_id),
                         "yetAnotherServiceToken": str(self.service_token),
                         "serviceToken": str(self.service_token),
                         "locale": "en_GB", "timezone": "GMT+02:00",
                         "is_daylight": "1", "dst_offset": "3600000",
                         "channel": "MI_APP_STORE"})
        except requests.RequestException:
            # Not every regional endpoint resolves -- several of them do not
            # exist at all. A region the account never used is a skip, not a
            # failure of the whole listing.
            return None
        if resp.status_code != 200:
            return None
        try:
            return json.loads(_decrypt_rc4(self._signed_nonce(params["_nonce"]), resp.text))
        except Exception:
            return None

    @property
    def authenticated(self) -> bool:
        return bool(self.ssecurity and self.service_token)

    def devices(self, regions: list[str] | None = None) -> list[dict]:
        found: list[dict] = []
        seen: set[str] = set()
        for region in regions or REGIONS:
            homes = self._call(region, "/v2/homeroom/gethome",
                               '{"fg": true, "fetch_share": true, '
                               '"fetch_share_dev": true, "limit": 300, "app_ver": 7}')
            # A region the account has never used answers 200 with result: null,
            # so "result in body" is not enough -- it has to be a dict.
            homes_result = (homes or {}).get("result") or {}
            for home in homes_result.get("homelist") or []:
                listing = self._call(
                    region, "/v2/home/home_device_list",
                    '{"home_owner": ' + str(home.get("uid", self.user_id)) +
                    ',"home_id": ' + str(home["id"]) +
                    ',  "limit": 200,  "get_split_device": true, '
                    '"support_smart_home": true}')
                listing_result = (listing or {}).get("result") or {}
                for dev in listing_result.get("device_info") or []:
                    did = str(dev.get("did"))
                    if did in seen:
                        continue
                    seen.add(did)
                    found.append({
                        "name": dev.get("name", ""),
                        "model": dev.get("model", ""),
                        "ip": dev.get("localip", ""),
                        "mac": dev.get("mac", ""),
                        "token": dev.get("token", ""),
                        "did": did,
                        "region": region,
                    })
        return found
