from django import forms
from django.contrib import admin
from django.contrib import messages
from django.db.models import F
from django.utils.translation import gettext_lazy as _
from unfold.contrib.filters.admin import ChoicesDropdownFilter
from unfold.contrib.filters.admin import RangeDateTimeFilter
from unfold.contrib.filters.admin import RelatedDropdownFilter
from unfold.decorators import display

from chains.models import Address
from chains.models import Chain
from chains.models import ChainType
from chains.models import DepositVaultSlot
from chains.models import InvoiceVaultSlot
from chains.models import Transfer
from chains.models import TransferStatus
from chains.models import TransferType
from chains.models import TxTask
from chains.models import TxTaskStatus
from chains.models import VaultSlotBalance
from chains.models import VaultSlotCollectSchedule
from chains.models import VaultSlotUsage
from chains.models import Wallet
from chains.unmatched_dust import unmatched_dust_q
from chains.vault_slots import disable_chain_auto_collect
from chains.vault_slots import enable_chain_auto_collect
from common import admin_display as fmt
from common.admin import ModelAdmin
from common.admin import ReadOnlyModelAdmin
from common.admin import TabularInline

# Register your models here.

# 上链任务状态在 TxTask / EvmTxTask / TronTxTask 三处后台展示，
# 集中定义配色，避免同一状态在不同页面出现不同颜色。
TX_TASK_STATUS_LABELS = {
    TxTaskStatus.QUEUED: "warning",
    TxTaskStatus.SUBMITTED: "info",
    TxTaskStatus.SUCCEEDED: "success",
    TxTaskStatus.FAILED: "danger",
}


class ChainAdminForm(forms.ModelForm):
    class Meta:
        model = Chain
        fields = "__all__"  # noqa: DJ007


# 扫描位点落后链头的积压判据，EVM 与 Tron 共用同一套分级与配色。
SCAN_LAG_MINOR_BLOCKS = 16
SCAN_LAG_SEVERE_BLOCKS = 128

SCAN_LAG_LABELS = {
    "normal": "success",
    "minor": "warning",
    "severe": "danger",
}


def scan_lag_state(gap: int) -> tuple[str, str]:
    """把落后区块数映射为展示用的积压级别。"""
    if gap >= SCAN_LAG_SEVERE_BLOCKS:
        return ("severe", _("严重"))
    if gap >= SCAN_LAG_MINOR_BLOCKS:
        return ("minor", _("轻微"))
    return ("normal", _("正常"))


SCANNER_STATE_LABELS = {
    **SCAN_LAG_LABELS,
    "missing": "info",
    "paused": "warning",
    "error": "danger",
}


