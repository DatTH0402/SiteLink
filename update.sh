#!/usr/bin/env bash
#
# add_ldap_login.sh  -  adds LDAP / Active Directory login to SiteLink
#
# Usage (run from the project root, e.g. /home/mlmt/work/src/SiteLink):
#     bash add_ldap_login.sh [PROJECT_ROOT] [--deploy]
#
#   --deploy   also runs "docker compose up -d --build backend frontend"
#
# What it does
#   backend   : new   app/services/ldap_auth.py          (LDAP bind, throttle, user mapping)
#               patch app/core/config.py                  (LDAP_* settings)
#               patch app/models/user.py                  (UserAuthProvider.ldap)
#               patch app/startup_tasks.py                (ALTER TYPE ... ADD VALUE 'ldap')
#               patch app/api/routes/auth.py              (POST /auth/ldap/login, GET /auth/login-options)
#               patch requirements.txt                    (ldap3)
#   frontend  : patch src/api/auth.ts, src/types/index.ts
#               rewrite src/pages/auth/LoginPage.tsx      (LDAP tab is the default)
#   config    : append LDAP_* block to .env
#
# The script is idempotent (already-patched files are skipped) and keeps a copy of
# every file it touches in ./.ldap_backup_<timestamp>/ .

set -Eeuo pipefail

ROOT="."
DEPLOY=0
for arg in "$@"; do
  case "$arg" in
    --deploy)  DEPLOY=1 ;;
    -h|--help) sed -n '2,24p' "$0"; exit 0 ;;
    *)         ROOT="$arg" ;;
  esac
done

say() { printf '%s\n' "$*"; }
die() { printf 'ERROR: %s\n' "$*" >&2; exit 1; }

cd "$ROOT" || die "cannot cd to $ROOT"
command -v python3 >/dev/null 2>&1 || die "python3 is required on the host (used to patch files safely)"

REQUIRED=(
  docker-compose.yml .env
  backend/requirements.txt
  backend/app/main.py
  backend/app/startup_tasks.py
  backend/app/core/config.py
  backend/app/models/user.py
  backend/app/api/routes/auth.py
  backend/app/services/auth.py
  frontend/src/App.tsx
  frontend/src/api/auth.ts
  frontend/src/types/index.ts
  frontend/src/pages/auth/LoginPage.tsx
)
for f in "${REQUIRED[@]}"; do
  [ -f "$f" ] || die "$f not found - run this script from the SiteLink project root"
done

TS="$(date +%Y%m%d_%H%M%S)"
BK=".ldap_backup_${TS}"
mkdir -p "$BK"
chmod 700 "$BK"                       # the backup contains a copy of .env (secrets)
TMP="$(mktemp -d)"
trap 'rm -rf "$TMP"' EXIT
trap 'printf "\nFAILED. Your originals are in %s  (restore: cp -a %s/. .)\nThe script is idempotent: fix the problem and run it again.\n" "$BK" "$BK" >&2' ERR

backup() {
  [ -f "$1" ] || return 0
  mkdir -p "$BK/$(dirname "$1")"
  cp -p "$1" "$BK/$1"
}

# ---------------------------------------------------------------------------
# tiny, strict patch helper (exact string matching, fails loudly, idempotent)
# ---------------------------------------------------------------------------
cat > "$TMP/patch.py" <<'PYEOF'
import pathlib
import sys

mode, path, marker, snippet_file = sys.argv[1:5]
anchor = sys.argv[5] if len(sys.argv) > 5 else ""

p = pathlib.Path(path)
text = p.read_text(encoding="utf-8")
snippet = pathlib.Path(snippet_file).read_text(encoding="utf-8")

if marker in text:
    print(f"  = {path}: already patched, skipped")
    sys.exit(0)

if mode == "append":
    if text and not text.endswith("\n"):
        text += "\n"
    text += snippet

elif mode == "after-line":
    n = text.count(anchor)
    if n != 1:
        print(f"  ! {path}: anchor {anchor!r} found {n} times (expected exactly 1) - file differs from the documented version")
        sys.exit(2)
    i = text.index(anchor)
    j = text.find("\n", i)
    if j == -1:
        text += "\n"
        j = len(text)
    else:
        j += 1
    text = text[:j] + snippet + text[j:]

