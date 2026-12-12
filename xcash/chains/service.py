from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from decimal import Decimal
from typing import TYPE_CHECKING

import structlog
from django.db import DataError
from django.db import IntegrityError
from django.db import transaction
from django.db.models import Q

from chains.models import Chain
from chains.models import ConfirmMode
from chains.models import Transfer
from chains.models import TransferStatus
from chains.models import TransferType

if TYPE_CHECKING:
    from datetime import datetime

    from currencies.models import Crypto

logger = structlog.get_logger()

MAX_TRANSFER_VALUE = Decimal("9" * 32)


class ChainService:
    """Read-only accessors for chain metadata."""

    @staticmethod
    def get_by_code(code: str, *, active_only: bool = True) -> Chain:
        qs = Chain.objects.filter(code=code)
        if active_only:
            qs = qs.filter(active=True)
        return qs.get()


@dataclass(frozen=True)
class ObservedTransferPayload:
    """统一描述"从链上观察到的一笔业务入账交易"。

    不同扫描器或外部观察器看到的本质都是同一类交易级事实。
    先把输入模型收口，后续新增扫描器时只需负责解析，不再重复定义 Transfer 落库字段。
    """

    chain: Chain
    block: int
    block_hash: str
    tx_hash: str
    from_address: str
    to_address: str
    crypto: Crypto
    value: Decimal
    amount: Decimal
    timestamp: int
    datetime: datetime
    source: str = "observer"
    event_index: int | None = None

    def matches_transfer_content(self, transfer: Transfer) -> bool:
        """只比较入账业务事实（币种、收付款地址、原始整数金额），不比较事件序号。"""
        return (
            self.crypto.pk == transfer.crypto_id
            and self.from_address == transfer.from_address
            and self.to_address == transfer.to_address
            and self.value == transfer.value
        )

    def matches_event(self, transfer: Transfer) -> bool:
        """用原始整数金额比较，同一笔交易换块后也必须是相同的入账。"""
        return (
            self.event_index == transfer.event_index
            and self.matches_transfer_content(transfer)
        )


@dataclass(frozen=True)
class ObservedTransferCreateResult:
    """统一描述链上转账落库结果。

    created=True:
        本次首次创建成功
    created=False & conflict=False:
        幂等重放，同一链上事件已存在
    created=False & conflict=True:
        创建失败且无法定位到同一链上事件，需要上层记录异常
    """

    transfer: Transfer | None
    created: bool
    conflict: bool = False