@admin.register(Chain)
class ChainAdmin(ModelAdmin):
    form = ChainAdminForm
    ordering = ("-created_at",)
    list_display = (
        "display_identity",
        "native_coin_display",
        "display_latest_block",
        "display_scanner_state",
        "display_scanned_block",
        "display_scan_gap",
        "display_auto_collect",
        "active",
    )
    list_editable = ("active",)
    list_filter = ("active", "is_testnet", "scan_enabled")
    search_fields = ("code",)
    search_help_text = _("支持按链代码搜索")
    actions = (
        "enable_selected_scanners",
        "disable_selected_scanners",
        "sync_selected_to_latest",
        "enable_selected_auto_collect",
        "disable_selected_auto_collect",
    )
    readonly_fields = (
        "display_auto_collect_text",
        "display_scanner_state_text",
        "display_scanned_block",
        "display_latest_block",
        "display_scan_gap",
        "display_scanner_error",
        "display_scanner_error_at",
    )

    def save_model(self, request, obj, form, change):
        # 扫描器在后台持续推进 latest_block_number 与 scan_* 字段；整行 save 会把本次
        # 请求读到的旧值写回，回退扫描位点或撤销刚执行的启停。编辑时只写表单字段。
        if change:
            obj.save(update_fields=form.changed_data)
            return
        super().save_model(request, obj, form, change)

    def has_manage_scanner_permission(self, request) -> bool:
        # 启停/追平扫描直接改动资金入账的扫描位点：暂停会停止充值/归集确认入账，
        # 「追平到最新区块」会把位点直接跳到链头、跳过区间内的充值永久漏账（位点单调
        # 前进、无回补机制）。属系统级治理操作，收口到超管，不能靠 change 权限放行，
        # 与 chains.requeue / SystemSettings 口径一致。
        return bool(request.user.is_active and request.user.is_superuser)

    @admin.action(
        description=_("启用所选链的扫描"),
        permissions=["manage_scanner"],
    )
    def enable_selected_scanners(self, request, queryset) -> None:
        updated_count = queryset.update(scan_enabled=True)
        self.message_user(
            request,
            _("已启用 %(count)d 条链的扫描") % {"count": updated_count},
            level=messages.SUCCESS,
        )

    @admin.action(
        description=_("暂停所选链的扫描"),
        permissions=["manage_scanner"],
    )
    def disable_selected_scanners(self, request, queryset) -> None:
        updated_count = queryset.update(scan_enabled=False)
        self.message_user(
            request,
            _("已暂停 %(count)d 条链的扫描") % {"count": updated_count},
            level=messages.SUCCESS,
        )

    @admin.action(
        description=_("扫描位点追平到最新区块"),
        permissions=["manage_scanner"],
    )
    def sync_selected_to_latest(self, request, queryset) -> None:
        # 以扫描器最近一轮刷新的链高为准：它不会超过真实链头，追平后不会多跳区块。
        updated_count = queryset.update(
            scan_cursor_block=F("latest_block_number"),
            scan_last_error="",
            scan_last_error_at=None,
        )
        self.message_user(
            request,
            _("已将 %(count)d 条链的扫描位点追平到最新区块") % {"count": updated_count},
            level=messages.SUCCESS,
        )

    @admin.action(
        description=_("开启所选链的平台自动归集"),
        permissions=["manage_scanner"],
    )
    def enable_selected_auto_collect(self, request, queryset) -> None:
        chains = list(queryset)
        for chain in chains:
            enable_chain_auto_collect(chain)
        self.message_user(
            request,
            _("已开启 %(count)d 条链的平台自动归集") % {"count": len(chains)},
            level=messages.SUCCESS,
        )

    @admin.action(
        description=_("关闭所选链的平台自动归集"),
        permissions=["manage_scanner"],
    )
    def disable_selected_auto_collect(self, request, queryset) -> None:
        # 关闭后平台热钱包不再代付本链部署 / 归集，商户在商户中心用自己的钱包操作；
        # 同时终止已排队未广播的 Tron 任务，见 disable_chain_auto_collect。
        chains = list(queryset)
        cancelled = sum(disable_chain_auto_collect(chain) for chain in chains)
        self.message_user(
            request,
            _("已关闭 %(count)d 条链的平台自动归集，终止未广播任务 %(cancelled)d 笔")
            % {"count": len(chains), "cancelled": cancelled},
            level=messages.SUCCESS,
        )

    @display(
        description=_("平台自动归集"),
        ordering="auto_collect_enabled",
        label={"on": "success", "off": "warning"},
    )
    def display_auto_collect(self, obj: Chain) -> tuple:
        if obj.auto_collect_enabled:
            return ("on", _("开启"))
        return ("off", _("商户手动"))

    @display(description=_("平台自动归集"))
    def display_auto_collect_text(self, obj: Chain) -> str:
        return self.display_auto_collect(obj)[1]

    @staticmethod
    def scan_gap(obj: Chain) -> int:
        return max(obj.latest_block_number - obj.scan_cursor_block, 0)

    @display(description=_("链"), ordering="code", header=True)
    def display_identity(self, obj: Chain) -> tuple:
        return (obj.name, obj.code)

    @display(description=_("原生币"))
    def native_coin_display(self, obj: Chain) -> str:
        return obj.spec.native_coin_symbol

    @display(description=_("最新区块"), ordering="latest_block_number")
    def display_latest_block(self, obj: Chain):
        return fmt.number(obj.latest_block_number)

    @display(description=_("扫描器"), label=SCANNER_STATE_LABELS)
    def display_scanner_state(self, obj: Chain) -> tuple:
        # 优先级：已暂停 > 未初始化 > 最近报错 > 积压级别，取最需要运维关注的一项。
        if not obj.scan_enabled:
            return ("paused", _("已暂停"))
        if obj.scan_cursor_block == 0:
            return ("missing", _("未初始化"))
        if obj.scan_last_error:
            return ("error", _("异常"))
        return scan_lag_state(self.scan_gap(obj))

    @display(description=_("扫描器"))
    def display_scanner_state_text(self, obj: Chain) -> str:
        # unfold 的 label 只在列表页渲染成标签，详情页只读字段需要纯文本。
        return self.display_scanner_state(obj)[1]

    @display(description=_("已扫描到"), ordering="scan_cursor_block")
    def display_scanned_block(self, obj: Chain):
        return fmt.number(obj.scan_cursor_block)

    @display(description=_("落后区块"))
    def display_scan_gap(self, obj: Chain):
        return fmt.number(self.scan_gap(obj))

    @display(description=_("最近错误"))
    def display_scanner_error(self, obj: Chain):
        return fmt.scroll_box(obj.scan_last_error)

    @display(description=_("最近错误时间"))
    def display_scanner_error_at(self, obj: Chain):
        return obj.scan_last_error_at or fmt.empty()

    base_fieldsets = (
        (
            _("基本信息"),
            {
                "classes": ("tab",),
                "fields": (
                    "code",
                    "sort_order",
                    "active",
                    "display_auto_collect_text",
                ),
                "description": _(
                    "链类型、原生币与区块确认数由链代码对应的内置 spec 决定，不在后台维护。"
                    "平台自动归集在列表页用「开启 / 关闭所选链的平台自动归集」切换：关闭后"
                    "平台热钱包不再代付本链合约部署与归集，由商户在商户中心自行归集。"
                ),
            },
        ),
    )
    evm_fieldsets = (
        (
            "EVM",
            {
                "classes": ("tab",),
                "fields": (
                    "rpc",
                    "evm_log_max_block_range",
                ),
            },
        ),
    )
    tron_fieldsets = (
        (
            "Tron",
            {
                "classes": ("tab",),
                "fields": ("rpc", "tron_api_key"),
                "description": _(
                    "RPC 可留空，默认使用 TronGrid；填写第三方节点地址后改用该节点（须兼容 "
                    "TronGrid HTTP 接口，且同一地址支持 eth_getLogs），且不会向其发送 Tron API Key。启用 Tron 链始终需要"
                    "填写 Tron API Key。"
                ),
            },
        ),
    )
    # 新建时链类型未定，两类链的字段放在同一分组：rpc 为共用字段，分两组会渲染出
    # 两个同名输入框，提交时后一个的空值会覆盖前一个。
    new_chain_fieldsets = (
        (
            "EVM / Tron",
            {
                "classes": ("tab",),
                "fields": ("rpc", "evm_log_max_block_range", "tron_api_key"),
            },
        ),
    )
    scanner_fieldsets = (
        (
            _("扫描器"),
            {
                "classes": ("tab",),
                "fields": (
                    "display_scanner_state_text",
                    "display_scanned_block",
                    "display_latest_block",
                    "display_scan_gap",
                    "display_scanner_error",
                    "display_scanner_error_at",
                ),
                "description": _(
                    "扫描位点单调前进且没有回补机制：把位点直接推到链头会永久跳过区间内的"
                    "充值，仅在明确知道后果时使用「扫描位点追平到最新区块」。"
                ),
            },
        ),
    )

    def get_fieldsets(self, request, obj=None):
        if obj is None:
            return (
                *self.base_fieldsets,
                *self.new_chain_fieldsets,
            )
        if obj.type == ChainType.EVM:
            return (*self.base_fieldsets, *self.evm_fieldsets, *self.scanner_fieldsets)
        if obj.type == ChainType.TRON:
            return (
                *self.base_fieldsets,
                *self.tron_fieldsets,
                *self.scanner_fieldsets,
            )
        return self.base_fieldsets


