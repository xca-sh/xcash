import secrets
from decimal import ROUND_UP
from decimal import Decimal
from typing import TYPE_CHECKING

import structlog
from django.core.exceptions import ValidationError
from django.db import IntegrityError
from django.db import models
from django.db import transaction as db_transaction
from django.db.models import Exists
from django.db.models import Max
from django.db.models import OuterRef
from django.db.models import Q
from django.utils import timezone
from django.utils.translation import gettext_lazy as _
from web3 import Web3

from common.tron_codec import TronAddressCodec

logger = structlog.get_logger()


from chains.constants import BURN_ADDRESSES
from chains.models import ChainType
from chains.models import VaultSlot
from chains.models import VaultSlotUsage
from chains.wakeup import notify_chain_awaiting_payment
from common.fields import AddressField
from common.fields import SysNoField
from common.utils.math import round_decimal
from currencies.service import FiatService
from projects.models import InvoiceReceivingMode
from projects.models import Project

from .exceptions import InvoiceAllocationError
from .exceptions import InvoiceStatusError

if TYPE_CHECKING:
    from chains.models import Chain
    from currencies.models import Crypto


class InvoiceStatus(models.TextChoices):
    WAITING = "waiting", _("待支付")
    COMPLETED = "completed", _("已完成")
    EXPIRED = "expired", _("已超时")


class InvoiceProtocol(models.TextChoices):
    NATIVE = "native", _("Xcash 原生")
    EPAY_V1 = "epay_v1", _("EPay V1")


