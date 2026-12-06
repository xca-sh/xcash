"""后台登录两步验证（TOTP）核心逻辑。

两步验证是【可选】的：未绑定的账号仅凭密码登录；绑定后登录必须再过验证码。

登录状态机（全部记录在服务端 session 中）：
1. 密码校验通过 → 未绑定 TOTP 的账号直接登录；
2. 已绑定 → 只写入「待验证用户」，不调用 auth_login，此时会话仍是匿名的，跳到验证页；
3. 验证码通过 → auth_login 建立真正的登录态，并在 session 写入「OTP 指纹」。

绑定入口在登录后的账户菜单里：密钥暂存 session，确认一次验证码后才落库，
同时给当前会话写入指纹，绑定者本人不会被踢出。

OTP 指纹 = salted_hmac(当前密钥密文)。对已绑定账号，中间件每次请求比对指纹：
- 任何绕过本流程得到的登录态（admin 自带登录视图、绑定前登录的其他会话等）都没有指纹；
- 用户重新绑定后密文改变，旧会话的指纹随之失效。
"""

from __future__ import annotations

import hmac
import logging
from base64 import b64encode
from io import BytesIO

import pyotp
from django.contrib.auth import login as auth_login
from django.contrib.auth import logout as auth_logout
from django.db import transaction
from django.shortcuts import redirect
from django.urls import reverse
from django.utils import timezone
from django.utils.crypto import constant_time_compare
from django.utils.crypto import salted_hmac
from django.utils.http import url_has_allowed_host_and_scheme
from qrcode import QRCode
from qrcode.constants import ERROR_CORRECT_M
from qrcode.image.svg import SvgPathImage

from chains.keys import MnemonicCipher
from common.throttles import client_ip_ratelimit_key
from users.models import User

logger = logging.getLogger(__name__)

PENDING_USER_SESSION_KEY = "admin_otp_pending_user_id"
PENDING_NEXT_SESSION_KEY = "admin_otp_next_path"
SETUP_SECRET_SESSION_KEY = "admin_otp_setup_secret"
VERIFIED_SESSION_KEY = "admin_otp_fingerprint"

TOTP_ISSUER = "Xcash"
TOTP_DIGITS = 6
# 允许前后各 1 个时间步（±30s）的时钟漂移；配合时间步单调递增即可防重放。
TOTP_VALID_WINDOW = 1


class TotpSecretCipher(MnemonicCipher):
    """TOTP 密钥静态加密：复用钱包主密钥，但用独立的 HKDF info 派生子密钥。"""

    hkdf_info = b"xcash-admin-totp-v1"


def encrypt_totp_secret(secret: str) -> str:
    return TotpSecretCipher().encrypt(secret)


def decrypt_totp_secret(token: str) -> str:
    return TotpSecretCipher().decrypt(token)


def generate_totp_secret() -> str:
    # 32 位 Base32 = 160 bit 熵，与 RFC 4226 推荐的 HMAC-SHA1 密钥长度一致。
    return pyotp.random_base32()


def normalize_token(token: str) -> str | None:
    """验证码只接受 6 位 ASCII 数字（容忍用户输入的空格）；其余一律视为无效。"""
    cleaned = (token or "").replace(" ", "").strip()
    if len(cleaned) != TOTP_DIGITS or not (cleaned.isascii() and cleaned.isdigit()):
        return None
    return cleaned


def match_totp_step(secret: str, token: str) -> int | None:
    """返回验证码命中的时间步；不命中返回 None。

    不用 pyotp.verify：它只返回布尔值，拿不到命中的时间步，就无法做防重放。
    """
    normalized = normalize_token(token)
    if normalized is None:
        return None
    totp = pyotp.TOTP(secret, digits=TOTP_DIGITS)
    current_step = totp.timecode(timezone.now())
    for step in range(
        current_step - TOTP_VALID_WINDOW, current_step + TOTP_VALID_WINDOW + 1
    ):
        if hmac.compare_digest(totp.generate_otp(step), normalized):
            return step
    return None


def consume_step(user: User, step: int) -> bool:
    """时间步必须严格大于上次已用的时间步，否则视为重放。调用方需已锁定 user 行。"""
    if user.totp_last_used_step is not None and step <= user.totp_last_used_step:
        return False
    user.totp_last_used_step = step
    return True


@transaction.atomic
def verify_totp(user_id: int, token: str) -> bool:
    """校验已绑定用户的验证码，通过即消费该时间步。

    select_for_update 锁住用户行：同一个码并发提交两次时，只有先拿到锁的那次能通过。
    """
    user = User.objects.select_for_update().filter(pk=user_id).first()
    if user is None or not user.has_totp:
        return False
    step = match_totp_step(decrypt_totp_secret(user.totp_secret_encrypted), token)
    if step is None or not consume_step(user, step):
        return False
    user.save(update_fields=["totp_last_used_step"])
    return True


