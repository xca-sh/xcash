"""chains 引擎的扩展点注册表。

chains 是链引擎内核：扫描、确认、VaultSlot、链上任务都在这里编排。它不应该知道
具体有哪些链族实现（evm / tron），也不应该知道哪些业务在消费入账（invoices /
deposits）。这些上层模块在各自 AppConfig.ready() 里把实现登记到这里，chains 只
面向本模块定义的契约调用，依赖方向因此始终是「上层 → chains」（由 import-linter
的分层契约锁定，见 pyproject.toml 的 [tool.importlinter]）。

四类扩展点：
- 链族 ChainFamily：链适配器、VaultSlot 后端，以及链循环每轮的扫描、终局轮询与派发三步。
  新增链族 = 新建 app 并登记，不改 chains。
- 入账业务处理器 TransferHandler：把一笔外部入账匹配为某类业务，确认后推进该业务。
- 收款地址来源 RecipientAddressSource：VaultSlot 之外、扫描器也必须识别的业务收款地址，
  以及这些地址上哪些入账值得落库（由登记方按业务判定）。
- 待付款判定 AwaitingPaymentCheck：某条链上是否有付款人正在等待付款被识别（如未过期的
  待支付账单）。链循环据此决定按正常间隔扫描还是空闲放慢，见 Chain.current_scan_wait_seconds。

登记只发生在进程启动的 ready() 阶段，之后只读，因此不需要加锁。
"""

from __future__ import annotations

from collections.abc import Callable
from collections.abc import Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING
from typing import Any
from typing import Protocol

from django.core.exceptions import ImproperlyConfigured

from chains.constants import BURN_ADDRESSES

if TYPE_CHECKING:
    from datetime import datetime
    from decimal import Decimal

    from chains.adapters import AdapterInterface
    from chains.constants import VaultSlotContractAddresses
    from chains.models import Chain
    from chains.models import Transfer
    from chains.models import TxTask
    from chains.models import VaultSlot


class VaultSlotBackend(Protocol):
    """链族 VaultSlot 后端契约，evm.vault_slots / tron.vault_slots 模块按此实现。"""

    def contract_addresses(self, chain: Chain) -> VaultSlotContractAddresses: ...

    def predict_address(self, *, chain: Chain, vault: str, salt: bytes) -> str: ...

    def is_deployed_on_chain(self, *, chain: Chain, address: str) -> bool: ...

    def collect_token_address(self, *, crypto: Any, chain: Chain) -> str: ...

    def record_external_deploy(self, *, slot: VaultSlot, tx_hash: str) -> None: ...

    def create_deploy_tx_task(self, *, slot: VaultSlot) -> TxTask: ...

    def estimate_collect_gas(
        self, *, chain: Chain, crypto: Any, slot: VaultSlot
    ) -> int | None: ...

    def create_collect_tx_task(
        self,
        *,
        chain: Chain,
        crypto: Any,
        slot: VaultSlot,
        collect_gas_hint: int | None = None,
    ) -> TxTask: ...


@dataclass(frozen=True, kw_only=True)
class ChainFamily:
    """一个链族（同一套地址格式、交易模型与合约部署方式的链集合）的实现。"""

    chain_type: str
    # 登记类而非实例：沿用原 AdapterFactory 每次调用新建实例的语义，避免跨调用共享状态。
    adapter_class: type[AdapterInterface]
    vault_slot_backend: VaultSlotBackend
    # 以下三步由 chains.runner 的按链常驻循环每轮依次调用，参数均为 (chain, deadline)；
    # deadline 是本步截止时刻（monotonic），只在单元之间检查，语义见 chains.scanning。
    # 扫描本链一轮入账；RPC 失败自行记录后返回。
    scan_round: Callable[[Chain, float], None]
    # 轮询本链在途主动交易的链上终局，必要时重播。
    poll_round: Callable[[Chain, float], None]
    # 派发本链待发的主动交易。
    dispatch_round: Callable[[Chain, float], None]


@dataclass(frozen=True, kw_only=True)
class TransferHandler:
    """一类业务对链上入账的处理契约。

    - try_match：尝试把外部入账匹配为本业务，匹配成功返回 True（并自行完成归类落库）。
    - try_match_initial_native_balance：VaultSlot 部署时合约内已有原生币余额，这笔
      「初始余额入账」由槽位用途对应的业务认领，签名为 (transfer, *, slot, payment_datetime)。
    - confirm：入账达到确认深度后推进业务（账单完成、充值记账等）。

    三个回调都必须在调用时再解析业务服务（写成模块级函数而非持有方法引用），
    否则测试对服务方法的 patch 不会生效。
    """

    transfer_type: str
    vault_slot_usage: str
    # 外部入账按此升序逐一尝试匹配，先匹配者胜；同一地址理论上只属于一类业务，
    # 顺序只在地址冲突的异常场景下决定归属，因此必须显式声明而不能依赖 app 加载顺序。
    match_order: int
    try_match: Callable[[Transfer], bool]
    try_match_initial_native_balance: Callable[..., bool]
    confirm: Callable[[Transfer], Any]