elif mode == "replace":
    n = text.count(anchor)
    if n != 1:
        print(f"  ! {path}: text {anchor!r} found {n} times (expected exactly 1) - file differs from the documented version")
        sys.exit(2)
    text = text.replace(anchor, snippet.rstrip("\n"), 1)

else:
    print(f"unknown mode {mode}")
    sys.exit(3)

p.write_text(text, encoding="utf-8")
print(f"  + {path}: patched")
PYEOF

patch_file() {   # patch_file MODE FILE MARKER SNIPPET_FILE [ANCHOR]
  backup "$2"
  python3 "$TMP/patch.py" "$@"
}

say "== SiteLink: adding LDAP login (backup dir: $BK) =="

# ===========================================================================
# 1. backend/requirements.txt
# ===========================================================================
say "[1/9] backend/requirements.txt"
printf 'ldap3==2.9.1\n' > "$TMP/s_req"
patch_file append backend/requirements.txt "ldap3" "$TMP/s_req"

# ===========================================================================
# 2. backend/app/core/config.py   (settings)
# ===========================================================================
say "[2/9] backend/app/core/config.py"
cat > "$TMP/s_cfg" <<'PYEOF'

    # LDAP / Active Directory (default login method)
    LDAP_ENABLED: bool = True
    LDAP_URL: str = "ldap://10.2.19.100:389"
    LDAP_DEFAULT_DOMAIN: str = "mobifone.vn"      # appended when the user types a short name
    LDAP_BASE_DN: str = ""                        # only for reading displayName/mail after login
    LDAP_TIMEOUT: int = 10
    LDAP_START_TLS: bool = False
    LDAP_TLS_VERIFY: bool = False
    LDAP_FETCH_PROFILE: bool = True
    LDAP_AUTO_CREATE_USERS: bool = True
    LDAP_LINK_EXISTING_USERS: bool = False
    LDAP_PROTECTED_USERNAMES: str = "admin"
    LDAP_MAX_FAILS: int = 5
    LDAP_FAIL_WINDOW_SEC: int = 300
PYEOF
patch_file after-line backend/app/core/config.py "LDAP_ENABLED" "$TMP/s_cfg" \
  '    SSO_REDIRECT_URI: str = '

# ===========================================================================
# 3. backend/app/models/user.py   (new enum member)
# ===========================================================================
say "[3/9] backend/app/models/user.py"
printf '    ldap = "ldap"\n' > "$TMP/s_model"
patch_file after-line backend/app/models/user.py 'ldap = "ldap"' "$TMP/s_model" \
  '    sso = "sso"'

# ===========================================================================
# 4. backend/app/startup_tasks.py   (add 'ldap' to the existing PG enum)
# ===========================================================================
say "[4/9] backend/app/startup_tasks.py"
cat > "$TMP/s_st1" <<'PYEOF'


def ensure_ldap_enum_value() -> None:
    """Existing databases: add 'ldap' to the PostgreSQL enum behind users.auth_provider.
    (Base.metadata.create_all never alters an enum type that already exists.)  Idempotent."""
    try:
        with engine.connect().execution_options(isolation_level="AUTOCOMMIT") as conn:
            exists = conn.execute(
                text("SELECT 1 FROM pg_type WHERE typname = 'userauthprovider' AND typtype = 'e'")
            ).first()
            if exists:
                conn.execute(text("ALTER TYPE userauthprovider ADD VALUE IF NOT EXISTS 'ldap'"))
    except Exception:
        log.exception("could not add 'ldap' to enum userauthprovider")
PYEOF
patch_file after-line backend/app/startup_tasks.py "def ensure_ldap_enum_value" "$TMP/s_st1" \
  '_LOCK_KEY = 727101'

printf '            ensure_ldap_enum_value()\n' > "$TMP/s_st2"
patch_file after-line backend/app/startup_tasks.py "            ensure_ldap_enum_value()" "$TMP/s_st2" \
  '            Base.metadata.create_all(bind=engine)'