@transaction.atomic
def bind_totp(user_id: int, secret: str, token: str) -> bool:
    """用绑定页展示的密钥确认一次验证码，通过后密钥落库。

    已绑定的用户直接拒绝：防止并发的两个绑定会话互相覆盖，或借绑定页替换现有密钥。
    绑定所用的时间步同样记为已用，避免这个码紧接着被拿去登录验证页重放。
    """
    user = User.objects.select_for_update().filter(pk=user_id).first()
    if user is None or user.has_totp:
        return False
    step = match_totp_step(secret, token)
    if step is None:
        return False
    user.totp_last_used_step = step
    user.totp_secret_encrypted = encrypt_totp_secret(secret)
    user.save(update_fields=["totp_secret_encrypted", "totp_last_used_step"])
    return True


def reset_totp(user: User) -> None:
    """清空密钥（丢失验证器时的兜底）：该账号退回仅凭密码登录，可在账户菜单里重新绑定。"""
    User.objects.filter(pk=user.pk).update(
        totp_secret_encrypted="", totp_last_used_step=None
    )
    user.totp_secret_encrypted = ""
    user.totp_last_used_step = None
    logger.warning("admin totp reset (user_id=%s)", user.pk)


def build_provisioning_uri(user: User, secret: str) -> str:
    return pyotp.TOTP(secret, digits=TOTP_DIGITS).provisioning_uri(
        name=user.username, issuer_name=TOTP_ISSUER
    )


def build_qr_data_url(content: str) -> str:
    # 本地生成 SVG 二维码，避免把密钥发给外部二维码服务。
    qr = QRCode(error_correction=ERROR_CORRECT_M, box_size=8, border=2)
    qr.add_data(content)
    qr.make(fit=True)
    buffer = BytesIO()
    qr.make_image(image_factory=SvgPathImage).save(buffer)
    return "data:image/svg+xml;base64," + b64encode(buffer.getvalue()).decode("ascii")


# ---- session 状态 ----


def session_fingerprint(user: User) -> str:
    return salted_hmac("users.otp.session", user.totp_secret_encrypted).hexdigest()


def is_session_otp_verified(request) -> bool:
    """会话是否满足两步验证要求：未绑定的账号不要求 OTP，已绑定的必须带有效指纹。"""
    user = request.user
    if not user.has_totp:
        return True
    return constant_time_compare(
        request.session.get(VERIFIED_SESSION_KEY, ""), session_fingerprint(user)
    )


def safe_next_path(next_path: str | None) -> str:
    """只允许同站相对路径，防止 Open Redirect。"""
    admin_index_path = reverse("admin:index")
    if next_path and url_has_allowed_host_and_scheme(next_path, allowed_hosts=None):
        return next_path
    return admin_index_path


def set_pending_user(request, *, user: User, next_path: str) -> None:
    request.session[PENDING_USER_SESSION_KEY] = user.pk
    request.session[PENDING_NEXT_SESSION_KEY] = safe_next_path(next_path)
    # 换了待验证用户时，旧的绑定中密钥不能沿用给新用户。
    request.session.pop(SETUP_SECRET_SESSION_KEY, None)


def get_pending_user(request) -> User | None:
    user_id = request.session.get(PENDING_USER_SESSION_KEY)
    if not user_id:
        return None
    # 待验证期间账号被禁用，同样不允许继续完成登录。
    return User.objects.filter(pk=user_id, is_active=True).first()


def get_setup_secret(request) -> str:
    """绑定页的候选密钥暂存在服务端 session，刷新页面不会换码，确认前不落库。"""
    secret = request.session.get(SETUP_SECRET_SESSION_KEY)
    if not secret:
        secret = generate_totp_secret()
        request.session[SETUP_SECRET_SESSION_KEY] = secret
    return secret


def mark_session_verified(request, user: User) -> None:
    request.session[VERIFIED_SESSION_KEY] = session_fingerprint(user)


def complete_login(request, user: User):
    """密码（及已绑定时的 OTP）通过后才真正登录；auth_login 会轮换 session key，防会话固定。"""
    next_path = safe_next_path(request.session.get(PENDING_NEXT_SESSION_KEY))
    # 绑定刚刚写入了新密文，调用方手里的实例可能是旧的；指纹必须按库里的最新密文计算。
    user = User.objects.get(pk=user.pk)
    auth_login(request, user, backend="django.contrib.auth.backends.ModelBackend")
    mark_session_verified(request, user)
    for key in (PENDING_USER_SESSION_KEY, PENDING_NEXT_SESSION_KEY):
        request.session.pop(key, None)
    request.session.pop(SETUP_SECRET_SESSION_KEY, None)
    return redirect(next_path)


def downgrade_unverified_session(request):
    """把「已绑定 TOTP 但会话未完成 OTP」的登录态降级为待验证状态，并跳到验证页。"""
    user = request.user
    next_path = request.get_full_path() if request.method == "GET" else ""
    auth_logout(request)
    set_pending_user(request, user=user, next_path=next_path)
    return redirect("users:otp_verify")


def otp_ratelimit_key(request, *_args, **_kwargs) -> str:
    """按用户限流：攻击者换 IP、换会话都落在同一个桶里。

    验证页取待验证用户，绑定页取已登录用户；都没有的请求会被视图直接踢回登录页，
    这里按 IP 兜底即可。
    """
    user_id = request.session.get(PENDING_USER_SESSION_KEY)
    if not user_id and request.user.is_authenticated:
        user_id = request.user.pk
    if user_id:
        return f"admin-otp:user:{user_id}"
    return f"admin-otp:{client_ip_ratelimit_key(request)}"