class DifferRecipientAddress(models.Model):
    """项目在指定链类型下用于钱包直收的外部收款地址。"""

    project = models.ForeignKey(
        "projects.Project",
        on_delete=models.CASCADE,
        related_name="differ_recipient_addresses",
        verbose_name=_("项目"),
    )
    chain_type = models.CharField(
        _("链类型"),
        choices=ChainType,
        max_length=16,
        db_index=True,
    )
    address = AddressField(
        _("地址"),
        unique=True,
        # 地址全局唯一（跨项目），默认文案“具有 地址 的 钱包直收地址 已存在”不可读，改为面向商户的提示。
        error_messages={"unique": _("该地址已被添加为钱包直收地址，不能重复添加")},
    )
    active = models.BooleanField(_("启用"), default=True)
    sort_order = models.PositiveIntegerField(_("排序序号"), default=0)
    created_at = models.DateTimeField(_("创建时间"), auto_now_add=True)

    class Meta:
        ordering = ("sort_order", "pk")
        verbose_name = _("钱包直收地址")
        verbose_name_plural = verbose_name

    def __str__(self):
        return self.address

    # 账单支付指引按地址字符串引用本行，扫描也只识别现存行的地址：改地址、链类型或
    # 归属项目，会让引用旧值的未完结账单收不到款。因此创建后只允许改启用状态与排序，
    # 要换地址就新增一条，再删除旧地址。
    IMMUTABLE_FIELDS = ("project_id", "chain_type", "address")

    @db_transaction.atomic
    def save(self, *args, **kwargs):
        if self._state.adding:
            # 新增时先锁住所属项目行，再在 full_clean 里按项目计数校验数量上限：
            # 同一项目的并发新增在此串行，不会出现两个请求都看到“未满”而同时插入超限。
            Project.objects.select_for_update().filter(pk=self.project_id).exists()
        self.full_clean()
        return super().save(*args, **kwargs)

    @db_transaction.atomic
    def delete(self, *args, **kwargs):
        # 先锁住本行再检查：账单分配钱包直收地址时会锁定候选地址行，二者串行后，
        # 不会出现“检查时没有未完结账单、删除前又被分配了新账单”的竞态。
        DifferRecipientAddress.objects.select_for_update().filter(pk=self.pk).exists()
        if self.has_unfinished_invoices():
            raise ValidationError(
                _("该地址仍有未完结的账单，请先停用，待账单完结后再删除")
            )
        return super().delete(*args, **kwargs)

    def has_unfinished_invoices(self) -> bool:
        """是否仍有账单以本地址为当前支付指引且未完结。

        未完结指：待支付（含已观察到付款、等待区块确认），或已过期但已绑定链上付款
        （确认后仍会转为已完成）。地址删除后扫描不再识别它的入账，这些账单的付款将
        无法入账。
        """
        return Invoice.objects.filter(
            unfinished_invoice_q(),
            project_id=self.project_id,
            chain__type=self.chain_type,
            pay_address=self.address,
        ).exists()

    def clean(self) -> None:
        super().clean()
        self.validate_immutable_fields()
        if self.chain_type == ChainType.EVM and not Web3.is_checksum_address(
            self.address
        ):
            raise ValidationError(
                {"address": _("EVM 钱包直收地址必须是 checksum 地址")}
            )
        if self.chain_type == ChainType.TRON and not TronAddressCodec.is_valid_base58(
            self.address
        ):
            raise ValidationError({"address": _("Tron 钱包直收地址必须是 Base58 地址")})
        if self.address in BURN_ADDRESSES:
            # 销毁地址格式合法（checksum / Base58 均通过），但转入即销毁，不可能收款；
            # 登记后链上每笔代币销毁都会被扫描成入账。
            raise ValidationError({"address": _("钱包直收地址不能是销毁地址")})
        if Project.objects.filter(
            Q(evm_vault=self.address) | Q(tron_vault=self.address)
        ).exists():
            raise ValidationError({"address": _("钱包直收地址已被收款归集地址占用")})
        self.validate_project_limit()

    def validate_project_limit(self) -> None:
        """新增时校验项目的钱包直收地址数量上限（按项目计，含停用地址）。

        直收地址登记无需所有权证明，上限限制单个项目能把多少个外部地址拉进扫链匹配，
        避免登记大量高频转账地址制造垃圾入账。并发安全依赖 save() 先锁项目行再校验。
        """
        if not self._state.adding or self.project_id is None:
            return
        from core.runtime_settings import get_differ_recipient_address_limit_per_project

        limit = get_differ_recipient_address_limit_per_project()
        if (
            DifferRecipientAddress.objects.filter(project_id=self.project_id).count()
            >= limit
        ):
            raise ValidationError(
                {
                    "address": _(
                        "每个项目最多添加 %(limit)s 个钱包直收地址（含已停用地址），请先删除不再使用的地址"
                    )
                    % {"limit": limit}
                }
            )

    def validate_immutable_fields(self) -> None:
        if self._state.adding or self.pk is None:
            return
        stored = (
            DifferRecipientAddress.objects.filter(pk=self.pk)
            .values(*self.IMMUTABLE_FIELDS)
            .first()
        )
        if stored is None:
            return
        errors = {
            field.removesuffix("_id"): _(
                "钱包直收地址创建后不可修改，如需更换请新增地址后删除旧地址"
            )
            for field in self.IMMUTABLE_FIELDS
            if getattr(self, field) != stored[field]
        }
        if errors:
            raise ValidationError(errors)

    @staticmethod
    def matched_addresses_for_candidates(*, chain, candidates: set[str]) -> set[str]:
        """扫链热路径：从候选收款地址中筛出应当入账的钱包直收地址（单条查询）。

        直收地址无所有权证明，只有地址启用且所属项目启用时才参与匹配，停用即停止
        把该地址的链上转入扫描成入账。例外：地址仍是未完结账单的支付指引时（语义同
        has_unfinished_invoices），即使地址或项目已停用也继续匹配，否则已付款的账单
        收不到款。未完结账单以 Exists 子查询表达，避免按地址逐个查询。
        """
        if not candidates:
            return set()
        has_unfinished_invoice = Exists(
            Invoice.objects.filter(
                unfinished_invoice_q(),
                project_id=OuterRef("project_id"),
                chain__type=OuterRef("chain_type"),
                pay_address=OuterRef("address"),
            )
        )
        return set(
            DifferRecipientAddress.objects.filter(
                Q(active=True, project__active=True) | Q(has_unfinished_invoice),
                chain_type=chain.type,
                project__is_test=chain.is_testnet,
                address__in=candidates,
            ).values_list("address", flat=True)
        )

    @staticmethod
    def settleable_transfer_indexes(*, chain, transfers) -> set[int]:
        """扫链热路径：直收地址上的入账候选，只保留可能结算某张账单的那部分（返回下标）。

        直收地址登记无需所有权证明，地址上的转入大多与本系统无关：登记一个交易所热钱包
        就能把它的全部流水引进来，每笔都要落库、入处理队列、轮询确认。直收地址的转入
        唯一的业务用途是结算账单，而 InvoiceService.try_match_invoice 要求同链同币、
        收款地址与 pay_amount 精确相等、账单未绑定其他转账、截止时间不早于区块时间；
        这里在落库前套用同一组判据，对不上的转入不落库。放大上限因此不超过账单数。

        判据只能比 try_match_invoice 宽、不能更窄，否则会漏掉能结算账单的付款：
        - 只判截止时间，不判开始时间；精确的起止窗口仍由 try_match_invoice 判定。
        - 已绑定本笔交易的账单仍算命中，回扫同一笔转账时照常走落库的幂等刷新。
        - 截止时间晚于当前时刻时区块时间必然更早，无需解析；只有账单已过截止（扫描积压
          后追扫）才解析区块时间，EVM 上这是额外一次 RPC，按区块缓存。

        代价：直收地址上付错金额、过期后才付款的转入不再落未归类记录。直收地址是商户
        自有钱包，这些转入商户在钱包里仍可见。
        """
        if not transfers:
            return set()
        rows = (
            Invoice.objects.filter(
                Q(transfer__isnull=True)
                | Q(transfer__hash__in={transfer.tx_hash for transfer in transfers}),
                chain=chain,
                status__in=[InvoiceStatus.WAITING, InvoiceStatus.EXPIRED],
                pay_address__in={transfer.to_address for transfer in transfers},
                crypto_id__in={transfer.crypto_id for transfer in transfers},
                pay_amount__in={transfer.amount for transfer in transfers},
            )
            # 清掉默认排序，否则 created_at 会混进 GROUP BY，聚合失效。
            .order_by()
            .values("pay_address", "crypto_id", "pay_amount")
            .annotate(latest_expires_at=Max("expires_at"))
        )
        # Decimal 按数值判等、哈希，10.05 与 10.050000 是同一个键，与数据库的数值比较一致。
        latest_expires_at = {
            (row["pay_address"], row["crypto_id"], row["pay_amount"]): row[
                "latest_expires_at"
            ]
            for row in rows
        }
        now = timezone.now()
        accepted: set[int] = set()
        for index, transfer in enumerate(transfers):
            expires_at = latest_expires_at.get(
                (transfer.to_address, transfer.crypto_id, transfer.amount)
            )
            if expires_at is None:
                continue
            if expires_at >= now or expires_at >= transfer.occurred_at():
                accepted.add(index)
        return accepted


