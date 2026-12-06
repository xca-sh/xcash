from django.urls import path
from django.views.decorators.cache import never_cache
from django_smart_ratelimit import rate_limit

from common.throttles import client_ip_ratelimit_key

from .otp import otp_ratelimit_key
from .views import LoginView
from .views import OTPSetupView
from .views import OTPVerifyView

app_name = "users"

throttled_login_view = rate_limit(
    key=client_ip_ratelimit_key("admin-login"),
    rate="100/h",
    skip_if=lambda req: req.method != "POST",
)(LoginView.as_view())


def throttle_otp(view):
    # 6 位验证码 ±1 时间步每次猜中概率约 3/10^6；按用户每小时 20 次封顶，
    # 一天最多 480 次尝试，爆破成功率可忽略。验证页与绑定页共用同一个桶。
    return rate_limit(
        key=otp_ratelimit_key,
        rate="20/h",
        skip_if=lambda req: req.method != "POST",
    )(view)


# 必须同时注册 "login" 与 "login/"：APPEND_SLASH=False 让两者成为互不相干的独立
# 路由，而 admin.site.urls 自带一条无限流的 "login/"。只占住无斜杠那条的话，
# 攻击者改用带斜杠的路径即可完全绕开这里的爆破限制。
# OTP 两条路由在 admin.site.urls 中没有同名路由，无需双注册；即便有人绕过本流程
# 拿到已绑定账号的登录态，users.middleware.AdminOTPRequiredMiddleware 也会把它降级回验证页。
urlpatterns = [
    path("login", throttled_login_view, name="login"),
    path("login/", throttled_login_view, name="login-slash"),
    path("otp/verify", throttle_otp(OTPVerifyView.as_view()), name="otp_verify"),
    # 绑定页展示明文密钥，禁止任何缓存。
    path(
        "otp/setup", never_cache(throttle_otp(OTPSetupView.as_view())), name="otp_setup"
    ),
]
