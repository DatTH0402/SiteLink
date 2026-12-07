"""
ldap_auth.py
------------
LDAP / Active Directory authentication for SiteLink.

Same approach as the reference Node.js implementation:
  * user types "jdoe"        -> bind as "jdoe@<LDAP_DEFAULT_DOMAIN>"   (UPN simple bind)
  * user types "jdoe@x.y"    -> bind exactly as typed
  * user types "CORP\\jdoe"  -> bind exactly as typed
  * bind OK  ==  password OK.  No service account is required.
  * AD sub-error codes found in the bind error text (52e, 775, 773, 533, 701 ...)
    are translated into friendly messages.

After a successful bind the user is mapped to a row of the local `users` table
(auth_provider = 'ldap').  The route then issues SiteLink's own JWT, exactly like
the local and SSO flows do.
"""
from __future__ import annotations

import logging
import math
import re
import ssl
import threading
import time
from dataclasses import dataclass

from ldap3 import NONE, SIMPLE, SUBTREE, Connection, Server, Tls
from ldap3.core.exceptions import LDAPException
from ldap3.utils.conv import escape_filter_chars
from sqlalchemy import func
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core.config import settings
from app.models.user import User, UserAuthProvider, UserRole

log = logging.getLogger("sitelink.ldap")

_CTRL_CHARS = re.compile(r"[\x00-\x1f\x7f]")
_AD_SUBERROR = re.compile(r"data\s+([0-9a-f]{3})", re.I)

# AD "data XXX" sub-errors -> (message, counts as a bad password?)
_AD_MESSAGES = {
    "525": ("Sai tài khoản hoặc mật khẩu", True),
    "52e": ("Sai tài khoản hoặc mật khẩu", True),
    "530": ("Tài khoản không được phép đăng nhập vào thời điểm này", False),
    "531": ("Tài khoản không được phép đăng nhập từ máy trạm này", False),
    "532": ("Mật khẩu đã hết hạn, vui lòng đổi mật khẩu", False),
    "533": ("Tài khoản đã bị vô hiệu hoá", False),
    "701": ("Tài khoản đã hết hạn", False),
    "773": ("Tài khoản cần đổi mật khẩu trước khi đăng nhập", False),
    "775": ("Tài khoản bị khoá do nhập sai nhiều lần", False),
}


class LdapAuthError(Exception):
    def __init__(self, message: str, status_code: int = 401,
                 bad_credentials: bool = False, retry_after: int = 0):
        super().__init__(message)
        self.message = message
        self.status_code = status_code
        self.bad_credentials = bad_credentials   # True = real wrong password (counted by the throttle)
        self.retry_after = retry_after


@dataclass
class LdapIdentity:
    username: str     # key used in the local users table (lower-case)
    bind_user: str    # what was used for the bind (UPN / DOMAIN\user)
    full_name: str
    email: str


# ---------------------------------------------------------------------------
# brute-force protection
# AD locks an account after a few bad passwords (error 775).  Without a limit,
# anyone able to reach /auth/ldap/login could lock every employee out on purpose.
# NOTE: the counters are in memory, i.e. per gunicorn worker.
# ---------------------------------------------------------------------------
class _FailureThrottle:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._hits: dict[str, list[float]] = {}

    def retry_after(self, key: str, limit: int, window: int) -> int:
        now = time.monotonic()
        with self._lock:
            hits = [t for t in self._hits.get(key, []) if now - t < window]
            if hits:
                self._hits[key] = hits
            else:
                self._hits.pop(key, None)
            if len(hits) >= limit:
                return max(1, int(window - (now - hits[0])) + 1)
        return 0

    def add(self, key: str, window: int) -> None:
        now = time.monotonic()
        with self._lock:
            self._hits.setdefault(key, []).append(now)
            if len(self._hits) > 10000:          # keep memory bounded
                for k in [k for k, v in self._hits.items() if not v or now - v[-1] >= window]:
                    self._hits.pop(k, None)

    def clear(self, key: str) -> None:
        with self._lock:
            self._hits.pop(key, None)