@admin.register(Wallet)
class WalletAdmin(ReadOnlyModelAdmin):
    # 助记词密文永远不进后台；这里只暴露钱包与其派生地址的对应关系。
    list_display = ("__str__", "display_address_count")
    ordering = ("-pk",)
    fields = ("__str__",)

    def get_queryset(self, request):
        from django.db.models import Count

        return super().get_queryset(request).annotate(address_total=Count("address"))

    @display(description=_("派生地址数"), ordering="address_total")
    def display_address_count(self, obj: Wallet):
        return fmt.number(obj.address_total)


@admin.register(Address)
class AddressAdmin(ReadOnlyModelAdmin):
    ordering = ("-created_at",)
    list_select_related = ("wallet",)
    list_display = (
        "display_address",
        "display_usage",
        "chain_type",
        "bip44_account",
        "address_index",
        "created_at",
    )
    list_filter = (
        ("usage", ChoicesDropdownFilter),
        ("chain_type", ChoicesDropdownFilter),
    )
    search_fields = ("address",)
    search_help_text = _("支持按地址搜索")
    readonly_fields = (
        "display_full_address",
        "wallet",
        "usage",
        "chain_type",
        "bip44_account",
        "address_index",
        "created_at",
    )
    fields = readonly_fields

    @display(description=_("地址"), ordering="address")
    def display_address(self, obj: Address):
        return fmt.truncated(obj.address)

    @display(description=_("地址"))
    def display_full_address(self, obj: Address):
        return fmt.mono(obj.address)

    @display(description=_("用途"), ordering="usage", label=True)
    def display_usage(self, obj: Address):
        return obj.get_usage_display()


