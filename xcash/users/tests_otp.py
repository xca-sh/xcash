from datetime import timedelta
from unittest.mock import patch

import pyotp
from django.contrib.admin.sites import site as admin_site
from django.core.management import call_command
from django.test import Client
from django.test import RequestFactory
from django.test import TestCase
from django.test import override_settings
from django.urls import reverse
from django.utils import timezone
from django_smart_ratelimit.backends import get_backend

from users.admin import UserAdmin
from users.models import User
from users.otp import SETUP_SECRET_SESSION_KEY
from users.otp import decrypt_totp_secret
from users.otp import encrypt_totp_secret
from users.otp import generate_totp_secret
from users.testing import force_login_with_otp

PASSWORD = "secret-password"
CLIENT_IPS = [f"10.9.0.{i}" for i in range(1, 7)]


def reset_ratelimit(*keys: str) -> None:
    # 限流计数存在 Redis，不随测试事务回滚；--create-db 后用户 id 会复用，
    # 不清掉的话上一轮测试留下的计数会让本轮用例随机 429。
    backend = get_backend()
    for key in keys:
        backend.reset(key)


def make_staff(username: str, *, secret: str | None = None, **extra) -> User:
    user = User.objects.create_user(
        username=username, password=PASSWORD, is_staff=True, **extra
    )
    if secret:
        user.totp_secret_encrypted = encrypt_totp_secret(secret)
        user.save(update_fields=["totp_secret_encrypted"])
    reset_ratelimit(f"admin-otp:user:{user.pk}")
    return user


def code_at(secret: str, when) -> str:
    return pyotp.TOTP(secret).at(when)