_throttle = _FailureThrottle()


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------
def _parse_login(login_raw, password_raw) -> tuple[str, str, str]:
    """-> (username, bind_user, password)"""
    login = str(login_raw or "").strip()
    password = str(password_raw or "")
    if (not login or not password or len(login) > 100 or len(password) > 256
            or _CTRL_CHARS.search(login)):
        raise LdapAuthError("Vui lòng nhập tài khoản và mật khẩu", 400)

    domain = settings.LDAP_DEFAULT_DOMAIN.strip().lower()
    if "@" in login:
        local, _, dom = login.rpartition("@")
        # same domain -> short name; foreign UPN suffix -> keep the full UPN so that
        # "jdoe@other.com" can never be mapped onto the local account "jdoe"
        username = local.lower() if dom.lower() == domain else login.lower()
        bind_user = login
    elif "\\" in login:
        username = login.split("\\", 1)[1].lower()
        bind_user = login
    else:
        username = login.lower()
        bind_user = f"{login}@{domain}"

    if not username:
        raise LdapAuthError("Vui lòng nhập tài khoản và mật khẩu", 400)
    return username, bind_user, password


def _make_server() -> Server:
    is_ldaps = settings.LDAP_URL.strip().lower().startswith("ldaps://")
    tls = None
    if is_ldaps or settings.LDAP_START_TLS:
        tls = Tls(validate=ssl.CERT_REQUIRED if settings.LDAP_TLS_VERIFY else ssl.CERT_NONE)
    return Server(
        settings.LDAP_URL.strip(),
        get_info=NONE,                          # no schema download: faster, fewer permissions needed
        connect_timeout=settings.LDAP_TIMEOUT,
        tls=tls,
    )


def _classify_bind_failure(result: dict) -> LdapAuthError:
    msg = str(result.get("message") or "")
    desc = str(result.get("description") or "")
    code = result.get("result")

    m = _AD_SUBERROR.search(msg)
    sub = m.group(1).lower() if m else ""
    if sub in _AD_MESSAGES:
        text, counted = _AD_MESSAGES[sub]
        return LdapAuthError(text, 401, bad_credentials=counted)

    if code == 49 or "invalidcredentials" in desc.lower().replace(" ", ""):
        return LdapAuthError("Sai tài khoản hoặc mật khẩu", 401, bad_credentials=True)

    log.error("[LDAP] unexpected bind failure: result=%s description=%s message=%s", code, desc, msg)
    return LdapAuthError("Không kết nối được máy chủ xác thực LDAP", 503)


def _first(value) -> str:
    if isinstance(value, (list, tuple)):
        value = value[0] if value else ""
    if isinstance(value, bytes):
        value = value.decode("utf-8", "ignore")
    return str(value or "").strip()


def _fetch_profile(conn: Connection, username: str, bind_user: str) -> dict:
    """displayName / mail of the freshly authenticated user.  Never fatal."""
    if not settings.LDAP_FETCH_PROFILE:
        return {}
    try:
        base = settings.LDAP_BASE_DN.strip() or ",".join(
            f"DC={p}" for p in settings.LDAP_DEFAULT_DOMAIN.split(".") if p
        )
        flt = (
            "(&(objectClass=user)(|"
            f"(sAMAccountName={escape_filter_chars(username)})"
            f"(userPrincipalName={escape_filter_chars(bind_user)})))"
        )
        ok = conn.search(
            base, flt, search_scope=SUBTREE,
            attributes=["displayName", "cn", "mail"],
            size_limit=2, time_limit=settings.LDAP_TIMEOUT,
        )
        if not ok or not conn.response:
            return {}
        entries = [e for e in conn.response if e.get("type") == "searchResEntry"]
        if len(entries) != 1:
            return {}
        attrs = entries[0].get("attributes") or {}
        return {
            "name": _first(attrs.get("displayName")) or _first(attrs.get("cn")),
            "mail": _first(attrs.get("mail")),
        }
    except Exception as exc:                     # profile is a nice-to-have only
        log.warning("[LDAP] profile lookup skipped: %s: %s", type(exc).__name__, exc)
        return {}


def _bind(username: str, bind_user: str, password: str) -> LdapIdentity:
    conn = Connection(
        _make_server(),
        user=bind_user,
        password=password,
        authentication=SIMPLE,
        auto_bind=False,
        raise_exceptions=False,
        read_only=True,
        auto_referrals=False,
        receive_timeout=settings.LDAP_TIMEOUT,
    )
    try:
        if settings.LDAP_START_TLS and not settings.LDAP_URL.strip().lower().startswith("ldaps://"):
            conn.open()
            if not conn.start_tls():
                log.error("[LDAP] StartTLS failed: %s", conn.result)
                raise LdapAuthError("Không thiết lập được kết nối an toàn (StartTLS) tới máy chủ LDAP", 503)

        if not conn.bind():
            raise _classify_bind_failure(conn.result or {})

        log.info("[LDAP] bind OK: %s", bind_user)
        profile = _fetch_profile(conn, username, bind_user)
        return LdapIdentity(
            username=username,
            bind_user=bind_user,
            full_name=profile.get("name") or username,
            email=profile.get("mail") or "",
        )
    except LdapAuthError:
        raise
    except (LDAPException, OSError) as exc:
        log.error("[LDAP] cannot talk to %s: %s: %s", settings.LDAP_URL, type(exc).__name__, exc)
        raise LdapAuthError("Không kết nối được máy chủ xác thực LDAP", 503)
    finally:
        try:
            conn.unbind()
        except Exception:
            pass