class TransferDustFilter(admin.SimpleListFilter):
    """按未归类粉尘筛选，判据与每日粉尘清理任务一致（见 chains.unmatched_dust）。"""

    title = _("未归类粉尘")
    parameter_name = "dust"

    def lookups(self, request, model_admin):
        return (
            ("hide", _("隐藏粉尘")),
            ("only", _("仅看粉尘")),
        )

    def queryset(self, request, queryset):
        if self.value() == "hide":
            return queryset.exclude(unmatched_dust_q())
        if self.value() == "only":
            return queryset.filter(unmatched_dust_q())
        return queryset


@admin.register(Transfer)
class TransferAdmin(ReadOnlyModelAdmin):
    date_hierarchy = "datetime"
    ordering = ("-timestamp",)
    list_select_related = ("chain", "crypto")
    list_filter_sheet = False
    search_fields = ("hash", "from_address", "to_address")
    search_help_text = _("支持按交易哈希、付款地址或收款地址搜索")
    list_filter = (
        ("status", ChoicesDropdownFilter),
        ("type", ChoicesDropdownFilter),
        TransferDustFilter,
        ("chain", RelatedDropdownFilter),
        ("crypto", RelatedDropdownFilter),
        ("datetime", RangeDateTimeFilter),
    )
    readonly_fields = (
        "display_crypto",
        "display_chain",
        "display_full_hash",
        "display_full_block_hash",
        "display_from_address",
        "display_to_address",
        "display_amount",
    )

    list_display = (
        "display_hash",
        "display_route",
        "display_amount",
        "display_chain",
        "display_type",
        "display_status",
        "block",
        "datetime",
    )

    fieldsets = (
        (
            _("转账"),
            {
                "classes": ("tab",),
                "fields": (
                    "display_full_hash",
                    "display_chain",
                    "display_crypto",
                    "display_amount",
                    "value",
                    "type",
                    "status",
                    "confirm_mode",
                ),
            },
        ),
        (
            _("收付双方"),
            {
                "classes": ("tab",),
                "fields": (
                    "display_from_address",
                    "display_to_address",
                ),
            },
        ),
        (
            _("链上位置"),
            {
                "classes": ("tab",),
                "fields": (
                    "block",
                    "display_full_block_hash",
                    "event_index",
                    "datetime",
                    "timestamp",
                    "processed_at",
                ),
            },
        ),
    )

    @display(description=_("交易哈希"), ordering="hash")
    def display_hash(self, obj: Transfer):
        return fmt.truncated(obj.hash)

    @display(description=_("付款 → 收款"))
    def display_route(self, obj: Transfer):
        # 付款方与收款方成对阅读才有意义，合并成一列的两行，省掉一列横向空间。
        return fmt.stacked(
            fmt.truncated(obj.from_address),
            fmt.truncated(obj.to_address),
        )

    @display(description=_("数量"), ordering="amount")
    def display_amount(self, obj: Transfer):
        return fmt.number(obj.amount, unit=obj.crypto.symbol)

    @display(description=_("加密货币"))
    def display_crypto(self, obj: Transfer):
        return obj.crypto.symbol

    @display(description=_("链"), ordering="chain__code")
    def display_chain(self, obj: Transfer):
        return obj.chain.name

    @display(description=_("付款地址"))
    def display_from_address(self, obj: Transfer):
        return fmt.mono(obj.from_address)

    @display(description=_("收款地址"))
    def display_to_address(self, obj: Transfer):
        return fmt.mono(obj.to_address)

    @display(description=_("交易哈希"))
    def display_full_hash(self, obj: Transfer):
        return fmt.mono(obj.hash)

    @display(description=_("区块哈希"))
    def display_full_block_hash(self, obj: Transfer):
        return fmt.mono(obj.block_hash)

    @display(
        description=_("归属"),
        ordering="type",
        label={
            TransferType.Unmatched: "",
            TransferType.Invoice: "primary",
            TransferType.Deposit: "info",
        },
    )
    def display_type(self, obj: Transfer):
        return (obj.type, obj.get_type_display())

    @display(
        description=_("状态"),
        ordering="status",
        label={
            TransferStatus.CONFIRMING: "info",
            TransferStatus.CONFIRMED: "success",
        },
    )
    def display_status(self, instance: Transfer):
        return (instance.status, instance.get_status_display())