@override_settings(ALLOWED_HOSTS=["testserver"])
class AdminOTPLoginTests(TestCase):
    def setUp(self):
        reset_ratelimit(*(f"admin-login:ip:{ip}" for ip in CLIENT_IPS))
        self.client = Client(REMOTE_ADDR="10.9.0.1")
        self.admin_index = reverse("admin:index")
        self.changelist = reverse("admin:users_user_changelist")

    def password_login(self, user: User, next_path: str = "/"):
        return self.client.post(
            f"/login?next={next_path}",
            {"username": user.username, "password": PASSWORD},
        )

    def assert_anonymous_on_admin(self):
        response = self.client.get(self.admin_index)
        self.assertEqual(response.status_code, 302)
        self.assertNotEqual(response["Location"], self.admin_index)

    # ---- 已绑定用户：验证页 ----

    def test_password_alone_does_not_create_admin_session(self):
        user = make_staff("bound-a", secret=generate_totp_secret())

        response = self.password_login(user)

        self.assertRedirects(
            response, reverse("users:otp_verify"), fetch_redirect_response=False
        )
        self.assertNotIn("_auth_user_id", self.client.session)
        self.assert_anonymous_on_admin()

    def test_wrong_code_is_rejected(self):
        secret = generate_totp_secret()
        user = make_staff("bound-b", secret=secret)
        self.password_login(user)
        now = timezone.now()
        wrong = f"{(int(code_at(secret, now)) + 1) % 1_000_000:06d}"

        with patch("users.otp.timezone.now", return_value=now):
            response = self.client.post(reverse("users:otp_verify"), {"token": wrong})

        self.assertEqual(response.status_code, 200)
        self.assertNotIn("_auth_user_id", self.client.session)

    def test_correct_code_completes_login_and_honors_next(self):
        secret = generate_totp_secret()
        user = make_staff("bound-c", secret=secret)
        self.password_login(user, next_path=self.changelist)
        now = timezone.now()

        with patch("users.otp.timezone.now", return_value=now):
            response = self.client.post(
                reverse("users:otp_verify"), {"token": code_at(secret, now)}
            )

        self.assertRedirects(response, self.changelist, fetch_redirect_response=False)
        self.assertEqual(self.client.get(self.admin_index).status_code, 200)

    def test_code_cannot_be_replayed_in_same_window(self):
        secret = generate_totp_secret()
        user = make_staff("bound-d", secret=secret)
        now = timezone.now()
        token = code_at(secret, now)

        with patch("users.otp.timezone.now", return_value=now):
            self.password_login(user)
            first = self.client.post(reverse("users:otp_verify"), {"token": token})
            self.assertEqual(first.status_code, 302)

            # 另一个客户端（比如截获了验证码的攻击者）在同一窗口内重放。
            self.client = Client(REMOTE_ADDR="10.9.0.2")
            self.password_login(user)
            replay = self.client.post(reverse("users:otp_verify"), {"token": token})

        self.assertEqual(replay.status_code, 200)
        self.assertNotIn("_auth_user_id", self.client.session)

    def test_older_window_code_rejected_after_newer_used(self):
        secret = generate_totp_secret()
        user = make_staff("bound-e", secret=secret)
        now = timezone.now()

        with patch("users.otp.timezone.now", return_value=now):
            self.password_login(user)
            self.client.post(
                reverse("users:otp_verify"), {"token": code_at(secret, now)}
            )
            self.client = Client(REMOTE_ADDR="10.9.0.3")
            self.password_login(user)
            # 上一个时间步的码仍在 ±1 漂移窗口内，但早于已用时间步，必须拒绝。
            stale = code_at(secret, now - timedelta(seconds=30))
            response = self.client.post(reverse("users:otp_verify"), {"token": stale})

        self.assertEqual(response.status_code, 200)
        self.assertNotIn("_auth_user_id", self.client.session)

    def test_otp_page_requires_password_step(self):
        response = self.client.get(reverse("users:otp_verify"))
        self.assertRedirects(
            response, reverse("users:login"), fetch_redirect_response=False
        )

    def test_otp_verify_is_rate_limited_per_user(self):
        secret = generate_totp_secret()
        user = make_staff("bound-f", secret=secret)
        self.password_login(user)
        now = timezone.now()
        wrong = f"{(int(code_at(secret, now)) + 1) % 1_000_000:06d}"

        with patch("users.otp.timezone.now", return_value=now):
            for _ in range(20):
                self.client.post(reverse("users:otp_verify"), {"token": wrong})
            # 换 IP、换会话重新过密码校验，仍落在同一个用户桶里。
            self.client = Client(REMOTE_ADDR="10.9.0.4")
            self.password_login(user)
            response = self.client.post(
                reverse("users:otp_verify"), {"token": code_at(secret, now)}
            )

        self.assertEqual(response.status_code, 429)
        self.assertNotIn("_auth_user_id", self.client.session)

    # ---- 未绑定用户：两步验证可选 ----

    def test_unbound_user_logs_in_with_password_only(self):
        user = make_staff("unbound-a")

        response = self.password_login(user, next_path=self.changelist)

        self.assertRedirects(response, self.changelist, fetch_redirect_response=False)
        self.assertEqual(self.client.get(self.admin_index).status_code, 200)
        # 未绑定用户没有验证页可走。
        self.assertRedirects(
            self.client.get(reverse("users:otp_verify")),
            self.admin_index,
            fetch_redirect_response=False,
        )

    def test_setup_requires_login(self):
        response = self.client.get(reverse("users:otp_setup"))

        self.assertEqual(response.status_code, 302)
        self.assertTrue(response["Location"].startswith(reverse("users:login")))

    def test_setup_binds_secret_and_keeps_current_session(self):
        user = make_staff("unbound-b")
        self.password_login(user)
        # 绑定前就已登录的另一个会话，绑定后必须被降级。
        other = Client(REMOTE_ADDR="10.9.0.2")
        other.force_login(user)
        self.assertEqual(self.client.get(reverse("users:otp_setup")).status_code, 200)
        secret = self.client.session[SETUP_SECRET_SESSION_KEY]
        now = timezone.now()

        with patch("users.otp.timezone.now", return_value=now):
            bad = self.client.post(reverse("users:otp_setup"), {"token": "000000"})
            if bad.status_code == 302:  # 极小概率撞上正确码
                self.skipTest("random code collided")
            user.refresh_from_db()
            self.assertFalse(user.has_totp)

            response = self.client.post(
                reverse("users:otp_setup"), {"token": code_at(secret, now)}
            )

        self.assertRedirects(response, self.admin_index, fetch_redirect_response=False)
        user.refresh_from_db()
        self.assertEqual(decrypt_totp_secret(user.totp_secret_encrypted), secret)
        self.assertNotIn(secret, user.totp_secret_encrypted)
        self.assertEqual(self.client.get(self.admin_index).status_code, 200)
        self.assertRedirects(
            other.get(self.admin_index),
            reverse("users:otp_verify"),
            fetch_redirect_response=False,
        )

    def test_bound_user_needs_otp_on_next_login(self):
        user = make_staff("unbound-c")
        self.password_login(user)
        self.client.get(reverse("users:otp_setup"))
        secret = self.client.session[SETUP_SECRET_SESSION_KEY]
        now = timezone.now()
        token = code_at(secret, now)

        with patch("users.otp.timezone.now", return_value=now):
            self.client.post(reverse("users:otp_setup"), {"token": token})
            self.client = Client(REMOTE_ADDR="10.9.0.5")
            login = self.password_login(user)
            # 绑定用过的码不能紧接着拿去验证页重放。
            replay = self.client.post(reverse("users:otp_verify"), {"token": token})

        self.assertRedirects(
            login, reverse("users:otp_verify"), fetch_redirect_response=False
        )
        self.assertEqual(replay.status_code, 200)
        self.assertNotIn("_auth_user_id", self.client.session)

    def test_bound_user_cannot_rebind_via_setup(self):
        secret = generate_totp_secret()
        user = make_staff("bound-g", secret=secret)
        force_login_with_otp(self.client, user)
        attacker_secret = generate_totp_secret()
        session = self.client.session
        session[SETUP_SECRET_SESSION_KEY] = attacker_secret
        session.save()
        now = timezone.now()

        self.assertTrue(
            self.client.get(reverse("users:otp_setup")).context["otp_bound"]
        )
        with patch("users.otp.timezone.now", return_value=now):
            self.client.post(
                reverse("users:otp_setup"), {"token": code_at(attacker_secret, now)}
            )

        user.refresh_from_db()
        self.assertEqual(decrypt_totp_secret(user.totp_secret_encrypted), secret)

    # ---- 中间件：绕过本流程得到的登录态 ----

    def test_session_without_otp_is_downgraded(self):
        """模拟 admin 自带登录视图得到的仅密码会话。"""
        user = make_staff("legacy-a", secret=generate_totp_secret())
        self.client.force_login(user)

        response = self.client.get(self.changelist)

        self.assertRedirects(
            response, reverse("users:otp_verify"), fetch_redirect_response=False
        )
        self.assertNotIn("_auth_user_id", self.client.session)
        self.assert_anonymous_on_admin()

    def test_reset_falls_back_to_password_only(self):
        user = make_staff("reset-a", secret=generate_totp_secret())
        force_login_with_otp(self.client, user)

        call_command("reset_totp", user.username)

        user.refresh_from_db()
        self.assertFalse(user.has_totp)
        self.assertIsNone(user.totp_last_used_step)
        self.client = Client(REMOTE_ADDR="10.9.0.3")
        response = self.password_login(user, next_path=self.admin_index)
        self.assertRedirects(response, self.admin_index, fetch_redirect_response=False)
        self.assertEqual(self.client.get(self.admin_index).status_code, 200)


class ResetTotpAdminActionTests(TestCase):
    def actions_for(self, user: User) -> dict:
        request = RequestFactory().get(reverse("admin:users_user_changelist"))
        request.user = user
        return UserAdmin(User, admin_site).get_actions(request)

    def test_only_superuser_can_reset(self):
        staff = make_staff("plain-staff")
        superuser = User.objects.create_superuser(username="root", password=PASSWORD)

        self.assertNotIn("reset_totp_action", self.actions_for(staff))
        self.assertIn("reset_totp_action", self.actions_for(superuser))

    def test_action_clears_secret(self):
        superuser = User.objects.create_superuser(username="root2", password=PASSWORD)
        target = make_staff("target", secret=generate_totp_secret())
        force_login_with_otp(self.client, superuser)

        response = self.client.post(
            reverse("admin:users_user_changelist"),
            {"action": "reset_totp_action", "_selected_action": [target.pk]},
            REMOTE_ADDR="10.9.0.6",
        )

        self.assertEqual(response.status_code, 302)
        target.refresh_from_db()
        self.assertFalse(target.has_totp)