# ---------------------------------------------------------------------------
# public API
# ---------------------------------------------------------------------------
def ldap_authenticate(login: str, password: str, client_ip: str = "") -> LdapIdentity:
    """Validate the credentials against LDAP.  Raises LdapAuthError."""
    username, bind_user, password = _parse_login(login, password)

    limit = settings.LDAP_MAX_FAILS
    window = settings.LDAP_FAIL_WINDOW_SEC
    ukey = f"u:{bind_user.lower()}"
    ikey = f"ip:{client_ip or '-'}"

    if limit > 0:
        wait = max(
            _throttle.retry_after(ukey, limit, window),
            _throttle.retry_after(ikey, limit * 5, window),
        )
        if wait:
            raise LdapAuthError(
                f"Nhập sai quá nhiều lần, vui lòng thử lại sau {math.ceil(wait / 60)} phút",
                429, retry_after=wait,
            )

    try:
        identity = _bind(username, bind_user, password)
    except LdapAuthError as exc:
        if exc.bad_credentials and limit > 0:
            _throttle.add(ukey, window)
            _throttle.add(ikey, window)
            log.warning("[LDAP] bad credentials for %s from %s", bind_user, client_ip or "-")
        raise

    _throttle.clear(ukey)
    return identity


def _find_user(db: Session, username: str) -> User | None:
    return db.query(User).filter(func.lower(User.username) == username.lower()).first()


def _pick_email(db: Session, ident: LdapIdentity) -> str:
    """users.email is NOT NULL + UNIQUE: choose the first candidate nobody uses yet."""
    candidates = [
        ident.email,
        ident.bind_user if "@" in ident.bind_user else f"{ident.username}@{settings.LDAP_DEFAULT_DOMAIN}",
        f"{ident.username}@ldap.local",
    ]
    for cand in candidates:
        cand = (cand or "").strip()
        if not cand:
            continue
        if not db.query(User.id).filter(func.lower(User.email) == cand.lower()).first():
            return cand
    return candidates[-1]


def get_or_create_ldap_user(db: Session, ident: LdapIdentity) -> User:
    """Map a successfully authenticated LDAP identity to a local user row."""
    user = _find_user(db, ident.username)

    if user is None:
        if not settings.LDAP_AUTO_CREATE_USERS:
            raise LdapAuthError(
                "Tài khoản chưa được cấp quyền sử dụng SiteLink. Vui lòng liên hệ quản trị viên.", 403)
        try:
            user = User(
                email=_pick_email(db, ident),
                username=ident.username,
                full_name=ident.full_name,
                role=UserRole.user,                  # promote to admin from the Users page
                auth_provider=UserAuthProvider.ldap,
                hashed_password=None,
            )
            db.add(user)
            db.commit()
        except IntegrityError:                       # two first logins at the same moment
            db.rollback()
            user = _find_user(db, ident.username)
            if user is None:
                raise LdapAuthError("Không tạo được tài khoản người dùng", 500)
        else:
            db.refresh(user)
            log.info("[LDAP] created local user %s", user.username)
            return user

    if user.auth_provider != UserAuthProvider.ldap:
        protected = {n.strip().lower() for n in settings.LDAP_PROTECTED_USERNAMES.split(",") if n.strip()}
        if not settings.LDAP_LINK_EXISTING_USERS or user.username.lower() in protected:
            # Never silently take over a local/SSO account (e.g. the local "admin")
            # just because a directory user happens to have the same name.
            log.warning("[LDAP] %s matches an existing %s account - refused", ident.username, user.auth_provider)
            raise LdapAuthError(
                "Tên đăng nhập này đã tồn tại dưới dạng tài khoản khác (local/SSO). "
                "Vui lòng liên hệ quản trị viên.", 403)
        user.auth_provider = UserAuthProvider.ldap
        user.hashed_password = None                  # the old local password stops working
        log.info("[LDAP] linked existing user %s to LDAP", user.username)

    if not user.is_active:
        raise LdapAuthError("Tài khoản đã bị vô hiệu hoá trong hệ thống SiteLink", 403)

    if ident.full_name and ident.full_name != user.full_name:
        user.full_name = ident.full_name
    db.commit()
    db.refresh(user)
    return user
