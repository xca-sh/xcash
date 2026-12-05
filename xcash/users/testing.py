"""测试辅助：生产代码不得引用。"""

from users.models import User
from users.otp import VERIFIED_SESSION_KEY
from users.otp import encrypt_totp_secret
from users.otp import generate_totp_secret
from users.otp import session_fingerprint


def force_login_with_otp(client, user: User) -> None:
    """模拟「密码 + 两步验证」都已通过的后台会话。

    裸 force_login 得到的会话没有 OTP 指纹，会被 AdminOTPRequiredMiddleware 降级。
    """
    if not user.has_totp:
        user.totp_secret_encrypted = encrypt_totp_secret(generate_totp_secret())
        user.save(update_fields=["totp_secret_encrypted"])
    client.force_login(user)
    session = client.session
    session[VERIFIED_SESSION_KEY] = session_fingerprint(user)
    session.save()
