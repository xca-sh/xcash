"""core app 仅保留后台看板、系统初始化入口与系统级运行对象。"""

from decimal import Decimal

from django.core.cache import cache
from django.core.exceptions import ValidationError
from django.core.validators import MinValueValidator
from django.db import IntegrityError
from django.db import models
from django.db import transaction
from django.utils.translation import gettext_lazy as _

SYSTEM_SETTINGS_CACHE_KEY = "core:system_settings:singleton"


# 链扫描周期默认值（秒），也是链循环读不到参数时的等待秒数。
DEFAULT_SCAN_INTERVAL_SECONDS = 8
# 扫描周期 × 空闲放慢倍率的上限（秒）。chain-runner 每轮推进一次 last_scanned_at，两次推进
# 相隔「等待 + 轮询 20s + 派发 20s + 扫描 40s 预算」，最坏约 120s + 80s，仍低于
# core.monitoring.SCAN_STALL_ALERT_AFTER_SECONDS 默认的 300s，空闲放慢不会被误报为扫描停滞。
MAX_SCAN_WAIT_SECONDS = 120


class SystemSettings(models.Model):
    """系统级运行参数中心。

    第一性原则：只有“上线后可能调整、且不属于密钥/部署机密”的运行参数，
    才应该进入后台由超管维护。
    """

    singleton_key = models.PositiveSmallIntegerField(
        _("单例键"),
        default=1,
        unique=True,
        editable=False,
    )
    admin_session_timeout_minutes = models.PositiveIntegerField(
        _("后台会话超时(分钟)"),
        default=10,
        validators=[MinValueValidator(1)],
        help_text=_("管理员登录后台后，超过该时间无操作需重新登录。"),
    )
    webhook_delivery_max_retries = models.PositiveIntegerField(
        _("Webhook 最大重试次数"),
        default=5,
        validators=[MinValueValidator(1)],
        help_text=_("单个 Webhook 事件最多自动重试的次数。"),
    )
    webhook_delivery_max_backoff_seconds = models.PositiveIntegerField(
        _("Webhook 最大退避秒数"),
        default=120,
        validators=[MinValueValidator(1)],
        help_text=_("Webhook 自动重试的指数退避上限秒数。"),
    )
    webhook_event_timeout_minutes = models.PositiveIntegerField(
        _("Webhook 堆积超时(分钟)"),
        default=15,
        validators=[MinValueValidator(1)],
        help_text=_("待投递 Webhook 事件超过该时间仍未送达时，进入异常巡检。"),
    )
    # 归集延迟按链类型分开：EVM 默认 60 分钟，在到账时效和批量归集之间折中；
    # Tron 归集一次能量/带宽成本高，长延迟把同槽位多笔到账批量摊薄成本。
    # 两者都只影响「确认后等多久再聚合归集」，不影响是否归集。
    evm_vault_slot_collect_delay_minutes = models.PositiveIntegerField(
        _("EVM VaultSlot 归集延迟(分钟)"),
        default=60,
        validators=[MinValueValidator(0)],
        help_text=_(
            "EVM 到账确认后等待该时间再聚合归集，期间同槽位同币种不重复创建归集计划。"
            "EVM 默认 60 分钟，兼顾到账归集时效和同槽位批量归集。"
        ),
    )
    tron_vault_slot_collect_delay_minutes = models.PositiveIntegerField(
        _("Tron VaultSlot 归集延迟(分钟)"),
        default=360,
        validators=[MinValueValidator(0)],
        help_text=_(
            "Tron 到账确认后等待该时间再聚合归集，期间同槽位同币种不重复创建归集计划。"
            "Tron 归集成本高，默认长延迟批量摊薄。"
        ),
    )
    crypto_price_max_age_seconds = models.PositiveIntegerField(
        _("行情价格最长可用时长(秒)"),
        default=900,
        help_text=_(
            "价格距上次成功刷新超过该时长即视为失效，该币暂时退出按法币计价的支付，"
            "避免行情源中断期间继续按过期汇率收款。0 表示不校验（行情源长期不可用时应急用）。"
        ),
    )
    vault_slot_collect_min_worth_usd = models.DecimalField(
        _("VaultSlot 最小归集价值(USD)"),
        max_digits=16,
        decimal_places=6,
        default=Decimal("1"),
        validators=[MinValueValidator(Decimal("0"))],
        help_text=_(
            "归集计划到期执行时，槽位该币种余额价值低于该阈值则放弃本次归集"
            "（粉尘归集 gas 必亏；后续入账使总额达标后会再次调度）。0 表示不限制。"
        ),
    )
    invoice_vault_slot_limit_per_project_chain = models.PositiveIntegerField(
        _("账单 VaultSlot 单项目单链上限"),
        default=100,
        validators=[MinValueValidator(1)],
        help_text=_(
            "单个项目在单条链上最多可创建的账单收款 VaultSlot 数量。"
            "达到上限后仍可复用已有可用槽位，但不再创建新槽位。"
        ),
    )
    differ_recipient_address_limit_per_project = models.PositiveIntegerField(
        _("钱包直收地址单项目上限"),
        default=10,
        validators=[MinValueValidator(1)],
        help_text=_(
            "单个项目最多可添加的钱包直收地址数量（含已停用地址）。"
            "直收地址登记无需所有权证明，上限用于限制单个项目引入扫链匹配的外部地址数量。"
        ),
    )
    # 链扫描节奏，所有链共用。每轮都扫到链头，扫描节奏只决定「多久能发现入账」这一时间
    # 维度，与各链出块快慢无关。每轮的节点调用次数基本固定、与新块数无关，调用量只取决于
    # 扫得多勤；而需要快速扫描的只有「有人在等付款」的时候（判据见
    # chains.models.Chain.has_pending_scan_activity），其余时间按倍率放慢只会让充值识别
    # 晚一些，不会漏块。
    scan_interval_seconds = models.PositiveSmallIntegerField(
        _("链扫描周期(秒)"),
        default=DEFAULT_SCAN_INTERVAL_SECONDS,
        validators=[MinValueValidator(1)],
        help_text=_("每条链两次扫描之间的等待秒数，决定付款多快被发现；所有链共用。"),
    )
    idle_scan_multiplier = models.DecimalField(
        _("空闲扫描放慢倍率"),
        max_digits=3,
        decimal_places=1,
        default=Decimal("1.0"),
        validators=[MinValueValidator(Decimal("1.0"))],
        help_text=_(
            "某条链没有待支付账单、也没有确认中的入账时，它的扫描周期乘以此倍率，"
            "以减少节点调用；付款人选择该链支付时立即恢复。1 表示不放慢。"
        ),
    )
    quicknode_misttrack_endpoint_url = models.URLField(
        _("QuickNode MistTrack Endpoint"),
        blank=True,
        default="",
        help_text=_(
            "开通了 MistTrack Address Risk Scores add-on 的 QuickNode endpoint URL；"
            "留空则不做 AML 查询。"
        ),
    )
    created_by = models.ForeignKey(
        "users.User",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="created_system_settings",
        verbose_name=_("创建人"),
    )
    updated_by = models.ForeignKey(
        "users.User",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="updated_system_settings",
        verbose_name=_("更新人"),
    )
    created_at = models.DateTimeField(_("创建时间"), auto_now_add=True)
    updated_at = models.DateTimeField(_("更新时间"), auto_now=True)

    class Meta:
        verbose_name = _("系统运行参数")
        verbose_name_plural = verbose_name

    def __str__(self):
        return str(_("系统运行参数"))

    def save(self, *args, **kwargs):
        # 强制收口为单例记录，避免后台误建第二份配置导致读取口径分叉。
        self.singleton_key = 1
        super().save(*args, **kwargs)
        # 必须等事务提交后再失效缓存。全局 ATOMIC_REQUESTS=True 下，admin 保存请求
        # 的事务要到响应阶段才提交；若在事务内删除，删除与 COMMIT 之间的窗口里任何
        # 并发读者（webhook 调度每 15s 一次、每个后台请求都会读）都会 cache miss，
        # 从库里读到未提交前的旧行，再以 timeout=None 永久写回——新配置提交后永远
        # 读不到，界面却显示保存成功，且没有 TTL 能自愈。
        transaction.on_commit(lambda: cache.delete(SYSTEM_SETTINGS_CACHE_KEY))

    def delete(self, *args, **kwargs):
        raise RuntimeError("系统运行参数不允许删除")

    def clean(self):
        super().clean()
        # 字段级校验失败时值可能为空，交给字段错误提示即可。
        if self.scan_interval_seconds is None or self.idle_scan_multiplier is None:
            return
        idle_wait = self.scan_interval_seconds * self.idle_scan_multiplier
        if idle_wait > MAX_SCAN_WAIT_SECONDS:
            raise ValidationError(
                {
                    "idle_scan_multiplier": _(
                        "链扫描周期 × 空闲扫描放慢倍率不能超过 %(max)d 秒，当前为 %(value)s 秒。"
                    )
                    % {"max": MAX_SCAN_WAIT_SECONDS, "value": idle_wait}
                }
            )


