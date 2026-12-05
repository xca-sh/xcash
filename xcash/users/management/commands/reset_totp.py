from django.core.management.base import BaseCommand
from django.core.management.base import CommandError

from users.models import User
from users.otp import reset_totp


class Command(BaseCommand):
    help = (
        "重置指定后台用户的两步验证（丢失验证器时的运维兜底），该用户恢复为仅凭密码登录"
    )

    def add_arguments(self, parser):
        parser.add_argument("username", help="要重置两步验证的用户名")

    def handle(self, *args, **options):
        username = options["username"]
        user = User.objects.filter(username=username).first()
        if user is None:
            raise CommandError(f"用户不存在：{username}")
        reset_totp(user)
        self.stdout.write(
            self.style.SUCCESS(f"已重置 {username} 的两步验证，已恢复为仅凭密码登录。")
        )
