from django.contrib.auth.models import AbstractUser
from django.db import models
from django.utils.translation import gettext_lazy as _

from users.managers import UserManager


class User(AbstractUser):
    # 认证主标识从邮箱切换为用户名，避免业务账号体系继续强依赖邮件能力。
    username = models.CharField(
        _("用户名"),
        max_length=150,
        unique=True,
        error_messages={
            "unique": _("此用户名已被使用."),
        },
    )
    first_name = None
    last_name = None
    # 后台账号体系不再保留邮箱字段；这里显式置空，避免继续继承 AbstractUser.email。
    email = None

    # 后台登录两步验证（TOTP）。密钥用钱包主密钥经 HKDF 域分离后 AES-GCM 加密入库，
    # 页面与日志只出现密文；空串表示未绑定，下次登录会被强制进入绑定页。
    totp_secret_encrypted = models.TextField(
        _("两步验证密钥（密文）"),
        blank=True,
        default="",
        db_default="",
        editable=False,
    )
    # 最近一次被接受的 TOTP 时间步（unix 时间 // 30）。只接受严格更大的时间步，
    # 同一窗口内已用过的验证码无法重放。
    totp_last_used_step = models.BigIntegerField(
        _("最近使用的两步验证时间步"), null=True, blank=True, editable=False
    )

    USERNAME_FIELD = "username"
    REQUIRED_FIELDS = []
    objects = UserManager()  # 使用自定义管理器

    def get_full_name(self):
        # 修复：admin 侧边栏会调用 get_full_name；当前模型已移除 first_name/last_name，需稳定回退到 username。
        return self.username or ""

    def get_short_name(self):
        # 修复：与 get_full_name 保持同一回退策略，避免头像首字母和用户名称展示继续读到无效字段。
        return self.username or ""

    @property
    def has_totp(self) -> bool:
        return bool(self.totp_secret_encrypted)