@dataclass(frozen=True, kw_only=True)
class RecipientTransferCandidate:
    """扫描器交给业务收款地址来源判定的一笔入账候选（收款方已命中某个业务收款地址）。"""

    to_address: str
    crypto_id: int
    amount: Decimal
    tx_hash: str
    # 区块时间按需解析：EVM 日志不带区块时间，解析要多一次 RPC，只在判定确实需要时调用。
    occurred_at: Callable[[], datetime]


@dataclass(frozen=True, kw_only=True)
class RecipientAddressSource:
    """VaultSlot 之外的业务收款地址来源。

    - match_addresses：(*, chain, candidates) -> set[str]，候选地址中属于本来源的部分，
      扫描器据此做第一道按地址的粗筛。
    - accept_transfers：(*, chain, transfers) -> set[int]，收款方命中业务地址的入账候选中
      应当落库的下标。业务收款地址不是系统派生的 VaultSlot，地址上的转入大多与本系统
      无关，落库与否必须由登记它的业务按入账本身判定，否则会被高频地址放大。
    """

    name: str
    match_addresses: Callable[..., set[str]]
    accept_transfers: Callable[..., set[int]]


@dataclass(frozen=True, kw_only=True)
class AwaitingPaymentCheck:
    """业务向链循环声明「这条链上有人在等付款」。

    - has_awaiting_payment：(chain) -> bool。只要返回 True，该链就按正常扫描间隔运行；
      全部登记方都返回 False 时链循环才按空闲倍率放慢。判定要轻（每轮一次 EXISTS 查询）。
    """

    name: str
    has_awaiting_payment: Callable[[Chain], bool]


_chain_families: dict[str, ChainFamily] = {}
_transfer_handlers: dict[str, TransferHandler] = {}
_recipient_address_sources: dict[str, RecipientAddressSource] = {}
_awaiting_payment_checks: dict[str, AwaitingPaymentCheck] = {}


def register_entry(registry: dict, key: str, entry: Any, *, kind: str) -> None:
    """登记一个扩展实现；同一 key 重复登记必须是同一实现（ready 可能被重复调用）。"""
    existing = registry.get(key)
    if existing is not None and existing != entry:
        raise ImproperlyConfigured(f"{kind} {key!r} 被重复登记且实现不一致")
    registry[key] = entry


def register_chain_family(family: ChainFamily) -> None:
    register_entry(_chain_families, str(family.chain_type), family, kind="链族")


def get_chain_family(chain_type: str) -> ChainFamily:
    try:
        return _chain_families[str(chain_type)]
    except KeyError:
        raise ValueError(f"未登记的链类型: {chain_type}") from None


def register_transfer_handler(handler: TransferHandler) -> None:
    register_entry(
        _transfer_handlers, str(handler.transfer_type), handler, kind="入账业务处理器"
    )


def registered_transfer_types() -> set[str]:
    return set(_transfer_handlers)


def transfer_handlers_in_match_order() -> list[TransferHandler]:
    return sorted(_transfer_handlers.values(), key=lambda handler: handler.match_order)


def require_transfer_handler(transfer_type: str) -> TransferHandler:
    """按业务归类取处理器；已归类却无处理器说明启动装配缺失，必须抛错而非静默跳过。"""
    try:
        return _transfer_handlers[str(transfer_type)]
    except KeyError:
        raise ImproperlyConfigured(
            f"入账归类 {transfer_type!r} 没有登记业务处理器"
        ) from None


def require_transfer_handler_for_vault_slot_usage(usage: str) -> TransferHandler:
    for handler in _transfer_handlers.values():
        if str(handler.vault_slot_usage) == str(usage):
            return handler
    raise ImproperlyConfigured(f"VaultSlot 用途 {usage!r} 没有登记业务处理器")


def register_recipient_address_source(source: RecipientAddressSource) -> None:
    register_entry(_recipient_address_sources, source.name, source, kind="收款地址来源")


def match_recipient_addresses(*, chain: Chain, candidates: set[str]) -> set[str]:
    """返回候选地址中属于任一已登记业务收款地址来源的部分。

    销毁地址（零地址、0x…dEaD）恒不参与匹配：转入它们是代币销毁而非付款。即使存量
    数据里有销毁地址被登记为收款地址（校验收紧前写入），也不会把全网销毁扫描成入账。
    """
    candidates = candidates - BURN_ADDRESSES
    if not candidates:
        return set()
    matched: set[str] = set()
    for source in _recipient_address_sources.values():
        matched |= source.match_addresses(chain=chain, candidates=candidates)
    return matched


def accept_recipient_transfers(
    *, chain: Chain, transfers: Sequence[RecipientTransferCandidate]
) -> set[int]:
    """收款方命中业务收款地址的入账候选，返回至少一个来源认可落库的下标。"""
    if not transfers:
        return set()
    accepted: set[int] = set()
    for source in _recipient_address_sources.values():
        accepted |= source.accept_transfers(chain=chain, transfers=transfers)
    return accepted


def register_awaiting_payment_check(check: AwaitingPaymentCheck) -> None:
    register_entry(_awaiting_payment_checks, check.name, check, kind="待付款判定")


def chain_has_awaiting_payment(chain: Chain) -> bool:
    """任一登记方认为本链有人在等付款即返回 True。"""
    return any(
        check.has_awaiting_payment(chain) for check in _awaiting_payment_checks.values()
    )