# ===========================================================================
# 5. backend/app/services/ldap_auth.py   (new)
# ===========================================================================
say "[5/9] backend/app/services/ldap_auth.py (new file)"
backup backend/app/services/ldap_auth.py
cat > backend/app/services/ldap_auth.py <<'PYEOF'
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
PYEOF

# ===========================================================================
# 6. backend/app/api/routes/auth.py   (endpoints)
# ===========================================================================
say "[6/9] backend/app/api/routes/auth.py"
cat > "$TMP/s_auth_imp" <<'PYEOF'
from pydantic import BaseModel
from app.services.ldap_auth import (
    LdapAuthError,
    get_or_create_ldap_user,
    ldap_authenticate,
)
PYEOF
patch_file after-line backend/app/api/routes/auth.py "from app.services.ldap_auth import" "$TMP/s_auth_imp" \
  'from app.models.user import User'

cat > "$TMP/s_auth_routes" <<'PYEOF'


# ── LDAP / Active Directory login (default method on the login page) ─────────

class LdapLoginRequest(BaseModel):
    username: str
    password: str


@router.get("/login-options")
def login_options():
    """Tells the login page which methods are enabled and which one is the default."""
    default_method = "local"
    if settings.SSO_ENABLED:
        default_method = "sso"
    if settings.LDAP_ENABLED:
        default_method = "ldap"
    return {
        "ldap_enabled":        settings.LDAP_ENABLED,
        "ldap_default_domain": settings.LDAP_DEFAULT_DOMAIN,
        "sso_enabled":         settings.SSO_ENABLED,
        "default_method":      default_method,
    }


@router.post("/ldap/login", response_model=Token)
def ldap_login(
    payload: LdapLoginRequest,
    request: Request,
    db: Session = Depends(get_db),
):
    """
    Authenticate against LDAP / Active Directory, then return SiteLink's own JWT.
    Declared with `def` (not async): the ldap3 calls are blocking, so FastAPI runs
    this in its thread pool.
    """
    if not settings.LDAP_ENABLED:
        raise HTTPException(status_code=400, detail="LDAP login is not enabled")

    client_ip = request.client.host if request.client else ""
    try:
        identity = ldap_authenticate(payload.username, payload.password, client_ip)
        user = get_or_create_ldap_user(db, identity)
    except LdapAuthError as exc:
        headers = {"Retry-After": str(exc.retry_after)} if exc.retry_after else None
        raise HTTPException(status_code=exc.status_code, detail=exc.message, headers=headers)

    token = create_access_token({"sub": user.username, "role": user.role.value})
    return {"access_token": token, "token_type": "bearer"}
PYEOF
patch_file append backend/app/api/routes/auth.py '"/ldap/login"' "$TMP/s_auth_routes"

# ===========================================================================
# 7. frontend: api/auth.ts + types/index.ts
# ===========================================================================
say "[7/9] frontend/src/api/auth.ts, frontend/src/types/index.ts"
cat > "$TMP/s_api" <<'TSEOF'


/** LDAP / Active Directory login (default method) */
export const ldapLogin = (username: string, password: string) =>
  api
    .post<{ access_token: string; token_type: string }>(
      '/api/v1/auth/ldap/login',
      { username, password },
    )
    .then((r) => r.data)

/** Which login methods the server has enabled (and which one is the default) */
export const getLoginOptions = () =>
  api
    .get<{
      ldap_enabled: boolean
      ldap_default_domain: string
      sso_enabled: boolean
      default_method: 'ldap' | 'sso' | 'local'
    }>('/api/v1/auth/login-options')
    .then((r) => r.data)
TSEOF
patch_file append frontend/src/api/auth.ts "export const ldapLogin" "$TMP/s_api"

printf "auth_provider: 'local' | 'sso' | 'ldap'\n" > "$TMP/s_types"
patch_file replace frontend/src/types/index.ts "'sso' | 'ldap'" "$TMP/s_types" \
  "auth_provider: 'local' | 'sso'"

