from __future__ import annotations

from typing import Any

import structlog
from django.db.models import F
from django.db.models.functions import Greatest

from chains.models import Chain
from chains.models import ChainType
from chains.scanning import check_scan_round_deadline
from currencies.models import CryptoOnChain
from evm.hexutil import checksum_address
from evm.hexutil import hex_lower
from evm.hexutil import topic_to_address
from evm.scanner.constants import ERC20_TRANSFER_TOPIC0
from evm.scanner.constants import XCASH_NATIVE_RECEIVED_TOPIC0
from evm.scanner.observed_transfers import EvmObservedTransferProcessor
from evm.scanner.rpc import EvmScannerRpcClient
from evm.scanner.rpc import EvmScannerRpcError
from evm.scanner.watchers import load_internal_sender_addresses_for_candidates
from evm.scanner.watchers import load_owned_addresses_for_candidates
from evm.scanner.watchers import load_token_registry

logger = structlog.get_logger()

# 每轮回头重扫的块数，用来兜住两类"已扫高度后来才出现数据"的漏账：
# - 负载均衡下 latest 与 getLogs 落到不同节点：geth ≤1.15.0 及其分叉对超出本节点
#   链头的 toBlock 静默返回部分结果，落后节点那几块的日志会被当作空块越过；
# - 链重组把原分叉没有的入账交易带进已扫过的高度。
# 回放块与新块同段请求，只要 evm_log_max_block_range 覆盖「一轮新块数 + 4」就不增加 RPC
# 调用；若快链（BSC / Arbitrum）观察到漏账再调大。
LOG_SCAN_REPLAY_BLOCKS = 4

XCASH_NATIVE_RECEIVED_TOPIC0_HEX = hex_lower(XCASH_NATIVE_RECEIVED_TOPIC0)
ERC20_TRANSFER_TOPIC0_HEX = hex_lower(ERC20_TRANSFER_TOPIC0)