@admin.register(TxTask)
class TxTaskAdmin(ReadOnlyModelAdmin):
    # TxTask 是跨链统一锚点；后台只做观察与排障，禁止人工修改，避免写入非法的 status 状态。
    date_hierarchy = "created_at"
    ordering = ("-created_at",)
    list_display = (
        "display_tx_hash",
        "display_tx_type",
        "display_chain",
        "display_sender",
        "display_status",
        "created_at",
        "updated_at",
    )
    list_filter = (
        ("status", ChoicesDropdownFilter),
        ("tx_type", ChoicesDropdownFilter),
        ("chain", RelatedDropdownFilter),
        ("created_at", RangeDateTimeFilter),
    )
    list_select_related = ("sender", "chain")
    search_fields = ("tx_hash", "sender__address")
    search_help_text = _("支持按交易哈希或发送地址搜索")
    readonly_fields = (
        "display_full_tx_hash",
        "display_chain",
        "display_full_sender",
        "tx_type",
        "status",
        "created_at",
        "updated_at",
    )
    fields = readonly_fields

    @display(description=_("发送地址"), ordering="sender__address")
    def display_sender(self, obj: TxTask):
        return fmt.truncated(obj.sender.address)

    @display(description=_("发送地址"))
    def display_full_sender(self, obj: TxTask):
        return fmt.mono(obj.sender.address)

    @display(description=_("网络"), ordering="chain__code")
    def display_chain(self, obj: TxTask):
        return obj.chain

    @display(description=_("类型"), ordering="tx_type", label=True)
    def display_tx_type(self, obj: TxTask):
        return obj.get_tx_type_display()

    @display(description=_("交易哈希"), ordering="tx_hash")
    def display_tx_hash(self, obj: TxTask):
        return fmt.truncated(obj.tx_hash)

    @display(description=_("交易哈希"))
    def display_full_tx_hash(self, obj: TxTask):
        return fmt.mono(obj.tx_hash)

    @display(description=_("状态"), ordering="status", label=TX_TASK_STATUS_LABELS)
    def display_status(self, instance: TxTask):
        # TxTask.display_status 直接取单枚举 status 的展示文案，
        # 这里沿用同一来源避免后台与业务代码的展示口径漂移。
        return (instance.status, instance.display_status)