# ===========================================================================
# 8. frontend/src/pages/auth/LoginPage.tsx   (rewritten: LDAP tab is the default)
# ===========================================================================
say "[8/9] frontend/src/pages/auth/LoginPage.tsx"
if grep -q "ldapLogin" frontend/src/pages/auth/LoginPage.tsx; then
  say "  = frontend/src/pages/auth/LoginPage.tsx: already patched, skipped"
else
  backup frontend/src/pages/auth/LoginPage.tsx
  cat > frontend/src/pages/auth/LoginPage.tsx <<'TSXEOF'
import React, { useState, useEffect } from 'react'
import { Form, Input, Button, Card, Typography, Alert, Tabs } from 'antd'
import type { TabsProps } from 'antd'
import { UserOutlined, LockOutlined, SafetyCertificateOutlined } from '@ant-design/icons'
import { useNavigate } from 'react-router-dom'
import { login, ldapLogin, getMe, getSsoLoginUrl, getLoginOptions } from '@/api/auth'
import { useAuthStore } from '@/store/auth'

type Method = 'ldap' | 'sso' | 'local'

const errorText = (e: any, fallback: string): string => {
  const detail = e?.response?.data?.detail
  return typeof detail === 'string' && detail ? detail : fallback
}

export default function LoginPage() {
  const navigate = useNavigate()
  const setAuth  = useAuthStore((s) => s.setAuth)

  const [error,       setError]       = useState('')
  const [method,      setMethod]      = useState<Method>('ldap')   // LDAP is the default tab
  const [ldapEnabled, setLdapEnabled] = useState(true)
  const [ldapDomain,  setLdapDomain]  = useState('mobifone.vn')
  const [ssoEnabled,  setSsoEnabled]  = useState(true)
  const [ldapLoading, setLdapLoading] = useState(false)
  const [loading,     setLoading]     = useState(false)
  const [ssoLoading,  setSsoLoading]  = useState(false)

  useEffect(() => {
    // Ask the server which login methods are enabled
    getLoginOptions()
      .then((o) => {
        setLdapEnabled(o.ldap_enabled)
        setSsoEnabled(o.sso_enabled)
        if (o.ldap_default_domain) setLdapDomain(o.ldap_default_domain)
        setMethod(o.default_method)
      })
      .catch(() => {
        // backend without /login-options: behave like the previous version (SSO + local)
        setLdapEnabled(false)
        setMethod('sso')
      })
  }, [])

  const finishLogin = async (accessToken: string) => {
    localStorage.setItem('sl_token', accessToken)
    const me = await getMe()
    setAuth(me, accessToken)
    navigate('/')
  }

  // ── LDAP / Active Directory ──────────────────────────────────────────────
  const onLdapFinish = async (values: { username: string; password: string }) => {
    setLdapLoading(true)
    setError('')
    try {
      const { access_token } = await ldapLogin(values.username.trim(), values.password)
      await finishLogin(access_token)
    } catch (e: any) {
      localStorage.removeItem('sl_token')
      setError(errorText(e, 'Không thể đăng nhập bằng LDAP'))
    } finally {
      setLdapLoading(false)
    }
  }

  // ── Local account ────────────────────────────────────────────────────────
  const onLocalFinish = async (values: { username: string; password: string }) => {
    setLoading(true)
    setError('')
    try {
      const { access_token } = await login(values.username, values.password)
      await finishLogin(access_token)
    } catch {
      setError('Tên đăng nhập hoặc mật khẩu không đúng')
    } finally {
      setLoading(false)
    }
  }

  // ── SSO MobiFone (Keycloak) ──────────────────────────────────────────────
  const handleSsoLogin = async () => {
    setSsoLoading(true)
    setError('')
    try {
      const { url, state } = await getSsoLoginUrl()
      // Store state for validation in the callback page
      sessionStorage.setItem('sso_state', state)
      // Redirect browser to Keycloak login
      window.location.href = url
    } catch (e: any) {
      setError(errorText(e, 'Không thể kết nối SSO'))
      setSsoLoading(false)
    }
  }

  const ldapForm = (
    <Form name="ldap" layout="vertical" onFinish={onLdapFinish} autoComplete="on">
      <Form.Item
        name="username"
        rules={[{ required: true, message: 'Vui lòng nhập tài khoản' }]}
      >
        <Input
          prefix={<UserOutlined />}
          placeholder="Tài khoản (vd: nguyenvana)"
          size="large"
          autoComplete="username"
          autoFocus
        />
      </Form.Item>
      <Form.Item
        name="password"
        rules={[{ required: true, message: 'Nhập mật khẩu' }]}
      >
        <Input.Password
          prefix={<LockOutlined />}
          placeholder="Mật khẩu"
          size="large"
          autoComplete="current-password"
        />
      </Form.Item>
      <Form.Item style={{ marginBottom: 8 }}>
        <Button type="primary" htmlType="submit" block size="large" loading={ldapLoading}>
          Đăng nhập
        </Button>
      </Form.Item>
      <Typography.Text
        type="secondary"
        style={{ display: 'block', textAlign: 'center', fontSize: 11 }}
      >
        Sử dụng tài khoản &amp; mật khẩu miền @{ldapDomain}
      </Typography.Text>
    </Form>
  )

  const ssoPanel = (
    <div>
      <Button
        type="primary"
        block
        size="large"
        icon={<SafetyCertificateOutlined />}
        loading={ssoLoading}
        onClick={handleSsoLogin}
        style={{
          background: 'linear-gradient(135deg, #e65c00, #f9d423)',
          border: 'none',
          marginBottom: 8,
          fontWeight: 600,
          color: '#fff',
        }}
      >
        Đăng nhập bằng SSO MobiFone
      </Button>
      <Typography.Text
        type="secondary"
        style={{ display: 'block', textAlign: 'center', fontSize: 11 }}
      >
        Sử dụng tài khoản MobiFone (@mobifone.vn)
      </Typography.Text>
    </div>
  )

  const localForm = (
    <Form name="local" layout="vertical" onFinish={onLocalFinish} autoComplete="off">
      <Form.Item
        name="username"
        rules={[{ required: true, message: 'Vui lòng nhập tên đăng nhập' }]}
      >
        <Input prefix={<UserOutlined />} placeholder="Tên đăng nhập" size="large" />
      </Form.Item>
      <Form.Item
        name="password"
        rules={[{ required: true, message: 'Nhập mật khẩu' }]}
      >
        <Input.Password prefix={<LockOutlined />} placeholder="Mật khẩu" size="large" />
      </Form.Item>
      <Form.Item style={{ marginBottom: 0 }}>
        <Button type="default" htmlType="submit" block size="large" loading={loading}>
          Đăng nhập Local
        </Button>
      </Form.Item>
    </Form>
  )

  const items: TabsProps['items'] = [
    ...(ldapEnabled ? [{ key: 'ldap',  label: 'LDAP',         children: ldapForm }] : []),
    ...(ssoEnabled  ? [{ key: 'sso',   label: 'SSO MobiFone', children: ssoPanel  }] : []),
    { key: 'local', label: 'Tài khoản local', children: localForm },
  ]

  return (
    <div style={{
      minHeight: '100vh',
      display: 'flex',
      alignItems: 'center',
      justifyContent: 'center',
      background: 'linear-gradient(135deg,#1a1a2e,#16213e,#0f3460)',
    }}>
      <Card style={{
        width: 420,
        borderRadius: 12,
        boxShadow: '0 20px 60px rgba(0,0,0,.3)',
      }}>
        <div style={{ textAlign: 'center', marginBottom: 24 }}>
          <div style={{ fontSize: 48 }}>📡</div>
          <Typography.Title level={2} style={{ margin: 0 }}>SiteLink</Typography.Title>
          <Typography.Text type="secondary">
            Hệ thống quản lý dữ liệu tối ưu
          </Typography.Text>
        </div>

        {error && (
          <Alert
            message={error}
            type="error"
            showIcon
            style={{ marginBottom: 16 }}
            closable
            onClose={() => setError('')}
          />
        )}

        <Tabs
          centered
          activeKey={method}
          onChange={(k) => { setMethod(k as Method); setError('') }}
          items={items}
        />

        <Typography.Text
          type="secondary"
          style={{ display: 'block', textAlign: 'center', fontSize: 11, marginTop: 8 }}
        >
          Truy cập từ: {window.location.host}
        </Typography.Text>
      </Card>
    </div>
  )
}
TSXEOF
  say "  + frontend/src/pages/auth/LoginPage.tsx: rewritten"