def unfinished_invoice_q() -> Q:
    """未完结账单：待支付（含已观察到付款、等待确认），或已过期但已绑定链上付款
    （确认后仍会转为已完成）。"""
    return Q(status=InvoiceStatus.WAITING) | Q(
        status=InvoiceStatus.EXPIRED, transfer__isnull=False
    )


class Invoice(models.Model):
    MAX_ALLOCATION_RETRY = 5
    DIFFER_MAX_OFFSET_STEPS = 100

    # 保留类属性别名，使 Invoice.InvoiceAllocationError 继续可用。
    InvoiceAllocationError = InvoiceAllocationError

    project = models.ForeignKey(
        "projects.Project",
        on_delete=models.CASCADE,
        verbose_name=_("项目"),
    )
    sys_no = SysNoField(prefix="INV")

    out_no = models.CharField(
        verbose_name=_("商户单号"),
        db_index=True,
    )
    title = models.CharField(_("标题"))
    # 计价货币恒为法币：FK 到 Fiat 在 DB 层强约束合法币种；收款加密货币由 methods 决定，计价与结算彻底解耦。
    currency = models.ForeignKey(
        "currencies.Fiat",
        on_delete=models.PROTECT,
        verbose_name=_("计价货币"),
    )
    amount = models.DecimalField(
        verbose_name=_("金额"),
        max_digits=32,
        decimal_places=8,
    )
    methods = models.JSONField(
        default=dict,
        verbose_name=_("支持的账单收款方式"),
    )

    crypto = models.ForeignKey(
        "currencies.Crypto",
        on_delete=models.PROTECT,
        blank=True,
        null=True,
        verbose_name=_("加密货币"),
    )
    chain = models.ForeignKey(
        "chains.Chain",
        on_delete=models.CASCADE,
        blank=True,
        null=True,
        verbose_name=_("链"),
    )
    pay_amount = models.DecimalField(
        verbose_name=_("账单收款加密货币数量"),
        max_digits=32,
        decimal_places=8,
        blank=True,
        null=True,
        help_text=_("账单收款加密货币数量"),
    )
    pay_address = AddressField(
        verbose_name=_("账单收款地址"),
        blank=True,
        null=True,
    )

    started_at = models.DateTimeField(_("账单收款开始时间"), auto_now_add=True)
    expires_at = models.DateTimeField(_("账单收款截止时间"))
    notify_url = models.URLField(_("异步通知地址"), blank=True, default="")
    return_url = models.URLField(
        _("账单收款成功后同步跳转地址"), blank=True, default=""
    )
    worth = models.DecimalField(
        _("价值(USD)"),
        max_digits=16,
        decimal_places=6,
        default=0,
    )
    transfer = models.OneToOneField(
        "chains.Transfer",
        on_delete=models.SET_NULL,
        verbose_name=_("链上转账"),
        blank=True,
        null=True,
    )
    status = models.CharField(
        choices=InvoiceStatus,
        default=InvoiceStatus.WAITING,
        verbose_name=_("状态"),
    )
    protocol = models.CharField(
        choices=InvoiceProtocol,
        default=InvoiceProtocol.NATIVE,
        max_length=16,
        db_index=True,
        verbose_name=_("协议"),
    )

    created_at = models.DateTimeField(_("创建时间"), auto_now_add=True)
    updated_at = models.DateTimeField(_("更新时间"), auto_now=True)

    class Meta:
        ordering = ("-created_at",)
        verbose_name = _("账单收款")
        verbose_name_plural = _("账单收款")
        constraints = [
            # 统一采用具名 UniqueConstraint，便于数据库约束报错定位和后续约束扩展。
            models.UniqueConstraint(
                fields=("project", "out_no"),
                name="uniq_invoice_project_out_no",
            ),
            models.UniqueConstraint(
                fields=("crypto", "chain", "pay_address", "pay_amount"),
                condition=Q(status=InvoiceStatus.WAITING),
                name="uniq_invoice_active_payment",
            ),
        ]
        indexes = [
            # 入账撮合、组合占用判断按 pay_address 查 WAITING/EXPIRED 账单，部分唯一约束覆盖不了。
            models.Index(fields=("pay_address",), name="invoice_pay_address_idx"),
            # fallback_invoice_expired 每 15s 按 expires_at 取到期且未绑定转账的待支付账单。
            models.Index(
                fields=("expires_at",),
                condition=Q(status=InvoiceStatus.WAITING, transfer__isnull=True),
                name="invoice_waiting_unpaid_idx",
            ),
        ]

    def __str__(self):
        return f"{self.sys_no}"

    @classmethod
    def available_methods(
        cls,
        project: Project,
    ) -> dict[str, list[str]]:
        """返回项目可用的 crypto→链列表，是账单最终 methods 的唯一生成器。"""
        from projects.service import ProjectService

        allowed = ProjectService.invoice_receivable_methods(project)
        return {symbol: sorted(chain_codes) for symbol, chain_codes in allowed.items()}

    @staticmethod
    def has_awaiting_payment_on(chain: "Chain") -> bool:
        """本链是否有已选定支付方式、尚未付款且未过期的待支付账单。

        已绑定转账的账单处于确认阶段，由链侧「确认中的入账」判据覆盖，这里不必再算；
        带上 transfer 为空的条件也恰好命中 invoice_waiting_unpaid_idx 部分索引。
        """
        return Invoice.objects.filter(
            chain=chain,
            status=InvoiceStatus.WAITING,
            transfer__isnull=True,
            expires_at__gt=timezone.now(),
        ).exists()

    @staticmethod
    def _occupying_invoices(*, crypto: "Crypto", chain: "Chain") -> models.QuerySet:
        # 占用判据与 uniq_invoice_active_payment 约束保持一致——只看 status=WAITING，
        # 不叠加 expires_at 过滤：过期账单要等状态翻成 EXPIRED 才真正释放槽位，否则约束
        # 仍锁着该 (pay_address, pay_amount) 组合，而这里若漏判就会让分配陷入
        # IntegrityError 重试死循环。
        return Invoice.objects.filter(
            crypto=crypto,
            chain=chain,
            status=InvoiceStatus.WAITING,
        )

    def _current_payment_combo_is_occupied(
        self,
        *,
        pay_address: str,
        crypto: "Crypto",
        chain: "Chain",
        crypto_amount: Decimal,
    ) -> bool:
        return (
            self._occupying_invoices(crypto=crypto, chain=chain)
            .filter(pay_address=pay_address, pay_amount=crypto_amount)
            .exists()
        )

    def _allocate_contract_slot(
        self,
        crypto: "Crypto",
        chain: "Chain",
        crypto_amount: Decimal,
    ) -> tuple[str, Decimal]:
        """智能合约收款：选择或创建本次账单可使用的 INVOICE VaultSlot。"""
        from chains.vault_slots import ensure_invoice_address
        from common.permission_check import get_saas_invoice_vault_slot_limit
        from core.runtime_settings import get_invoice_vault_slot_limit_per_project_chain

        vault_address = self.project.vault_address_for_chain_type(chain.type)
        if not vault_address:
            raise self.InvoiceAllocationError(
                f"project={self.project_id}, chain={chain.code} 智能合约收款归集地址未配置"
            )

        # Project 行锁让同一项目的 slot 计数与创建串行化，避免并发请求同时越过上限。
        Project.objects.select_for_update(of=("self",)).only("pk").get(
            pk=self.project_id
        )
        existing_slots = list(
            VaultSlot.objects.select_for_update(of=("self",))
            .filter(
                project=self.project,
                chain=chain,
                usage=VaultSlotUsage.INVOICE,
            )
            .order_by("invoice_index", "pk")
        )
        for slot in existing_slots:
            # 同一个合约收款槽位只在"币种 + 金额"重合且对方仍为 WAITING 时不可复用；
            # 不同金额通常可以复用同一 VaultSlot 地址，因为账单匹配要求 pay_amount
            # 精确相等；未部署 EVM 原生币由 initialNativeBalance 的聚合余额限制单独收紧。
            if self.contract_slot_is_available_for_payment(
                slot=slot,
                crypto=crypto,
                chain=chain,
                crypto_amount=crypto_amount,
            ):
                from chains.vault_slots import enqueue_deploy_if_needed

                # 复用槽位与新建槽位走同一个预部署入口：事务内入队部署调度任务，
                # 不在请求线程里内联链上 RPC（否则节点抖动会把已落库的下单打成 500）。
                enqueue_deploy_if_needed(
                    slot=slot,
                    chain=chain,
                    crypto=crypto,
                )
                return slot.address, crypto_amount

        slot_limit = get_saas_invoice_vault_slot_limit(appid=self.project.appid)
        if slot_limit is None:
            slot_limit = get_invoice_vault_slot_limit_per_project_chain()

        latest_index = existing_slots[-1].invoice_index if existing_slots else None
        invoice_index = 0 if latest_index is None else latest_index + 1
        seen_slot_ids = {slot.pk for slot in existing_slots}
        for _retry in range(self.MAX_ALLOCATION_RETRY):
            if len(existing_slots) >= slot_limit:
                raise self.InvoiceAllocationError(
                    f"project={self.project_id}, chain={chain.code} "
                    f"账单 VaultSlot 数量已达上限({slot_limit})"
                )
            try:
                ensure_invoice_address(
                    project=self.project,
                    chain=chain,
                    invoice_index=invoice_index,
                    crypto=crypto,
                )
            except RuntimeError as exc:
                raise self.InvoiceAllocationError(str(exc)) from exc
            slot = VaultSlot.objects.select_for_update(of=("self",)).get(
                project=self.project,
                chain=chain,
                usage=VaultSlotUsage.INVOICE,
                invoice_index=invoice_index,
            )
            if slot.pk not in seen_slot_ids:
                existing_slots.append(slot)
                seen_slot_ids.add(slot.pk)
            if self.contract_slot_is_available_for_payment(
                slot=slot,
                crypto=crypto,
                chain=chain,
                crypto_amount=crypto_amount,
            ):
                return slot.address, crypto_amount
            invoice_index += 1

        raise self.InvoiceAllocationError(
            f"project={self.project_id}, chain={chain.code} 智能合约收款地址分配冲突"
        )

    def contract_slot_is_available_for_payment(
        self,
        *,
        slot: VaultSlot,
        crypto: "Crypto",
        chain: "Chain",
        crypto_amount: Decimal,
    ) -> bool:
        if self._current_payment_combo_is_occupied(
            pay_address=slot.address,
            crypto=crypto,
            chain=chain,
            crypto_amount=crypto_amount,
        ):
            return False
        return not self.contract_slot_has_unresolved_native_invoice(
            slot=slot,
            crypto=crypto,
            chain=chain,
        )

    def contract_slot_has_unresolved_native_invoice(
        self,
        *,
        slot: VaultSlot,
        crypto: "Crypto",
        chain: "Chain",
    ) -> bool:
        from chains.vault_slots import should_predeploy_on_address_exposure

        if slot.is_deployed:
            return False
        if not should_predeploy_on_address_exposure(chain=chain, crypto=crypto):
            return False
        # 部署前的 initialNativeBalance 只有聚合余额，没有逐笔付款事件。
        # 因此未部署的 EVM 原生币 slot 在部署完成前只能绑定一个未终局账单；
        # EXPIRED 也要挡住，因为用户可能已在过期前付款但尚未被部署事件观测到。
        return (
            Invoice.objects.filter(
                project=self.project,
                crypto=crypto,
                chain=chain,
                pay_address=slot.address,
                status__in=[InvoiceStatus.WAITING, InvoiceStatus.EXPIRED],
            )
            .exclude(pk=self.pk)
            .exists()
        )

    def _allocate_differ_payment(
        self,
        crypto: "Crypto",
        chain: "Chain",
        crypto_amount: Decimal,
    ) -> tuple[str, Decimal]:
        """钱包直收：从项目链类型地址池中分配未被 WAITING 账单占用的金额组合。"""
        from chains.capabilities import ChainProductCapabilityService
        from chains.vault_slots import is_chain_native_crypto

        # 只有本链原生币才受「EOA 收原生能否被观测」约束；ETH 以 BEP20 上架 BSC 是合约币，
        # 靠 Transfer 事件即可观测，不能因 Crypto.is_native 为真被拒。
        is_native = is_chain_native_crypto(chain=chain, crypto=crypto)
        if is_native and not ChainProductCapabilityService.differ_supports_native(
            chain_type=chain.type
        ):
            raise self.InvoiceAllocationError(
                f"project={self.project_id}, chain={chain.code} 钱包直收不支持该链原生币"
            )

        # 尾差步进取币种报价精度 10^scale（约 1 美分的币数量，随币价推算）：
        # 稳定币仍是 0.01，高价币（WBTC/ETH）按其自身精度递增，避免固定 0.01 个币
        # 把应付金额抬高数百上千美元。100 档偏移的溢价上限因此约为 1 美元。
        # crypto_amount 已由 Fiat.to_crypto 按同一 scale 向上取整，这里再取整是兜底：
        # 直接传入更高精度金额时也保证基准落在步进网格上。
        amount_step = Decimal(f"1e{crypto.scale}")
        base_amount = round_decimal(crypto_amount, crypto.scale, rounding=ROUND_UP)
        # 锁定候选地址行，与 DifferRecipientAddress.delete 的行锁互斥，地址不会在分配
        # 途中被删除。同一项目的并发分配会因此短暂串行，锁随本次分配事务释放。
        recipient_addresses = [
            recipient.address
            for recipient in DifferRecipientAddress.objects.select_for_update(
                no_key=True
            )
            .filter(
                project=self.project,
                chain_type=chain.type,
                active=True,
            )
            .order_by("sort_order", "pk")
            .only("address")
        ]
        if recipient_addresses:
            # 一次查出候选区间内已被占用的组合，在内存里挑选，避免地址数 × 偏移档数次查询。
            occupied = set(
                self._occupying_invoices(crypto=crypto, chain=chain)
                .filter(
                    pay_address__in=recipient_addresses,
                    pay_amount__gte=base_amount,
                    pay_amount__lt=base_amount
                    + amount_step * self.DIFFER_MAX_OFFSET_STEPS,
                )
                .values_list("pay_address", "pay_amount")
            )
            # 先偏移后地址：同一档金额先铺满所有启用地址，地址都被占用才加尾差，
            # 地址越多买家越能按原价付款。
            for offset_index in range(self.DIFFER_MAX_OFFSET_STEPS):
                pay_amount = base_amount + amount_step * offset_index
                for address in recipient_addresses:
                    if (address, pay_amount) not in occupied:
                        return address, pay_amount

        raise self.InvoiceAllocationError(
            f"project={self.project_id}, chain_type={chain.type} 钱包直收地址不足"
        )

    def _allocate_payment(
        self,
        crypto: "Crypto",
        chain: "Chain",
        crypto_amount: Decimal,
    ) -> tuple[str, Decimal]:
        from projects.service import ProjectService

        if (
            ProjectService.invoice_receiving_mode_for_chain(
                project=self.project,
                chain=chain,
            )
            == InvoiceReceivingMode.Differ
        ):
            return self._allocate_differ_payment(crypto, chain, crypto_amount)
        return self._allocate_contract_slot(crypto, chain, crypto_amount)

    @db_transaction.atomic
    def select_method(self, crypto: "Crypto", chain: "Chain"):
        available_methods = Invoice.available_methods(self.project)
        if chain.code not in available_methods.get(crypto.symbol, []):
            raise self.InvoiceAllocationError(
                f"project={self.project_id}, crypto={crypto.symbol}, chain={chain.code} 未开放账单收款"
            )

        # 锁账单行的同时刷新，保证同一账单的多次切链/切币只能留下一个当前支付指引。
        self.refresh_from_db(from_queryset=Invoice.objects.select_for_update())

        # 调用方（viewset）的状态预检在锁外，与扫链绑定（try_match_invoice）存在
        # TOCTOU 窗口：预检通过后账单可能已绑定 Transfer 甚至已 COMPLETED。
        # 必须在行锁内以最新提交复核，否则会覆盖已收款账单的支付指引，导致
        # webhook/回调报错币种、归集调度指向错误地址。
        if self.status != InvoiceStatus.WAITING or self.transfer_id is not None:
            raise InvoiceStatusError(
                f"Invoice must be waiting without transfer, {self.sys_no}"
            )
        if self.expires_at < timezone.now():
            raise InvoiceStatusError(f"Invoice expired, {self.sys_no}")

        if (
            self.crypto_id == crypto.id
            and self.chain_id == chain.id
            and self.pay_address
            and self.pay_amount is not None
        ):
            return True

        # currency 已是 Fiat 实例，直接按当前汇率把计价金额换算成目标加密货币数量。
        crypto_amount = FiatService.to_crypto(
            fiat=self.currency, crypto=crypto, amount=self.amount
        )

        detail = (
            f"project={self.project_id}, crypto={crypto.symbol}, chain={chain.code}"
        )

        for _retry in range(self.MAX_ALLOCATION_RETRY):
            try:
                with db_transaction.atomic():
                    pay_address, pay_amount = self._allocate_payment(
                        crypto,
                        chain,
                        crypto_amount,
                    )

                    created_at = timezone.now()
                    self._set_current_payment(
                        crypto=crypto,
                        chain=chain,
                        pay_address=pay_address,
                        pay_amount=pay_amount,
                        started_at=created_at,
                    )
                    return True
            except IntegrityError:
                logger.warning(
                    "Invoice payment allocation conflicted, retrying",
                    detail=detail,
                )
                continue

        raise self.InvoiceAllocationError(f"{detail} (alloc retry exceeded)")

    @property
    def crypto_address(self):
        if self.crypto:
            return self.crypto.address(self.chain)
        return None

    def calculate_worth_usd(self) -> Decimal:
        """账单 worth 表达计价法币面额折 USD 的价值，不随支付币种报价漂移。"""
        return self.amount * self.currency.fiat_price(FiatService.get_by_code("USD"))

    def _set_current_payment(
        self,
        *,
        crypto: "Crypto",
        chain: "Chain",
        pay_address: str,
        pay_amount: Decimal,
        started_at=None,
    ) -> None:
        # Invoice 当前字段就是唯一支付指引；切换支付方式时直接覆盖旧指引。
        updated_values = {
            "crypto_id": crypto.pk,
            "chain_id": chain.pk,
            "pay_address": pay_address,
            "pay_amount": pay_amount,
            "worth": self.calculate_worth_usd(),
            "updated_at": timezone.now(),
        }
        if started_at is not None:
            updated_values["started_at"] = started_at

        Invoice.objects.filter(pk=self.pk).update(**updated_values)
        # 付款人刚选定这条链，付款随时会上链：唤醒该链的扫描循环，空闲放慢中的链立即
        # 恢复正常扫描间隔，首笔付款不必多等一个空闲周期才被识别。
        notify_chain_awaiting_payment(chain.pk)
        self.refresh_from_db()