class SystemWallet(models.Model):
    """全平台唯一系统热钱包归属声明。

    Wallet 负责助记词托管与地址派生；
    """

    singleton_key = models.PositiveSmallIntegerField(
        _("单例键"),
        default=1,
        unique=True,
        editable=False,
    )
    wallet = models.OneToOneField(
        "chains.Wallet",
        on_delete=models.PROTECT,
        related_name="system_wallet",
        verbose_name=_("系统热钱包"),
        help_text=_("用于平台基础设施交易，例如统一部署 VaultSlot 合约。"),
    )
    created_at = models.DateTimeField(_("创建时间"), auto_now_add=True)
    updated_at = models.DateTimeField(_("更新时间"), auto_now=True)

    class Meta:
        verbose_name = _("系统热钱包")
        verbose_name_plural = verbose_name

    def __str__(self):
        return str(_("系统热钱包"))  # noqa

    def save(self, *args, **kwargs):
        # 强制收口为单例记录，避免系统热钱包入口分叉。
        self.singleton_key = 1
        super().save(*args, **kwargs)

    @classmethod
    def get_current(cls) -> "SystemWallet":
        system_wallet = cls.objects.select_related("wallet").order_by("pk").first()
        if system_wallet is not None:
            return system_wallet

        # 经外键元数据取 chains.Wallet：core.models 是依赖最底层的平台模型，
        # 不能反向 import 链引擎；这条依赖本就由 wallet 外键在模型层声明。
        wallet_model = cls._meta.get_field("wallet").related_model

        try:
            with transaction.atomic():
                # Wallet.generate() 在主系统内部生成并加密助记词，密钥材料不出系统。
                wallet = wallet_model.generate()
                return cls.objects.create(wallet=wallet)
        except IntegrityError:
            return cls.objects.select_related("wallet").get(singleton_key=1)

    def delete(self, *args, **kwargs):
        raise RuntimeError("系统热钱包不允许删除")