fi

# ===========================================================================
# 9. .env
# ===========================================================================
say "[9/9] .env"
cat > "$TMP/s_env" <<'ENVEOF'

# --- LDAP / Active Directory login (added by add_ldap_login.sh) ---------------
# LDAP is the default method on the login page.
LDAP_ENABLED=true
LDAP_URL=ldap://10.2.19.100:389
# appended to the user name when the user types a short name (jdoe -> jdoe@mobifone.vn)
LDAP_DEFAULT_DOMAIN=mobifone.vn
# Optional tuning - uncomment to override (explanations are on the line above each variable):
# only used to read displayName/mail after login; default is derived from LDAP_DEFAULT_DOMAIN
#LDAP_BASE_DN=DC=mobifone,DC=vn
#LDAP_TIMEOUT=10
# ldap:// on port 389 sends the password in clear text: use ldaps://host:636 or LDAP_START_TLS=true if the DC supports it
#LDAP_START_TLS=false
# true = validate the DC certificate (ldaps:// or StartTLS); needs the CA inside the container
#LDAP_TLS_VERIFY=false
#LDAP_FETCH_PROFILE=true
# false = only users that an admin pre-created (and that are linked, see next line) may log in
#LDAP_AUTO_CREATE_USERS=true
# true = first LDAP login converts an existing local/SSO account with the same username to LDAP
#LDAP_LINK_EXISTING_USERS=false
# comma separated; these accounts are never linked / taken over by LDAP
#LDAP_PROTECTED_USERNAMES=admin
# bad passwords allowed per account within the window (counted per gunicorn worker); 0 disables
#LDAP_MAX_FAILS=5
#LDAP_FAIL_WINDOW_SEC=300
ENVEOF
patch_file append .env "LDAP_URL=" "$TMP/s_env"