class EvmLogScanner:
    """按链扫描外部入账日志。"""

    @classmethod
    def scan_chain(
        cls,
        *,
        chain: Chain,
        rpc_client: EvmScannerRpcClient | None = None,
        deadline: float | None = None,
    ):
        """根据本链扫描位点推进一次正向日志扫描，逐段推进位点直到链头或预算耗尽。

        deadline 是本轮截止时刻（monotonic），只在 chunk 之间检查，见 chains.scanning。
        """
        if chain.type != ChainType.EVM:
            raise ValueError(f"仅支持 EVM 链扫描，当前链为 {chain.code}")

        rpc_client = rpc_client or EvmScannerRpcClient(chain=chain)
        previous_latest_block = chain.latest_block_number

        try:
            latest_block = rpc_client.get_latest_block_number()
            Chain.objects.filter(pk=chain.pk).update(
                latest_block_number=Greatest(F("latest_block_number"), latest_block)
            )

            from chains.tasks import dispatch_block_confirmation_checks_if_needed

            # 已入库充值的确认只依赖链高，不依赖本轮日志全部扫完。先派发再扫日志，
            # 避免持续撞预算饿死 FULL 确认。
            dispatch_block_confirmation_checks_if_needed(
                chain=chain,
                previous_latest_block=previous_latest_block,
            )

            # 暂停只冻结日志扫描位点。已有转账及主动交易仍需要最新链高来判定确认深度。
            if not chain.scan_enabled:
                return

            token_registry = load_token_registry(chain=chain)
            scan_window = cls._compute_scan_window(
                scanned_block=chain.scan_cursor_block,
                latest_block=latest_block,
            )
            if scan_window is None:
                # 无新块可扫也是成功的一轮：只清空扫描错误，不推进位点。
                chain.clear_scan_error()
                return
            from_block, to_block = scan_window

            # 按 chunk 推进，每扫完一段立即提交游标。窗口直达链头，落后时会被拆成多次
            # eth_getLogs，单轮总耗时由轮次预算约束，也可能撞上进程重启；若等整窗口
            # 扫完才提交游标，中断就会把已经扫完的区块一并回退，下一轮从同一起点重来
            # ——节点稍慢即原地踏步、永远追不上链头。分段提交后中断只损失当前这一段，
            # 已完成的进度不丢。
            # 单轮不再另设前推块数上限：每段大小由 evm_log_max_block_range 限定（兼顾
            # 节点区间限制与单次响应体积），总量由轮次预算限定。放慢扫描间隔后一轮的新块
            # 会成倍增加，固定块数上限会让快链越扫越落后。
            chunk_size = max(1, chain.evm_log_max_block_range)
            chunk_from = from_block
            while chunk_from <= to_block:
                if chunk_from > from_block:
                    # 每轮至少扫完一段再看预算，保证节点再慢游标也在前进。
                    check_scan_round_deadline(deadline)
                chunk_to = min(to_block, chunk_from + chunk_size - 1)
                cls.scan_range(
                    chain=chain,
                    rpc_client=rpc_client,
                    token_registry=token_registry,
                    from_block=chunk_from,
                    to_block=chunk_to,
                )
                chain.advance_scan_cursor(chunk_to)
                chunk_from = chunk_to + 1
        except Exception as exc:
            # RPC 失败、预算耗尽、落库异常都是本轮扫描失败；此前 chunk 的进度已提交，
            # 只记录错误并原样上抛。任何一种漏记都会让游标卡住而 last_scanned_at 照常
            # 刷新，/health/scanning 只看 scan_last_error_at，会把停滞的扫描报成健康。
            logger.warning("EVM 日志扫描失败", chain=chain.code, error=str(exc))
            chain.record_scan_error(exc)
            raise

    @classmethod
    def scan_range(
        cls,
        *,
        chain: Chain,
        rpc_client: EvmScannerRpcClient,
        token_registry: dict[str, CryptoOnChain],
        from_block: int,
        to_block: int,
    ) -> None:
        """对 [from_block, to_block] 区间拉取一次日志并按类型落库。"""
        logs = cls._fetch_logs(
            rpc_client=rpc_client,
            token_registry=token_registry,
            from_block=from_block,
            to_block=to_block,
        )
        cls._process_logs(
            chain=chain,
            logs=logs,
            rpc_client=rpc_client,
            token_registry=token_registry,
        )

    @classmethod
    def replay_receipt(cls, *, chain: Chain, receipt: dict) -> None:
        """只重放发生重组的交易，沿用正常扫描的地址筛选、事件定位和幂等落库。"""
        cls._process_logs(
            chain=chain,
            logs=receipt["logs"],
            rpc_client=EvmScannerRpcClient(chain=chain),
            token_registry=load_token_registry(chain=chain),
            receipt=receipt,
        )

    @classmethod
    def _process_logs(
        cls,
        *,
        chain: Chain,
        logs: list[dict[str, Any]],
        rpc_client: EvmScannerRpcClient,
        token_registry: dict[str, CryptoOnChain],
        receipt: dict | None = None,
    ) -> None:
        """把外部入账日志交给 Transfer 落库。

        代币表（token_registry）决定关注哪些代币与如何解码；本轮命中的系统自有
        地址（owned_addresses）由本窗口日志即时匹配得出，分两段：
        1. 只用收款方（ERC20 的 to、原生事件的槽位地址）查库。主网一个窗口有数千条
           代币转账，几乎都与本系统无关，这一步就把它们全部排除。
        2. 只对收款方命中的日志，再查付款方是否由系统控制。钱包直收地址属于商户，
           即使已在收款观察集中，也允许向充值地址付款；系统 Address / VaultSlot
           发出的内部资金移动则由内部交易路径收口。
        """
        parties = cls._transfer_parties_from_logs(logs=logs)
        owned_addresses = load_owned_addresses_for_candidates(
            chain=chain,
            addresses={recipient for recipient, _ in parties},
        )
        sender_candidates = {
            sender
            for recipient, sender in parties
            if recipient in owned_addresses and sender is not None
        }
        internal_sender_addresses = load_internal_sender_addresses_for_candidates(
            chain=chain, addresses=sender_candidates
        )
        EvmObservedTransferProcessor.process(
            chain=chain,
            rpc_client=rpc_client,
            raw_logs=logs,
            token_registry=token_registry,
            owned_addresses=owned_addresses,
            internal_sender_addresses=internal_sender_addresses,
            receipt=receipt,
        )

    @classmethod
    def _fetch_logs(
        cls,
        *,
        rpc_client: EvmScannerRpcClient,
        token_registry: dict[str, CryptoOnChain],
        from_block: int,
        to_block: int,
    ) -> list[dict[str, Any]]:
        """拉取本轮关注的外部入账日志。"""
        logs: list[dict[str, Any]] = []
        logs.extend(
            rpc_client.get_logs(
                from_block=from_block,
                to_block=to_block,
                addresses=None,
                topic0=XCASH_NATIVE_RECEIVED_TOPIC0,
                summary="获取 EVM Xcash 原生币入账日志失败",
            )
        )
        erc20_addresses = cls._erc20_log_filter_addresses(token_registry=token_registry)
        if erc20_addresses:
            logs.extend(
                rpc_client.get_logs(
                    from_block=from_block,
                    to_block=to_block,
                    addresses=erc20_addresses,
                    topic0=ERC20_TRANSFER_TOPIC0,
                    summary="获取 EVM ERC20 Transfer 日志失败",
                )
            )
        return logs

    @staticmethod
    def _erc20_log_filter_addresses(
        *, token_registry: dict[str, CryptoOnChain]
    ) -> list[str]:
        """返回需要在 eth_getLogs 中作为合约地址过滤的 ERC20 列表。"""
        return sorted(token_registry.keys())

    @classmethod
    def _transfer_parties_from_logs(
        cls,
        *,
        logs: list[dict[str, Any]],
    ) -> list[tuple[str, str | None]]:
        """从本轮日志里抽出每笔转账的 (收款方, 付款方)，地址非法的一侧记为 None。"""
        parties: list[tuple[str, str | None]] = []
        for log in logs:
            if log.get("removed"):
                continue
            topics = list(log.get("topics") or [])
            if not topics:
                continue
            topic0 = hex_lower(topics[0])
            if topic0 == XCASH_NATIVE_RECEIVED_TOPIC0_HEX:
                recipient = cls._safe_address(log.get("address"))
                sender = (
                    cls._safe_topic_address(topics[1]) if len(topics) >= 2 else None
                )
            elif topic0 == ERC20_TRANSFER_TOPIC0_HEX and len(topics) >= 3:
                recipient = cls._safe_topic_address(topics[2])
                sender = cls._safe_topic_address(topics[1])
            else:
                continue
            if recipient is not None:
                parties.append((recipient, sender))
        return parties

    @staticmethod
    def _safe_address(value: Any) -> str | None:
        """转 checksum 地址，非法地址返回 None 而不是抛错。"""
        try:
            return checksum_address(str(value or ""))
        except ValueError:
            return None

    @staticmethod
    def _safe_topic_address(topic: Any) -> str | None:
        """从 32 字节 topic 取最后 20 字节作为地址，非法返回 None。"""
        try:
            return topic_to_address(topic)
        except ValueError:
            return None

    @staticmethod
    def _compute_scan_window(
        *,
        scanned_block: int,
        latest_block: int,
    ) -> tuple[int, int] | None:
        """根据扫描位点算出本轮扫描区间：回放最近几块后直达最新块前一块。

        尚未锚定的位点（scanned_block<=0）只把扫描起点锚定到当前链头，绝不从
        创世块全量回扫历史日志：首轮仅观测最新确认块，之后再逐轮正向推进。
        """
        target_block = latest_block - 1
        if target_block <= 0:
            return None

        # 首次扫描：位点尚未锚定，直接对齐链头，避免从区块 1 全量回扫历史。
        if scanned_block <= 0:
            return target_block, target_block

        to_block = target_block
        from_block = max(1, scanned_block + 1 - LOG_SCAN_REPLAY_BLOCKS)
        if from_block > to_block:
            return None
        return from_block, to_block


def scan_evm_chain_round(chain: Chain, deadline: float) -> None:
    """chain-runner 按链循环调用的 EVM 单轮扫描（登记为链族的 scan_round）。

    RPC 失败只记 warning 后返回：扫描错误已由 scan_chain 写入 Chain，/health/scanning 据此
    报 failing，runner 照常推进 last_scanned_at、按扫描周期重试。预算耗尽与其他异常
    原样上抛，由 runner 统一记录。
    """
    try:
        EvmLogScanner.scan_chain(chain=chain, deadline=deadline)
    except EvmScannerRpcError:
        logger.warning("EVM 自扫描 RPC 失败", chain=chain.code)
        return
    logger.info("EVM 自扫描完成", chain=chain.code)