class TransferService:
    """Centralized mutators for Transfer to limit cross-app coupling."""

    @staticmethod
    def enqueue_processing(transfer: Transfer) -> None:
        """在落库事务内入队 Transfer 业务处理，替代隐式 post_save signal。

        与转账同一事务提交：提交前 worker 看不到任务，不会处理到尚未提交的转账；
        提交后崩溃也不会丢任务。
        """
        from chains.tasks import enqueue_process_transfer

        enqueue_process_transfer(transfer.pk)

    @staticmethod
    def _build_observed_transfer_kwargs(
        observed: ObservedTransferPayload,
    ) -> dict[str, object]:
        return {
            "chain": observed.chain,
            "block": observed.block,
            "block_hash": observed.block_hash,
            "hash": observed.tx_hash,
            "event_index": observed.event_index,
            "from_address": observed.from_address,
            "to_address": observed.to_address,
            "crypto": observed.crypto,
            "value": observed.value,
            "amount": observed.amount,
            "timestamp": observed.timestamp,
            "datetime": observed.datetime,
        }

    @staticmethod
    def _refresh_confirmed_observation(
        *,
        transfer: Transfer,
        observed: ObservedTransferPayload,
    ) -> list[str]:
        updates: dict[str, object] = {}
        if transfer.block != observed.block:
            updates["block"] = observed.block
        if transfer.block_hash != observed.block_hash:
            updates["block_hash"] = observed.block_hash
        if transfer.timestamp != observed.timestamp:
            updates["timestamp"] = observed.timestamp
        if transfer.datetime != observed.datetime:
            updates["datetime"] = observed.datetime

        if not updates:
            return []

        Transfer.objects.filter(pk=transfer.pk).update(**updates)
        for field, value in updates.items():
            setattr(transfer, field, value)
        return list(updates)

    @staticmethod
    def create_observed_transfer(
        *,
        observed: ObservedTransferPayload,
    ) -> ObservedTransferCreateResult:
        """统一入口：将"外部服务商 / 内部扫描"观察到的单条链上转账写入 Transfer。

        Transfer 创建不能分散在各链 provider/scanner 内部各写各的。
        后续无论是 EVM 自扫还是其他链监听，都应通过这个入口（或多事件交易的
        create_observed_tx_transfers）落库，以统一幂等语义、唯一键冲突判定和重组保护。
        """
        return TransferService.create_observed_tx_transfers(observed_list=[observed])[0]

    @staticmethod
    def create_observed_tx_transfers(
        *,
        observed_list: Sequence[ObservedTransferPayload],
    ) -> list[ObservedTransferCreateResult]:
        """按单笔交易原子对账并落库同一区块下的全部观测入账事件。

        单笔链上交易可能包含多条外部入账（如交易所批量提现、聚合路由、同交易原生币与
        ERC20 入账）。必须在同一事务内做重组对账，并按单条观测事件判定已确认冲突：
        - 扫描器传入的是过滤后的事件集合（例如已完结直收账单的转入会被过滤，不再重放），
          不能要求旧块全部已确认记录都在本次输入中出现；仅在「同序号已有内容不同的已确认
          记录」或「存在未被精确匹配且内容完全相同、序号不同的已确认记录（疑似移位）」时
          判该事件冲突，不阻塞同交易的其他合法或全新入账；
        - 旧块未确认记录的 drop 与新块多条入账的创建、入队同事务提交，中途发生瞬时
          异常时整体回滚，触发确认重放的旧记录不会被提前删掉，重试仍可完整恢复。
        """
        if not observed_list:
            return []

        first = observed_list[0]
        chain = first.chain
        tx_hash = first.tx_hash
        block_hash = first.block_hash
        for item in observed_list[1:]:
            if (
                item.chain.pk != chain.pk
                or item.tx_hash != tx_hash
                or item.block_hash != block_hash
            ):
                raise ValueError(
                    "create_observed_tx_transfers 仅接受同链、同交易、同区块的观测事件"
                )

        with transaction.atomic():
            # 这里不对 Chain 行加锁。需要串行化的只是同一笔链上交易的「查已存在 →
            # reorg drop → 重建」，而 (chain, hash, event_index) 唯一约束加下方的
            # IntegrityError 回查已经把并发完整收口：两个 worker 同时重建时必然只有
            # 一个 INSERT 成功，另一个走回查分支拿到同一行。
            # 反之链级排他锁的粒度远大于所需——这是所有链、所有扫描器落库的唯一入口，
            # 每观察到一笔入账就独占该链的 Chain 行，会让本链全部外键插入（TxTask /
            # TxHash / VaultSlotBalance / 归集计划）卡在 FK 的 FOR KEY SHARE 上；
            # 被外层事务包裹时（EVM 内部交易收口）这把链锁还会一直持有到业务撮合与
            # 确认走完，且与「先锁 VaultSlot 再读 Chain」的余额刷新路径构成反向加锁
            # 顺序，周期性触发死锁。
            #
            # 重组可能改变事件序号：锁住本交易所有旧块记录以及新块上同 event_index
            # 的记录，按 pk 升序避免死锁；同块其他事件独立入账，不必加载。
            incoming_indexes = [
                obs.event_index for obs in observed_list if obs.event_index is not None
            ]
            filter_q = ~Q(block_hash=block_hash)
            if incoming_indexes:
                filter_q |= Q(event_index__in=incoming_indexes)
            if any(obs.event_index is None for obs in observed_list):
                filter_q |= Q(event_index__isnull=True)

            related = list(
                Transfer.objects.select_for_update()
                .filter(chain=chain, hash=tx_hash)
                .filter(filter_q)
                .order_by("pk")
            )

            confirmed_rows = [
                row for row in related if row.status == TransferStatus.CONFIRMED
            ]
            # 先找出本次观测里精确匹配（序号与入账内容全一致）的已确认记录，
            # 剩余未被精确匹配的已确认记录再用于检测“重组移位导致的疑似重复入账”。
            exact_confirmed_ids: set[int] = set()
            exact_confirmed_for_obs: list[Transfer | None] = []
            for obs in observed_list:
                matched = next(
                    (row for row in confirmed_rows if obs.matches_event(row)),
                    None,
                )
                exact_confirmed_for_obs.append(matched)
                if matched is not None:
                    exact_confirmed_ids.add(matched.pk)

            unmatched_confirmed = [
                row for row in confirmed_rows if row.pk not in exact_confirmed_ids
            ]

            # 按单条观测事件判定冲突：
            # 1. 同序号上已有一条内容不同的已确认记录；
            # 2. 存在未被精确匹配、但入账内容完全相同的已确认记录（序号不同，疑似移位）。
            conflict_row_for_obs: list[Transfer | None] = []
            for obs, exact_confirmed in zip(
                observed_list, exact_confirmed_for_obs, strict=True
            ):
                if exact_confirmed is not None:
                    conflict_row_for_obs.append(None)
                    continue
                conflict_row = next(
                    (
                        row
                        for row in confirmed_rows
                        if row.event_index == obs.event_index
                    ),
                    None,
                )
                if conflict_row is None:
                    conflict_row = next(
                        (
                            row
                            for row in unmatched_confirmed
                            if obs.matches_transfer_content(row)
                        ),
                        None,
                    )
                conflict_row_for_obs.append(conflict_row)

            observed_by_index: dict[int | None, ObservedTransferPayload] = {}
            conflicting_indexes: set[int | None] = set()
            for obs, conflict_row in zip(
                observed_list, conflict_row_for_obs, strict=True
            ):
                observed_by_index.setdefault(obs.event_index, obs)
                if conflict_row is not None:
                    conflicting_indexes.add(obs.event_index)

            preserved_confirming: dict[int | None, Transfer] = {}
            if any(conflict_row is None for conflict_row in conflict_row_for_obs):
                for row in related:
                    if row.status == TransferStatus.CONFIRMED:
                        continue
                    if row.event_index in conflicting_indexes:
                        continue
                    incoming = observed_by_index.get(row.event_index)
                    if (
                        incoming is not None
                        and row.block == incoming.block
                        and row.block_hash == incoming.block_hash
                    ):
                        preserved_confirming[row.event_index] = row
                        continue
                    if incoming is not None:
                        logger.warning(
                            "Observed transfer tx reorg detected",
                            source=incoming.source,
                            chain=chain.code,
                            tx_hash=tx_hash,
                            incoming_block=incoming.block,
                            incoming_block_hash=incoming.block_hash,
                            dropped_transfer_id=row.pk,
                        )
                    row.drop()

            results: list[ObservedTransferCreateResult] = []
            for observed, confirmed, conflict_row in zip(
                observed_list,
                exact_confirmed_for_obs,
                conflict_row_for_obs,
                strict=True,
            ):
                if conflict_row is not None:
                    # 已经入账的事件不能自动撤销，换序号重新建账也可能重复付款。
                    logger.error(
                        "已确认入账与新观测事件冲突，暂停该事件入账，需人工核对",
                        chain=chain.code,
                        tx_hash=observed.tx_hash,
                        transfer_id=conflict_row.pk,
                        event_index=observed.event_index,
                    )
                    results.append(
                        ObservedTransferCreateResult(
                            transfer=None, created=False, conflict=True
                        )
                    )
                    continue
                if confirmed is not None:
                    chain_position_changed = (
                        confirmed.block != observed.block
                        or confirmed.block_hash != observed.block_hash
                    )
                    updated_fields = TransferService._refresh_confirmed_observation(
                        transfer=confirmed,
                        observed=observed,
                    )
                    log = logger.warning if chain_position_changed else logger.debug
                    log(
                        "Observed confirmed transfer tx replay refreshed",
                        source=observed.source,
                        chain=chain.code,
                        tx_hash=observed.tx_hash,
                        transfer_id=confirmed.pk,
                        confirm_mode=confirmed.confirm_mode,
                        updated_fields=updated_fields,
                    )
                    results.append(
                        ObservedTransferCreateResult(
                            transfer=confirmed,
                            created=False,
                        )
                    )
                    continue

                existing = preserved_confirming.get(observed.event_index)
                if existing is not None:
                    logger.debug(
                        "Observed transfer replay ignored",
                        source=observed.source,
                        chain=chain.code,
                        tx_hash=observed.tx_hash,
                        transfer_id=existing.pk,
                    )
                    results.append(
                        ObservedTransferCreateResult(
                            transfer=existing,
                            created=False,
                        )
                    )
                    continue

                create_kwargs = TransferService._build_observed_transfer_kwargs(
                    observed
                )
                create_kwargs["chain"] = chain
                try:
                    # 唯一键冲突会触发 IntegrityError；用内层 savepoint 包住，避免外层事务直接进入 broken 状态。
                    with transaction.atomic():
                        transfer = Transfer.objects.create(**create_kwargs)
                    # 只有首次真正落库成功的观测转账才需要派发一次业务处理任务。
                    TransferService.enqueue_processing(transfer)
                    preserved_confirming[observed.event_index] = transfer
                    results.append(
                        ObservedTransferCreateResult(transfer=transfer, created=True)
                    )
                except DataError as exc:
                    logger.warning(
                        "Observed transfer value outside database range",
                        source=observed.source,
                        chain=chain.code,
                        tx_hash=observed.tx_hash,
                        event_index=observed.event_index,
                        value=str(observed.value),
                        amount=str(observed.amount),
                        error=str(exc),
                    )
                    results.append(
                        ObservedTransferCreateResult(
                            transfer=None,
                            created=False,
                            conflict=True,
                        )
                    )
                except IntegrityError:
                    existing = Transfer.objects.filter(
                        chain=chain,
                        hash=observed.tx_hash,
                        event_index=observed.event_index,
                    ).first()
                    if existing is None:
                        logger.warning(
                            "Observed transfer integrity conflict without existing row",
                            source=observed.source,
                            chain=chain.code,
                            tx_hash=observed.tx_hash,
                        )
                        results.append(
                            ObservedTransferCreateResult(
                                transfer=None,
                                created=False,
                                conflict=True,
                            )
                        )
                        continue

                    logger.debug(
                        "Observed transfer replay ignored",
                        source=observed.source,
                        chain=chain.code,
                        tx_hash=observed.tx_hash,
                        transfer_id=existing.pk,
                    )
                    preserved_confirming[observed.event_index] = existing
                    results.append(
                        ObservedTransferCreateResult(
                            transfer=existing,
                            created=False,
                        )
                    )
            return results

    @staticmethod
    def assign_type_and_mode(
        transfer: Transfer,
        transfer_type: TransferType,
        confirm_mode: ConfirmMode,
    ) -> Transfer:
        transfer.type = transfer_type
        transfer.confirm_mode = confirm_mode
        transfer.save(update_fields=["type", "confirm_mode"])
        return transfer
