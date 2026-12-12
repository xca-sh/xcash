from typing import ClassVar

import web3
from eth_typing import ChecksumAddress
from web3.exceptions import TransactionNotFound
from web3.types import HexBytes

from chains.adapters import TX_MISSING
from chains.adapters import AdapterInterface
from chains.adapters import TxCheckResult
from chains.adapters import TxCheckStatus
from chains.models import Chain
from chains.models import Transfer
from chains.types import AddressStr
from chains.vault_slots import is_chain_native_crypto
from common.fields import is_valid_evm_256bit_hex_string
from currencies.models import Crypto
from evm.hexutil import checksum_address
from evm.hexutil import hex_lower
from evm.hexutil import prefixed_hex
from evm.hexutil import required_hash
from evm.hexutil import topic_to_address
from evm.internal_tx.log_utils import matches_transfer_log
from evm.poller import EvmTaskPoller
from evm.scanner.constants import XCASH_NATIVE_RECEIVED_TOPIC0
from evm.scanner.logs import EvmLogScanner


class EvmAdapter(AdapterInterface):
    # ERC-20 balanceOf(address) ABI，用于查询代币余额
    _ERC20_BALANCE_OF_ABI: ClassVar[list[dict]] = [
        {
            "name": "balanceOf",
            "type": "function",
            "constant": True,
            "stateMutability": "view",
            "inputs": [{"name": "_owner", "type": "address"}],
            "outputs": [{"name": "balance", "type": "uint256"}],
        },
    ]

    @classmethod
    def validate_address(cls, address: AddressStr) -> bool:
        return web3.Web3.is_checksum_address(address)

    @classmethod
    def is_address(cls, chain: Chain, address: AddressStr) -> bool:
        if not cls.validate_address(address):
            return False
        return cls._is_contract_code_empty(chain, address)

    @classmethod
    def is_contract(cls, chain: Chain, address: AddressStr) -> bool:
        if not cls.validate_address(address):
            return False
        # 有合约代码的地址为合约账户
        return not cls._is_contract_code_empty(chain, address)

    @classmethod
    def get_balance(cls, address: AddressStr, chain: Chain, crypto: Crypto) -> int:
        checksum_address = cls._to_checksum(address)

        if crypto == chain.native_coin:
            # 查询原生币余额（ETH/BNB 等）
            return int(chain.w3.eth.get_balance(checksum_address))  # noqa: SLF001

        token_address = crypto.address(chain)
        if not token_address:
            raise ValueError(
                f"Crypto {crypto.symbol} is not deployed on chain {chain.code}."
            )

        # 通过 ERC-20 合约的 balanceOf 查询代币余额
        contract = chain.w3.eth.contract(  # noqa: SLF001
            address=cls._to_checksum(token_address),
            abi=cls._ERC20_BALANCE_OF_ABI,
        )
        return int(contract.functions.balanceOf(checksum_address).call())

    @classmethod
    def tx_result(cls, chain: Chain, tx_hash: str) -> TxCheckResult | Exception:
        """查询交易哈希的链上状态，返回交易检查结果或异常。"""
        return cls.check_receipt(chain, tx_hash)

    @classmethod
    def transfer_result(cls, transfer: Transfer) -> TxCheckResult | Exception:
        return cls.check_receipt(transfer.chain, transfer.hash, transfer=transfer)

    @staticmethod
    def is_orphaned(transfer: Transfer) -> bool:
        # 原块仍在主链上时，即使节点暂时查不到回执，也不能撤销这笔入账。
        block = transfer.chain.w3.eth.get_block(transfer.block)
        current = required_hash(block.get("hash"))
        original = required_hash(transfer.block_hash)
        if not is_valid_evm_256bit_hex_string(
            current
        ) or not is_valid_evm_256bit_hex_string(original):
            raise ValueError("invalid EVM block hash")
        return current != original

    @classmethod
    def check_receipt(
        cls, chain: Chain, tx_hash: str, *, transfer: Transfer | None = None
    ) -> TxCheckResult | Exception:
        try:
            receipt = chain.w3.eth.get_transaction_receipt(tx_hash)  # noqa: SLF001
        except TransactionNotFound:
            # 负载均衡 RPC 滞后、索引延迟或 pending 交易都可能暂时查不到 receipt。
            # 这里返回 MISSING，由调用侧按自身确认/重播策略处理。
            return TX_MISSING
        except Exception as exc:  # noqa: BLE001
            return exc

        if receipt is None:
            # 有些节点对 pending tx 返回 None，不能直接视为 reorg/drop。
            return TX_MISSING

        status = receipt.get("status")
        result_meta = {
            "block_number": cls._receipt_block_number(receipt),
            "block_hash": prefixed_hex(receipt.get("blockHash")),
        }
        if transfer is not None:
            # 同一交易在重组后可能产生完全不同的日志。旧分叉上的成功或失败都不能终局。
            if required_hash(receipt.get("transactionHash")) != required_hash(tx_hash):
                raise RuntimeError("EVM receipt transaction hash mismatch")
            if not EvmTaskPoller.receipt_is_canonical(chain=chain, receipt=receipt):
                raise RuntimeError("EVM receipt is not canonical")
            logs = receipt.get("logs")
            if not isinstance(logs, list):
                raise RuntimeError("EVM receipt logs missing or invalid")
            if status == 1 and not cls.matches_transfer_event(transfer, logs):
                if result_meta["block_hash"] == prefixed_hex(transfer.block_hash):
                    raise RuntimeError(
                        "EVM receipt disagrees with observed log in same block"
                    )
                # 确认任务可能先于扫描器发现重组，此时新块甚至已经超出回放窗口。
                # 先按正常收款规则处理新日志；失败抛给确认重试，不提前释放旧记录。
                if logs:
                    EvmLogScanner.replay_receipt(chain=chain, receipt=receipt)
                return TxCheckResult(status=TxCheckStatus.EVENT_MISSING, **result_meta)
        if status == 1:
            return TxCheckResult(status=TxCheckStatus.SUCCEEDED, **result_meta)

        if status == 0:
            # receipt 存在且明确执行失败，才可终局为 FAILED。
            return TxCheckResult(status=TxCheckStatus.FAILED, **result_meta)

        return RuntimeError("EVM receipt status missing or invalid")

    @staticmethod
    def matches_transfer_event(transfer: Transfer, logs: list) -> bool:
        """只接受原交易内序号上的同一入账；旧数据无序号时必须能唯一匹配。"""
        index = transfer.event_index
        candidates = logs if index is None else logs[index : index + 1]
        native = is_chain_native_crypto(chain=transfer.chain, crypto=transfer.crypto)
        token = "" if native else transfer.crypto.address(transfer.chain)
        if not native and not token:
            raise RuntimeError("EVM token mapping missing")

        def matches(log: dict) -> bool:
            if log.get("removed"):
                raise RuntimeError("EVM receipt contains a removed log")
            if not native:
                return matches_transfer_log(
                    log,
                    token=token,
                    from_address=transfer.from_address,
                    to_address=transfer.to_address,
                    value=transfer.value,
                )
            topics = list(log.get("topics") or [])
            if (
                len(topics) != 2
                or prefixed_hex(topics[0]) != XCASH_NATIVE_RECEIVED_TOPIC0.lower()
            ):
                return False
            raw_data = hex_lower(log.get("data", ""))
            if not raw_data:
                return False
            try:
                return (
                    checksum_address(str(log.get("address") or ""))
                    == checksum_address(transfer.to_address)
                    and topic_to_address(topics[1])
                    == checksum_address(transfer.from_address)
                    and int(raw_data, 16) == transfer.value
                )
            except ValueError:
                return False

        return sum(matches(log) for log in candidates) == 1

    @staticmethod
    def _to_checksum(address: AddressStr | str) -> ChecksumAddress:
        """将地址统一转为 EIP-55 校验和格式。"""
        return web3.Web3.to_checksum_address(str(address))

    @staticmethod
    def _receipt_block_number(receipt: dict) -> int | None:
        block_number = receipt.get("blockNumber")
        if block_number is None:
            return None
        return int(block_number)

    @classmethod
    def _is_contract_code_empty(cls, chain: Chain, address: AddressStr) -> bool:
        """判断地址是否无合约代码。"""
        checksum_address = cls._to_checksum(address)
        code: HexBytes = chain.w3.eth.get_code(checksum_address)  # noqa: SLF001
        return code in (b"", HexBytes(b""))