class VaultSlotCollectScheduleInline(TabularInline):
    model = VaultSlotCollectSchedule
    extra = 0
    can_delete = False
    tab = True
    show_count = True
    show_title = False
    per_page = 10
    verbose_name = _("归集计划")
    verbose_name_plural = _("归集计划")
    fields = ("crypto", "due_at", "tx_task", "created_at", "updated_at")
    readonly_fields = fields
    ordering = ("-created_at",)

    def has_add_permission(self, request, obj=None):
        return False

    def get_queryset(self, request):
        return super().get_queryset(request).select_related("crypto", "tx_task")


class VaultSlotBalanceInline(TabularInline):
    model = VaultSlotBalance
    extra = 0
    can_delete = False
    tab = True
    show_count = True
    show_title = False
    verbose_name = _("余额快照")
    verbose_name_plural = _("余额快照")
    ordering = ("-pk",)
    fields = (
        "crypto",
        "amount",
        "worth",
        "synced_block_number",
        "synced_at",
        "updated_at",
    )
    readonly_fields = fields

    def has_add_permission(self, request, obj=None):
        return False

    def get_queryset(self, request):
        return super().get_queryset(request).select_related("crypto")


class VaultSlotAdminBase(ReadOnlyModelAdmin):
    inlines = (VaultSlotBalanceInline, VaultSlotCollectScheduleInline)
    date_hierarchy = "created_at"
    ordering = ("-created_at",)
    list_filter = (
        ("chain", RelatedDropdownFilter),
        "is_deployed",
        "has_received",
        ("created_at", RangeDateTimeFilter),
    )
    readonly_fields = (
        "project",
        "customer",
        "invoice_index",
        "chain",
        "display_full_address",
        "display_salt",
        "deploy_tx_task",
        "is_deployed",
        "has_received",
        "created_at",
    )
    usage = None

    @display(description=_("收款地址"), ordering="address")
    def display_address(self, obj):
        return fmt.truncated(obj.address)

    @display(description=_("收款地址"))
    def display_full_address(self, obj):
        return fmt.mono(obj.address)

    @display(description="CREATE2 Salt")
    def display_salt(self, obj):
        # salt 是 BinaryField，直接渲染会得到 memoryview 字面量，统一转成十六进制。
        return fmt.mono(bytes(obj.salt).hex()) if obj.salt else fmt.empty()

    @display(
        description=_("部署"),
        ordering="is_deployed",
        label={"deployed": "success", "pending": "warning"},
    )
    def display_deploy_state(self, obj):
        return (
            ("deployed", _("已部署")) if obj.is_deployed else ("pending", _("未部署"))
        )

    @display(
        description=_("收款"),
        ordering="has_received",
        label={"received": "success", "empty": ""},
    )
    def display_received_state(self, obj):
        return ("received", _("有过入账")) if obj.has_received else ("empty", _("空"))

    def get_queryset(self, request):
        qs = (
            super()
            .get_queryset(request)
            .select_related("chain", "customer", "project", "deploy_tx_task")
        )
        return qs.filter(usage=self.usage)


@admin.register(DepositVaultSlot)
class DepositVaultSlotAdmin(VaultSlotAdminBase):
    list_display = (
        "display_address",
        "customer",
        "project",
        "chain",
        "display_deploy_state",
        "display_received_state",
        "created_at",
    )
    search_fields = ("customer__uid", "project__name", "address")
    search_help_text = _("支持按客户 UID、项目名称或合约地址搜索")
    usage = VaultSlotUsage.DEPOSIT
    fieldsets = (
        (
            _("归属"),
            {
                "classes": ("tab",),
                "fields": ("project", "customer", "chain", "created_at"),
            },
        ),
        (
            _("合约"),
            {
                "classes": ("tab",),
                "fields": (
                    "display_full_address",
                    "display_salt",
                    "is_deployed",
                    "has_received",
                    "deploy_tx_task",
                ),
            },
        ),
    )


