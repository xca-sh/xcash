from django.contrib import admin
from django.contrib import messages
from django.contrib.auth import authenticate
from django.contrib.auth.views import redirect_to_login
from django.shortcuts import redirect
from django.urls import reverse_lazy
from django.utils.translation import gettext_lazy as _
from django.views.generic import FormView

from .forms import LoginForm
from .forms import OTPTokenForm
from .models import User
from .otp import SETUP_SECRET_SESSION_KEY
from .otp import bind_totp
from .otp import build_provisioning_uri
from .otp import build_qr_data_url
from .otp import complete_login
from .otp import get_pending_user
from .otp import get_setup_secret
from .otp import mark_session_verified
from .otp import safe_next_path
from .otp import set_pending_user
from .otp import verify_totp


class AdminContextMixin:
    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)  # noqa
        ctx.update(admin.site.each_context(self.request))  # noqa
        ctx["app_path"] = self.request.get_full_path()
        return ctx

    def dispatch(self, request, *args, **kwargs):
        # 中间件保证了「已登录」即「已完成 OTP」，这类会话无需再走登录 / 验证页。
        if (
            request.user.is_authenticated
            and request.user.is_staff
            and request.path != "/logout/"
        ):
            return redirect("admin:index")
        return super().dispatch(request, *args, **kwargs)


class LoginView(AdminContextMixin, FormView):
    form_class = LoginForm
    template_name = "auth/login.html"
    success_url = reverse_lazy("admin:index")

    def form_valid(self, form):
        username = form.cleaned_data["username"]
        password = form.cleaned_data["password"]

        user: User | None = authenticate(
            self.request, username=username, password=password
        )
        if user is None:
            form.add_error(None, _("用户名或密码错误。"))
            return self.form_invalid(form)

        next_path = self.request.POST.get("next") or self.request.GET.get("next")
        set_pending_user(self.request, user=user, next_path=next_path)
        # 两步验证可选：未绑定的账号密码通过即登录；已绑定的这里不建立登录态，
        # 只记录待验证用户，验证码通过后才 auth_login。
        if not user.has_totp:
            return complete_login(self.request, user)
        return redirect("users:otp_verify")

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["title"] = _("登录")
        context["next"] = safe_next_path(
            self.request.POST.get("next") or self.request.GET.get("next")
        )
        return context


class OTPVerifyView(AdminContextMixin, FormView):
    """登录第二步：已绑定 TOTP 的账号在密码通过后输入验证码。"""

    form_class = OTPTokenForm
    template_name = "auth/otp_verify.html"
    pending_user: User

    def dispatch(self, request, *args, **kwargs):
        if request.user.is_authenticated:
            return redirect("admin:index")
        pending_user = get_pending_user(request)
        # 没过密码这一步，或账号已不再绑定（期间被重置），都回登录页重新走流程。
        if pending_user is None or not pending_user.has_totp:
            return redirect("users:login")
        self.pending_user = pending_user
        return super().dispatch(request, *args, **kwargs)

    def form_valid(self, form):
        if not verify_totp(self.pending_user.pk, form.cleaned_data["token"]):
            form.add_error(
                "token", _("两步验证码无效或已使用，请等待下一个验证码后重试。")
            )
            return self.form_invalid(form)
        return complete_login(self.request, self.pending_user)

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["title"] = _("两步验证")
        return context


class OTPSetupView(FormView):
    """已登录用户在账户菜单里自愿绑定两步验证；已绑定的只展示状态。

    更换或解除绑定需超级管理员重置：自助解绑若只凭会话即可完成，盗得会话者就能
    顺手关掉 2FA，所以不提供。
    """

    form_class = OTPTokenForm
    template_name = "auth/otp_setup.html"

    def dispatch(self, request, *args, **kwargs):
        if not (request.user.is_authenticated and request.user.is_staff):
            return redirect_to_login(request.get_full_path(), "users:login")
        return super().dispatch(request, *args, **kwargs)

    def post(self, request, *args, **kwargs):
        if request.user.has_totp:
            return redirect("users:otp_setup")
        return super().post(request, *args, **kwargs)

    def form_valid(self, form):
        user = self.request.user
        secret = get_setup_secret(self.request)
        if not bind_totp(user.pk, secret, form.cleaned_data["token"]):
            form.add_error(
                "token", _("两步验证码无效或已使用，请等待下一个验证码后重试。")
            )
            return self.form_invalid(form)
        # 刚写入了新密文，指纹必须按库里的最新密文计算，否则本会话会被中间件降级。
        user.refresh_from_db()
        mark_session_verified(self.request, user)
        self.request.session.pop(SETUP_SECRET_SESSION_KEY, None)
        messages.success(self.request, _("两步验证已开启，之后登录需输入验证码。"))
        return redirect("admin:index")

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context.update(admin.site.each_context(self.request))
        context["app_path"] = self.request.get_full_path()
        context["title"] = _("两步验证")
        user = self.request.user
        context["otp_bound"] = user.has_totp
        if not user.has_totp:
            secret = get_setup_secret(self.request)
            context["otp_secret"] = secret
            context["otp_qr_data_url"] = build_qr_data_url(
                build_provisioning_uri(user, secret)
            )
        return context