# ---------------------------------------------------------------------------
# syntax check of every Python file we touched
# ---------------------------------------------------------------------------
say ""
say "== checking Python syntax =="
for f in backend/app/services/ldap_auth.py backend/app/api/routes/auth.py \
         backend/app/core/config.py backend/app/models/user.py backend/app/startup_tasks.py; do
  python3 -B -c 'import ast,sys; ast.parse(open(sys.argv[1], encoding="utf-8").read())' "$f" \
    && say "  ok  $f"
done

trap - ERR

say ""
say "== DONE =="
say "Backups of the original files: $BK   (contains a copy of .env - keep it private / do not commit it)"

# ---------------------------------------------------------------------------
# optional deploy
# ---------------------------------------------------------------------------
if [ "$DEPLOY" -eq 1 ]; then
  if docker compose version >/dev/null 2>&1; then DC="docker compose"
  elif command -v docker-compose >/dev/null 2>&1; then DC="docker-compose"
  else die "docker compose not found"; fi

  say ""
  say "== rebuilding backend + frontend =="
  $DC up -d --build backend frontend

  if command -v curl >/dev/null 2>&1; then
    say "== waiting for the API (up to ~2 min) =="
    for _ in $(seq 1 24); do
      if out="$(curl -fsS http://127.0.0.1:8081/api/v1/auth/login-options 2>/dev/null)"; then
        say "login-options -> $out"
        break
      fi
      sleep 5
    done
  fi
fi

cat <<NEXT

Next steps
  1. Deploy (skip if you used --deploy):
       docker compose up -d --build backend frontend
  2. Check that the backend container can reach the domain controller:
       docker compose exec backend python -c "import socket; socket.create_connection(('10.2.19.100', 389), 5); print('LDAP port reachable')"
  3. Open the login page: the "LDAP" tab is selected by default.
     Log in with a short name (nguyenvana) or a full UPN (nguyenvana@mobifone.vn).
  4. Logs:  docker compose logs -f backend | grep -i ldap
  5. The first LDAP login creates a local user with role "user" and provider "ldap";
     promote people to admin from the Users page.

NEXT