# 账单、EPay 订单与投递记录的回调地址列宽一致（URLField 默认 200），录入入口以此限长。
CALLBACK_URL_MAX_LENGTH = Invoice._meta.get_field("notify_url").max_length


class EpayMerchant(models.Model):
    # pid 分配策略：从 1688 起步，避免与 EPay 生态中常见的小 pid 撞号；
    # 后续每次自动分配都基于当前最大 pid + 1，单调递增。
    PID_BASELINE = 1688
    # 自动生成的 secret_key 字符串长度，恰好满足 EpayMerchantUpdateSerializer
    # 的 16~128 校验区间下限。
    SECRET_KEY_LENGTH = 16

    project = models.OneToOneField(
        "projects.Project",
        on_delete=models.CASCADE,
        related_name="epay_merchant",
        verbose_name=_("项目"),
    )
    pid = models.PositiveBigIntegerField(_("EPay 商户 ID"), unique=True)
    secret_key = models.CharField(
        _("EPay 密钥"),
        max_length=128,
        help_text=_(
            "EPay 协议签名密钥。建议使用强随机字符串，不要与项目 HMAC 密钥重用。"
        ),
    )
    active = models.BooleanField(_("启用"), default=True)
    created_at = models.DateTimeField(_("创建时间"), auto_now_add=True)
    updated_at = models.DateTimeField(_("更新时间"), auto_now=True)

    class Meta:
        verbose_name = _("EPay 商户")
        verbose_name_plural = verbose_name

    def __str__(self) -> str:
        return f"{self.pid} / {self.project_id}"

    @property
    def signing_key(self) -> str:
        """EPay 协议签名密钥（独立于项目 HMAC 密钥）。"""
        # 纵深防御：即使 admin 表单和 migration 0005 都拦截了空 secret_key，
        # fixtures、bulk_create、test fixture 等仍可能绕过校验直接写入空串。
        # 此处 fail-fast，避免下游用空 KEY 算签名导致任何人都能伪造合法 sign。
        if not self.secret_key:
            raise ValueError(
                f"EpayMerchant(pid={self.pid}) secret_key 为空，"
                "无法用于 EPay 协议签名。"
            )
        return self.secret_key

    @classmethod
    def _generate_secret_key(cls) -> str:
        # token_urlsafe(12) 稳定产出 16 位 base64url 字符串；
        # 加密强度由 secrets 模块保证，无需手工加盐。
        return secrets.token_urlsafe(12)

    @classmethod
    def _allocate_pid(cls) -> int:
        # 表为空 / 最大值仍低于 baseline 时取 baseline，否则单调递增。
        # 调用方负责持有事务锁，避免两个并发请求拿到相同 pid 后再都 INSERT。
        max_pid = cls.objects.aggregate(Max("pid"))["pid__max"]
        if max_pid is None or max_pid < cls.PID_BASELINE:
            return cls.PID_BASELINE
        return max_pid + 1

    @classmethod
    def ensure_for_project(cls, project) -> "EpayMerchant":
        """幂等地为 project 拿到 EpayMerchant：存在则返回，不存在则系统级 lazy 创建。

        商户级配置由系统接管：用户既不指定 pid 也不指定 secret_key，仅能后续
        修改 active / secret_key。并发创建依赖 pid unique 兜底，IntegrityError
        后重试，最多 5 次（实际并发量极低，5 次已足够）。
        """
        existing = cls.objects.filter(project=project).first()
        if existing is not None:
            return existing

        for _attempt in range(5):
            try:
                with db_transaction.atomic():
                    return cls.objects.create(
                        project=project,
                        pid=cls._allocate_pid(),
                        secret_key=cls._generate_secret_key(),
                        active=True,
                    )
            except IntegrityError:
                # 两种可能：(a) pid 与并发请求撞号、(b) 另一个并发请求已为本 project 建好
                # OneToOne。前者重新计算 pid 再尝试；后者直接返回已存在的记录。
                existing = cls.objects.filter(project=project).first()
                if existing is not None:
                    return existing

        raise RuntimeError(
            f"Failed to allocate EpayMerchant for project {project.pk} after retries"
        )


