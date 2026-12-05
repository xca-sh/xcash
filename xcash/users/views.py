from django.contrib import admin
from django.contrib.auth import authenticate
from django.shortcuts import redirect
from django.urls import reverse_lazy
from django.utils.translation import gettext_lazy as _
from django.views.generic import FormView

from .forms import LoginForm
from .forms import OTPTokenForm
from .models import User
from .otp import bind_totp
from .otp import build_provisioning_uri
from .otp import build_qr_data_url
from .otp import complete_login
from .otp import get_pending_user
from .otp import get_setup_secret
from .otp import redirect_to_otp_step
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

        # 密码只是第一步：这里不建立登录态，只记录待验证用户，OTP 通过后才 auth_login。
        next_path = self.request.POST.get("next") or self.request.GET.get("next")
        set_pending_user(self.request, user=user, next_path=next_path)
        return redirect_to_otp_step(user)

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["title"] = _("登录")
        context["next"] = safe_next_path(
            self.request.POST.get("next") or self.request.GET.get("next")
        )
        return context


class PendingOTPMixin(AdminContextMixin):
    """验证 / 绑定页公共前置：必须先通过密码校验，且按绑定状态分流到正确的页面。"""

    form_class = OTPTokenForm
    pending_user: User
    # 本页面要求的绑定状态：验证页要求已绑定，绑定页要求未绑定。
    requires_bound: bool

    def dispatch(self, request, *args, **kwargs):
        if request.user.is_authenticated:
            return redirect("admin:index")
        pending_user = get_pending_user(request)
        if pending_user is None:
            return redirect("users:login")
        if pending_user.has_totp != self.requires_bound:
            return redirect_to_otp_step(pending_user)
        self.pending_user = pending_user
        return super().dispatch(request, *args, **kwargs)

    def token_error(self, form):
        form.add_error("token", _("两步验证码无效或已使用，请等待下一个验证码后重试。"))
        return self.form_invalid(form)


class OTPVerifyView(PendingOTPMixin, FormView):
    template_name = "auth/otp_verify.html"
    requires_bound = True

    def form_valid(self, form):
        if not verify_totp(self.pending_user.pk, form.cleaned_data["token"]):
            return self.token_error(form)
        return complete_login(self.request, self.pending_user)

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["title"] = _("两步验证")
        return context


class OTPSetupView(PendingOTPMixin, FormView):
    template_name = "auth/otp_setup.html"
    requires_bound = False

    def form_valid(self, form):
        secret = get_setup_secret(self.request)
        if not bind_totp(self.pending_user.pk, secret, form.cleaned_data["token"]):
            return self.token_error(form)
        return complete_login(self.request, self.pending_user)

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        secret = get_setup_secret(self.request)
        context["title"] = _("绑定两步验证")
        context["otp_secret"] = secret
        context["otp_qr_data_url"] = build_qr_data_url(
            build_provisioning_uri(self.pending_user, secret)
        )
        return context