@admin.register(InvoiceVaultSlot)
class InvoiceVaultSlotAdmin(VaultSlotAdminBase):
    list_display = (
        "display_address",
        "project",
        "invoice_index",
        "chain",
        "display_deploy_state",
        "display_received_state",
        "created_at",
    )
    search_fields = ("project__name", "address")
    search_help_text = _("支持按项目名称或合约地址搜索")
    usage = VaultSlotUsage.INVOICE
    fieldsets = (
        (
            _("归属"),
            {
                "classes": ("tab",),
                "fields": ("project", "invoice_index", "chain", "created_at"),
            },
        ),
        (
            _("合约"),
            {
                "classes": ("tab",),
                "fields": (
                    "display_full_address",
                    "display_salt",
                    "is_deployed",
                    "has_received",
                    "deploy_tx_task",
                ),
            },
        ),
    )


@admin.register(VaultSlotCollectSchedule)
class VaultSlotCollectScheduleAdmin(ReadOnlyModelAdmin):
    actions = ("requeue_failed_collect_schedules",)
    date_hierarchy = "due_at"
    ordering = ("-created_at",)
    list_display = (
        "display_slot_address",
        "chain",
        "crypto",
        "due_at",
        "display_progress",
        "created_at",
    )
    list_filter = (
        ("chain", RelatedDropdownFilter),
        ("crypto", RelatedDropdownFilter),
        ("due_at", RangeDateTimeFilter),
    )
    search_fields = ("vault_slot__address", "tx_task__tx_hash")
    search_help_text = _("支持按收款合约地址或归集交易哈希搜索")
    list_select_related = ("vault_slot", "chain", "crypto", "tx_task")
    readonly_fields = (
        "chain",
        "vault_slot",
        "crypto",
        "due_at",
        "tx_task",
        "display_progress_text",
        "created_at",
        "updated_at",
    )
    fields = readonly_fields

    @display(description=_("收款合约"), ordering="vault_slot__address")
    def display_slot_address(self, obj: VaultSlotCollectSchedule):
        return fmt.truncated(obj.vault_slot.address)

    @display(
        description=_("进度"),
        label={
            "pending": "warning",
            "queued": "warning",
            "submitted": "info",
            "succeeded": "success",
            "failed": "danger",
        },
    )
    def display_progress(self, obj: VaultSlotCollectSchedule):
        # 归集计划本身没有状态字段：未派生 TxTask 即「等待窗口到期」，
        # 已派生则直接透传链上任务状态，避免运维再点进 TxTask 才知道结果。
        if obj.tx_task is None:
            return ("pending", _("待到期"))
        return (obj.tx_task.status, obj.tx_task.get_status_display())

    @display(description=_("进度"))
    def display_progress_text(self, obj: VaultSlotCollectSchedule):
        # 详情页不能复用带 label 的 display：unfold 的标签渲染只作用于列表页，
        # 放进 fieldsets 会把 (value, text) 元组原样打印出来。
        if obj.tx_task is None:
            return _("待到期")
        return obj.tx_task.get_status_display()

    def has_requeue_permission(self, request):
        # 重新排队失败归集会新建 pending 计划并触发链上归集交易、消耗热钱包 gas，
        # 属资金治理操作。ReadOnlyModelAdmin 已禁掉 change/add/delete，view 是所有
        # 查看者的基线权限；若用 view 放行等于把动钱动作开放给只读审计员，故收口到
        # 超管，与 SystemSettings / SystemWallet 等系统级治理入口口径一致。
        return bool(request.user.is_active and request.user.is_superuser)

    @admin.action(description=_("重新排队失败的归集计划"), permissions=["requeue"])
    def requeue_failed_collect_schedules(self, request, queryset):
        requeued_count = 0
        skipped_count = 0
        for schedule in queryset.select_related(
            "chain", "crypto", "vault_slot", "tx_task"
        ):
            pending_schedule = schedule.requeue_failed_collect()
            if pending_schedule is None:
                skipped_count += 1
                continue
            requeued_count += 1

        level = messages.WARNING if skipped_count else messages.SUCCESS
        self.message_user(
            request,
            _("已重新排队 %(requeued)d 个失败归集计划，跳过 %(skipped)d 个非失败计划。")
            % {"requeued": requeued_count, "skipped": skipped_count},
            level=level,
        )