class EpayOrder(models.Model):
    invoice = models.OneToOneField(
        "invoices.Invoice",
        on_delete=models.CASCADE,
        related_name="epay_order",
        verbose_name=_("账单收款"),
    )
    merchant = models.ForeignKey(
        "invoices.EpayMerchant",
        on_delete=models.PROTECT,
        related_name="orders",
        verbose_name=_("EPay 商户"),
    )
    pid = models.CharField(_("EPay 商户 ID"), max_length=32)
    trade_no = models.CharField(_("EPay 平台订单号"), max_length=64, db_index=True)
    out_trade_no = models.CharField(_("商户订单号"), max_length=64, db_index=True)
    type = models.CharField(_("账单收款类型"), max_length=32, blank=True, default="")
    name = models.CharField(_("商品名称"), max_length=128)
    money = models.DecimalField(_("订单金额"), max_digits=32, decimal_places=2)
    notify_url = models.URLField(_("异步通知地址"))
    return_url = models.URLField(_("同步跳转地址"), blank=True, default="")
    param = models.CharField(_("业务扩展参数"), max_length=512, blank=True, default="")
    sign_type = models.CharField(_("签名类型"), max_length=16, default="MD5")
    raw_request = models.JSONField(_("原始请求"), default=dict)
    notify_event = models.OneToOneField(
        "webhooks.WebhookEvent",
        on_delete=models.SET_NULL,
        blank=True,
        null=True,
        related_name="+",
        verbose_name=_("通知事件"),
    )
    created_at = models.DateTimeField(_("创建时间"), auto_now_add=True)
    updated_at = models.DateTimeField(_("更新时间"), auto_now=True)

    class Meta:
        verbose_name = _("EPay 订单")
        verbose_name_plural = verbose_name
        constraints = [
            models.UniqueConstraint(
                fields=("merchant", "out_trade_no"),
                name="uniq_epay_order_merchant_out_trade_no",
            ),
            models.UniqueConstraint(
                fields=("merchant", "trade_no"),
                name="uniq_epay_order_merchant_trade_no",
            ),
        ]

    def __str__(self) -> str:
        return self.trade_no

    def save(self, *args, **kwargs):
        self.clean()
        return super().save(*args, **kwargs)

    def clean(self):
        super().clean()
        errors = {}

        if self.invoice_id and self.merchant_id:
            if self.invoice.project_id != self.merchant.project_id:
                errors["invoice"] = _("账单项目必须与 EPay 商户项目一致。")

        if self.merchant_id and self.pid != str(self.merchant.pid):
            errors["pid"] = _("EPay 商户 ID 必须与所属商户一致。")

        if errors:
            raise ValidationError(errors)
