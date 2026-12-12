from abc import ABC
from abc import abstractmethod
from dataclasses import dataclass
from enum import StrEnum

from chains.models import Chain
from chains.models import Transfer
from chains.registry import get_chain_family
from chains.types import AddressStr
from currencies.models import Crypto


class TxCheckStatus(StrEnum):
    """链上交易结果查询的内存枚举。

    这里只描述“当前查到的交易结果”，不落库，也不参与业务状态机建模。
    SUCCEEDED 表示适配器已查到成功交易结果；需要区块确认窗口的业务必须在调用侧
    另行校验 block_number / block_hash 与 chain.confirm_block_count 后再进入确认态。
    """

    SUCCEEDED = "succeeded"
    FAILED = "failed"
    MISSING = "missing"
    EVENT_MISSING = "event_missing"  # 重组后交易成功，但原入账事件已不存在。


@dataclass(frozen=True)
class TxCheckResult:
    """链上交易状态及 receipt 位置元信息（MISSING 时位置为空）。

    让确认任务能在 reorg 后发现 blockNumber / blockHash 变化并刷新确认起点。
    """

    status: TxCheckStatus
    block_number: int | None = None
    block_hash: str | None = None


TX_MISSING = TxCheckResult(status=TxCheckStatus.MISSING)


class AdapterInterface(ABC):
    """链适配器接口：负责地址验证、余额查询、交易结果查询。

    交易签名与广播逻辑已从 Adapter 层移除，统一由各链专属的 XxxTxTask 模型负责：
    - EVM：evm.EvmTxTask.schedule(intent)
    """

    @abstractmethod
    def validate_address(self, address: AddressStr) -> bool:
        pass

    @abstractmethod
    def is_address(self, chain: Chain, address: AddressStr) -> bool:
        pass

    @abstractmethod
    def is_contract(self, chain: Chain, address: AddressStr) -> bool:
        pass

    @abstractmethod
    def get_balance(self, address: AddressStr, chain: Chain, crypto: Crypto) -> int:
        pass

    @abstractmethod
    def tx_result(self, chain, tx_hash: str) -> TxCheckResult | Exception:
        pass

    def transfer_result(self, transfer: Transfer) -> TxCheckResult | Exception:
        """确认观测入账。允许重组的链须额外核对主链位置和入账事件。"""
        return self.tx_result(chain=transfer.chain, tx_hash=transfer.hash)

    def is_orphaned(self, transfer: Transfer) -> bool:
        """仅当可以证实原块已被替换时才允许清理查不到回执的入账。"""
        return False


class AdapterFactory:
    # 各链族在 AppConfig.ready() 里把适配器登记到 chains.registry，这里只按链类型查表，
    # chains 因此不再反向 import evm / tron。

    @staticmethod
    def get_adapter(chain_type: str) -> AdapterInterface:
        try:
            family = get_chain_family(chain_type)
        except ValueError:
            raise ValueError(f"Unsupported chain adapter: {chain_type}") from None
        return family.adapter_class()
