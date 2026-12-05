from __future__ import annotations

from users.otp import downgrade_unverified_session
from users.otp import is_session_otp_verified


class AdminOTPRequiredMiddleware:
    """已登录但未完成两步验证的会话，一律降级并重定向到验证 / 绑定页。

    正常登录流程在 OTP 通过前根本不会建立登录态，这里是纵深防御：admin.site 自带的
    登录视图、上线 2FA 之前遗留的旧会话、密钥被重置后的存量会话，都在这里被拦下。
    不设路径豁免：降级后会话即变为匿名，登录 / OTP 页本身不会再触发本中间件。
    """

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        if request.user.is_authenticated and not is_session_otp_verified(request):
            return downgrade_unverified_session(request)
        return self.get_response(request)
