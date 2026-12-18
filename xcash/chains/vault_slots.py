from __future__ import annotations

from datetime import timedelta

import structlog
from django.db import IntegrityError
from django.db import transaction as db_transaction
from django.utils import timezone

from chains.models import TERMINAL_TX_TASK_STATUSES
from chains.models import Chain
from chains.models import ChainType
from chains.models import TxTask
from chains.models import TxTaskStatus
from chains.models import TxTaskType
from chains.models import VaultSlot
from chains.models import VaultSlotCollectSchedule
from chains.models import VaultSlotUsage
from chains.registry import VaultSlotBackend
from chains.registry import get_chain_family
from common.jobs import defer_once

logger = structlog.get_logger()


def should_predeploy_on_address_exposure(
    *,
    chain: Chain,
    crypto,
) -> bool:
    """判断返回 VaultSlot 地址前是否必须部署合约。

    EVM 原生币入账必须依赖 receive() emit XcashNativeReceived 才能被系统识别；
    ERC20/TRC20 和 Tron 原生 TRX 可以先打到 CREATE2 预测地址，scanner 观察到
    入账后再部署。
    """
    if chain.type != ChainType.EVM:
        return False
    return is_chain_native_crypto(chain=chain, crypto=crypto)


def is_chain_native_crypto(*, chain: Chain, crypto) -> bool:
    """是否为本链原生币；全仓库判断「本链原生币」都应走这里。

    不能用 Crypto.is_native：它表示该币是某条链的原生币，ETH/BNB 等以代币形式
    （BEP20/TRC20）上架别的链时同样为真。误判会让收款按原生币放行、归集按
    address(0) 扫原生币、一键支付让钱包发出本链原生币。

    本链原生币由 ChainSpec.native_coin_symbol 唯一确定：Chain.native_coin 正是按该
    符号取 Crypto，且 Crypto.symbol 唯一。故按符号比较与比较 native_coin 主键等价，
    但不发查询、也不会顺带建币，可放心用在账单分配等热路径上。
    """
    return getattr(crypto, "symbol", None) == chain.spec.native_coin_symbol


def enqueue_deploy_if_needed(
    *,
    slot: VaultSlot,
    chain: Chain,
    crypto,
) -> None:
    """地址暴露前需要预部署时，在当前事务内入队部署调度任务。

    入队而不是在请求线程里同步执行：schedule_deploy 要打链上 RPC（8s 超时）并抢热钱包
    行锁，节点抖动时抛出的异常会把已落库的下单打成 500——商户看到"下单失败"、库里
    却有单，重试还会再占一个槽位。任务与地址/账单同事务提交，提交后崩溃也不会漏掉
    预部署；部署调度失败由任务自身退避重试兜底。同一槽位至多一个待执行的调度任务。
    """
    if slot.is_deployed:
        return
    if not should_predeploy_on_address_exposure(
        chain=chain,
        crypto=crypto,
    ):
        return

    from chains.tasks import SCHEDULE_VAULT_SLOT_DEPLOY_TASK  # noqa: PLC0415
    from chains.tasks import job_lock  # noqa: PLC0415
    from chains.tasks import schedule_vault_slot_deploy  # noqa: PLC0415

    defer_once(
        schedule_vault_slot_deploy,
        queueing_lock=job_lock(SCHEDULE_VAULT_SLOT_DEPLOY_TASK, slot.pk),
        slot_pk=slot.pk,
    )


def ensure_deposit_address(
    *,
    chain: Chain,
    customer,
    crypto,
) -> str:
    if crypto is None:
        raise ValueError("crypto is required for VaultSlot deposit address")
    validate_supported_chain(chain)
    backend = get_backend(chain)

    project = customer.project
    existing = VaultSlot.objects.filter(
        chain=chain,
        project=project,
        usage=VaultSlotUsage.DEPOSIT,
        customer=customer,
    ).first()
    if existing is not None:
        enqueue_deploy_if_needed(
            slot=existing,
            chain=chain,
            crypto=crypto,
        )
        return existing.address

    vault_address = project.vault_address_for_chain_type(chain.type)
    if not vault_address:
        raise RuntimeError(
            f"Project {customer.project_id} {chain.type} 智能合约收款归集地址未配置"
        )
    salt = VaultSlot.build_salt(
        chain_type=chain.type,
        usage=VaultSlotUsage.DEPOSIT,
        customer=customer,
    )
    slot_address = backend.predict_address(
        chain=chain,
        vault=vault_address,
        salt=salt,
    )
    try:
        slot, _ = VaultSlot.objects.get_or_create(
            chain=chain,
            project=project,
            usage=VaultSlotUsage.DEPOSIT,
            customer=customer,
            defaults={
                "address": slot_address,
                "salt": salt,
            },
        )
    except IntegrityError as exc:
        try:
            slot = VaultSlot.objects.get(
                chain=chain,
                project=project,
                usage=VaultSlotUsage.DEPOSIT,
                customer=customer,
            )
        except VaultSlot.DoesNotExist as not_exist_exc:
            raise exc from not_exist_exc
    # 并发时可能由代币请求先建槽位。是否要预部署取决于本次收款币种，入队按槽位去重。
    enqueue_deploy_if_needed(slot=slot, chain=chain, crypto=crypto)
    return slot.address


def ensure_invoice_address(
    *,
    project,
    chain: Chain,
    invoice_index: int,
    crypto,
) -> str:
    validate_supported_chain(chain)
    backend = get_backend(chain)

    existing = VaultSlot.objects.filter(
        chain=chain,
        project=project,
        usage=VaultSlotUsage.INVOICE,
        invoice_index=invoice_index,
    ).first()
    if existing is not None:
        enqueue_deploy_if_needed(
            slot=existing,
            chain=chain,
            crypto=crypto,
        )
        return existing.address

    vault_address = project.vault_address_for_chain_type(chain.type)
    if not vault_address:
        raise RuntimeError(
            f"Project {project.pk} {chain.type} 智能合约收款归集地址未配置"
        )
    salt = VaultSlot.build_salt(
        chain_type=chain.type,
        usage=VaultSlotUsage.INVOICE,
        project_id=project.pk,
        invoice_index=invoice_index,
    )
    slot_address = backend.predict_address(
        chain=chain,
        vault=vault_address,
        salt=salt,
    )
    try:
        slot, _ = VaultSlot.objects.get_or_create(
            chain=chain,
            project=project,
            usage=VaultSlotUsage.INVOICE,
            invoice_index=invoice_index,
            defaults={
                "address": slot_address,
                "salt": salt,
            },
        )
    except IntegrityError as exc:
        try:
            slot = VaultSlot.objects.get(
                chain=chain,
                project=project,
                usage=VaultSlotUsage.INVOICE,
                invoice_index=invoice_index,
            )
        except VaultSlot.DoesNotExist as not_exist_exc:
            raise exc from not_exist_exc
    # 并发时可能由代币请求先建槽位。是否要预部署取决于本次收款币种，入队按槽位去重。
    enqueue_deploy_if_needed(slot=slot, chain=chain, crypto=crypto)
    return slot.address


def predeploy_blocked_reason(slot_pk: int) -> str | None:
    """预部署前的项目可用性闸门：返回跳过原因，None 表示放行。

    预部署由平台热钱包代付 gas，且由「地址暴露」触发（每个新 uid 一次），触发方可控；
    项目已停用、商户已被 SaaS 冻结（欠费）或未开通原生币收款时不再垫付，避免被批量刷地址消耗热钱包。
    - project.active=False：引擎自身的停用状态，自托管与 SaaS 都生效（/v1 入口同样拒绝停用项目）。
    - SaaS 冻结：读权限缓存，自托管（IS_SAAS=False）与冷缓存按未冻结处理，口径同 check_saas_permission。
    - SaaS 未开通（predeploy=False，累计充值未达门槛）：请求入口已拦，这里兜住入队后才变化
      或绕过入口的情况；冷缓存同步拉取、拉不到按未开通，口径见 get_saas_predeploy_enabled。
    只拦预部署任务；归集前的部署闸门（can_create_collect_tx_task）另有 auto_collect 开关，不走这里。
    槽位不存在时放行，交由 schedule_deploy 按原有方式报错。
    """
    from common.permission_check import get_saas_predeploy_enabled  # noqa: PLC0415
    from common.permission_check import is_saas_frozen  # noqa: PLC0415

    slot = VaultSlot.objects.select_related("project").filter(pk=slot_pk).first()
    if slot is None:
        return None
    project = slot.project
    if not project.active:
        return "project_inactive"
    if is_saas_frozen(appid=project.appid):
        return "saas_frozen"
    if not get_saas_predeploy_enabled(appid=project.appid):
        return "saas_predeploy_disabled"
    return None


def schedule_deploy(slot_pk: int) -> TxTask | None:
    with db_transaction.atomic():
        slot = (
            VaultSlot.objects.select_for_update(of=("self",))
            .select_related(
                "chain",
                "project",
            )
            .get(pk=slot_pk)
        )
        # 并发 waiters 可能在首个事务更新 deploy_tx_task 前就已经发起
        # SELECT ... FOR UPDATE 并排队。拿到锁后必须重新读这个判重字段，
        # 否则会继续使用排队查询开始时的旧值，为同一 CREATE2 地址重复建任务。
        slot.refresh_from_db(fields=["deploy_tx_task", "is_deployed"])

        if slot.is_deployed:
            return None

        backend = get_backend(slot.chain)

        deploy_task = None
        if slot.deploy_tx_task_id is not None:
            deploy_task = TxTask.objects.get(pk=slot.deploy_tx_task_id)

        if backend.is_deployed_on_chain(chain=slot.chain, address=slot.address):
            mark_deployed(slot)
            return None

        if (
            deploy_task is not None
            and deploy_task.status not in TERMINAL_TX_TASK_STATUSES
        ):
            return deploy_task
        if deploy_task is not None and deploy_task.status == TxTaskStatus.SUCCEEDED:
            return deploy_task

        if not slot.project.vault_address_for_chain_type(slot.chain.type):
            raise RuntimeError(
                f"Project {slot.project_id} {slot.chain.type} 智能合约收款归集地址未配置"
            )

        # 锁住 VaultSlot 本行后再创建任务，避免并发 on_commit 调度同时看到
        # deploy_tx_task 为空，从而为同一个 CREATE2 地址创建多笔部署交易。
        task = backend.create_deploy_tx_task(slot=slot)
        if isinstance(task, TxTask):
            VaultSlot.objects.filter(pk=slot.pk).update(deploy_tx_task=task)
        return task


def mark_deployed(slot: VaultSlot) -> bool:
    updated = VaultSlot.objects.filter(pk=slot.pk, is_deployed=False).update(
        is_deployed=True
    )
    if updated:
        slot.is_deployed = True
        expedite_pending_collects(slot_pk=slot.pk)
        db_transaction.on_commit(
            lambda slot_pk=slot.pk: reconcile_deployed_native_balance(slot_pk)
        )
    return bool(updated)


def reconcile_deployed_native_balance(slot_pk: int) -> bool:
    """EVM VaultSlot 部署确认后主动补扫部署前滞留的原生币余额。

    CREATE2 预测地址在部署前已收到原生币时，部署本身不会触发 receive() 事件；
    这里在部署确认后刷新链上余额并排队 collect(address(0))。余额读取放在
    mark_deployed 的 on_commit 回调里执行，避免在行锁事务内等待链上 RPC。
    """
    from chains.vault_slot_balances import refresh_vault_slot_balance_safely

    slot = VaultSlot.objects.select_related("chain").filter(pk=slot_pk).first()
    if slot is None:
        return False
    if slot.chain.type != ChainType.EVM:
        return False

    native_crypto = slot.chain.native_coin
    balance = refresh_vault_slot_balance_safely(
        slot=slot,
        crypto=native_crypto,
        reason="vault_slot_deploy_native_reconcile",
    )
    if balance is None or balance.value <= 0:
        return False

    try:
        schedule = VaultSlotCollectSchedule.ensure_pending_due_now(
            chain=slot.chain,
            vault_slot=slot,
            crypto=native_crypto,
        )
    except Exception as exc:  # noqa: BLE001
        logger.warning(
            "VaultSlot 部署后发现原生币滞留，但排队归集失败",
            chain=slot.chain.code,
            vault_slot_id=slot.pk,
            crypto=getattr(native_crypto, "symbol", None),
            balance_value=str(balance.value),
            error=str(exc),
        )
        return False

    logger.warning(
        "VaultSlot 部署后发现原生币滞留，已排队归集",
        schedule_id=schedule.pk,
        chain=slot.chain.code,
        vault_slot_id=slot.pk,
        crypto=getattr(native_crypto, "symbol", None),
        balance_value=str(balance.value),
    )
    return True


def mark_deployed_by_task(tx_task: TxTask) -> bool:
    slot = VaultSlot.objects.filter(deploy_tx_task=tx_task).first()
    if slot is None:
        return False
    return mark_deployed(slot)


def expedite_pending_collects(*, slot_pk: int) -> int:
    """部署确认后把该槽位 pending 的归集计划拨到当前时间,免等退避窗口。

    未部署槽位的归集会被前置闸门 defer_retry 推迟(最长 10 分钟);部署一确认就把
    due_at 拨回当前,下一轮 dispatch_due_collects 立即清扫。走「归集触发部署」路径时聚合
    窗口在部署调度前已自然走完,不受影响;仅 EVM 原生预部署路径上,若入账恰好
    出现在部署确认前的极窄窗口内,首笔归集会提前一次,代价只是一笔小额清扫。
    """
    return VaultSlotCollectSchedule.objects.filter(
        vault_slot_id=slot_pk,
        tx_task__isnull=True,
    ).update(due_at=timezone.now())


def mark_deployed_if_on_chain_for_task(tx_task: TxTask) -> bool:
    slot = (
        VaultSlot.objects.select_related("chain").filter(deploy_tx_task=tx_task).first()
    )
    if slot is None:
        return False
    if slot.is_deployed:
        return True
    backend = get_backend(slot.chain)
    try:
        deployed = backend.is_deployed_on_chain(chain=slot.chain, address=slot.address)
    except Exception as exc:  # noqa: BLE001
        logger.warning(
            "VaultSlot 部署失败后链上状态检查失败",
            chain=slot.chain.code,
            vault_slot_id=slot.pk,
            tx_task_id=tx_task.pk,
            error=str(exc),
        )
        return False
    if not deployed:
        return False
    return mark_deployed(slot)


def schedule_collect_for_slot(
    *,
    chain: Chain,
    crypto,
    slot: VaultSlot,
) -> VaultSlotCollectSchedule | None:
    # 原生币在 CryptoOnChain 里 address="" 是正常形态，不算「未部署」；只有非原生币
    # 缺合约地址才是真正的未配置，拒绝调度。原生币归集由 collect(address(0)) 承载。
    if not crypto.address(chain) and not is_chain_native_crypto(
        chain=chain,
        crypto=crypto,
    ):
        raise RuntimeError(
            f"Crypto {crypto.symbol} 未部署在链 {chain.code}，无法调度 VaultSlot 归集"
        )

    return VaultSlotCollectSchedule.ensure_pending(
        chain=chain,
        vault_slot=slot,
        crypto=crypto,
    )


def create_collect_tx_task_for_slot(
    *, chain: Chain, crypto, slot: VaultSlot, collect_gas_hint: int | None = None
) -> TxTask:
    # 原生币在 CryptoOnChain 里 address="" 是正常形态，不算「未部署」；只有非原生币
    # 缺合约地址才是真正的未配置，拒绝调度。原生币归集由 collect(address(0)) 承载。
    if not crypto.address(chain) and not is_chain_native_crypto(
        chain=chain,
        crypto=crypto,
    ):
        raise RuntimeError(
            f"Crypto {crypto.symbol} 未部署在链 {chain.code}，无法调度 VaultSlot 归集"
        )
    return get_backend(chain).create_collect_tx_task(
        chain=chain,
        crypto=crypto,
        slot=slot,
        collect_gas_hint=collect_gas_hint,
    )


def estimate_collect_gas_for_slot(
    *, chain: Chain, crypto, slot: VaultSlot
) -> int | None:
    """按链后端估算归集 gas 上浮值；EVM 走链上 estimate，Tron 恒为 None。"""
    return get_backend(chain).estimate_collect_gas(
        chain=chain,
        crypto=crypto,
        slot=slot,
    )


def can_create_collect_tx_task(*, chain: Chain, slot: VaultSlot) -> bool:
    """归集前置闸门:已部署放行;未部署先转入部署流,本轮归集延迟退避重试。

    归集的核心路径是「部署是归集的前置状态」:slot 未部署时不归集,改为触发
    schedule_deploy。schedule_deploy 自带行锁、deploy_tx_task 判重与链上已部署
    检查;若链上已有合约会当场翻转 is_deployed,此时本轮直接放行,不必再等下一个
    退避窗口。任何异常(RPC 故障、vault 未配置等)都按「暂不可归集」处理,由调度
    退避消化,不让单个槽位的故障打断整批调度。
    """
    if slot.is_deployed:
        return True
    try:
        schedule_deploy(slot.pk)
    except Exception as exc:  # noqa: BLE001
        logger.warning(
            "VaultSlot 归集前部署调度失败,本轮归集延迟",
            chain=chain.code,
            vault_slot_id=slot.pk,
            error=str(exc),
        )
        return False
    # schedule_deploy 的链上检查可能已当场把 is_deployed 翻为 True。
    slot.refresh_from_db(fields=["is_deployed"])
    return slot.is_deployed


def validate_supported_chain(chain: Chain) -> None:
    if chain.type not in {ChainType.EVM, ChainType.TRON}:
        raise ValueError("VaultSlot 仅支持 EVM / Tron 链")


def get_backend(chain: Chain) -> VaultSlotBackend:
    # 各链族在 AppConfig.ready() 里登记自己的 VaultSlot 后端（见 chains.registry）。
    try:
        return get_chain_family(chain.type).vault_slot_backend
    except ValueError:
        raise ValueError("VaultSlot 仅支持 EVM / Tron 链") from None


# 商户用自己的钱包部署 / 归集后，等交易稳定上链再读链上真值；60 秒覆盖 Tron 固化与常见 EVM 确认。
MANUAL_OPERATION_REFRESH_DELAY_SECONDS = 60


def schedule_refresh_after_manual_operation(
    slot: VaultSlot, *, deploy_tx_hash: str | None = None
) -> None:
    """商户在系统外发起部署 / 归集后，延迟同步该 VaultSlot 的部署状态与余额快照。

    外部交易不是引擎的 TxTask，部署回执与归集匹配器都识别不到，is_deployed 与
    VaultSlotBalance 会一直停在旧值。这里只把「去链上看一眼」排进队列：不采信调用方
    提供的任何结果，任务执行时一律以链上真值为准。同一槽位的普通刷新合并；
    部署通知按槽位和规范化后的交易哈希去重，替换交易不会被旧哈希的待执行任务吞掉。
    """
    from chains.tasks import MANUAL_REFRESH_VAULT_SLOT_TASK  # noqa: PLC0415
    from chains.tasks import job_lock  # noqa: PLC0415
    from chains.tasks import refresh_vault_slot_after_manual_operation  # noqa: PLC0415

    queueing_lock = job_lock(MANUAL_REFRESH_VAULT_SLOT_TASK, slot.pk)
    if deploy_tx_hash:
        # 同一链上哈希的大小写、0x 前缀差异不能重复入队；钱包加速产生的新哈希
        # 必须独立排队，旧哈希可能一直没有回执，不能替新哈希完成补账。
        deploy_tx_hash = "0x" + deploy_tx_hash.lower().removeprefix("0x")
        queueing_lock = f"{queueing_lock}:deploy:{deploy_tx_hash}"
    defer_once(
        refresh_vault_slot_after_manual_operation,
        queueing_lock=queueing_lock,
        schedule_at=timezone.now()
        + timedelta(seconds=MANUAL_OPERATION_REFRESH_DELAY_SECONDS),
        slot_pk=slot.pk,
        deploy_tx_hash=deploy_tx_hash,
    )


def refresh_vault_slot_from_chain(
    slot_pk: int, *, deploy_tx_hash: str | None = None
) -> None:
    """按链上真值同步 VaultSlot：补建外部部署前的原生币入账、翻转部署状态、刷新余额快照。

    部署前打进预测地址的 EVM 原生币只记录在工厂部署事件里，引擎自己部署时由回执处理器
    入账；商户外部部署时由这里按部署哈希补建（后端自行读回执校验，幂等），必须先于
    余额刷新，否则资金被归集后充值记录、通知与计费都会缺失。
    部署翻转复用 mark_deployed（会顺带提前到期的归集计划；余额已被商户扫空时，
    归集前的阈值检查会自然跳过，不产生平台归集）。余额只刷新已有快照的币种：
    商户归集的必然是快照里有余额的币种。
    """
    from chains.vault_slot_balances import refresh_vault_slot_balance  # noqa: PLC0415

    slot = VaultSlot.objects.select_related("chain", "project").get(pk=slot_pk)
    backend = get_backend(slot.chain)
    if deploy_tx_hash:
        backend.record_external_deploy(slot=slot, tx_hash=deploy_tx_hash)
    if not slot.is_deployed and backend.is_deployed_on_chain(
        chain=slot.chain, address=slot.address
    ):
        mark_deployed(slot)
    for balance in slot.balances.select_related("crypto"):
        refresh_vault_slot_balance(slot=slot, crypto=balance.crypto)


def enable_chain_auto_collect(chain: Chain) -> int:
    """开启本链平台自动归集，返回被拨回立即执行的 pending 归集计划数。

    关闭期间计划一直按退避窗口顺延；开启后拨回当前，下一轮调度即开始部署 + 归集，
    不必再等最长一个退避窗口。
    """
    with db_transaction.atomic():
        Chain.objects.filter(pk=chain.pk).update(auto_collect_enabled=True)
        expedited = VaultSlotCollectSchedule.objects.filter(
            chain=chain, tx_task__isnull=True
        ).update(due_at=timezone.now())
    chain.auto_collect_enabled = True
    return expedited


def disable_chain_auto_collect(chain: Chain) -> int:
    """关闭本链平台自动归集，返回被终止的未广播 Tron 部署 / 归集任务数。

    关闭后归集调度在部署闸门前即被拦下（见 VaultSlotCollectSchedule.try_dispatch_collect），
    平台热钱包不再为本链新建部署 / 归集交易。已排队的任务要一并终止：它们多因热钱包
    资源不足卡在队列里，一旦资源到位就会自行发出，违背「平台不再代付」。

    只终止 Tron 任务：Tron 没有 nonce，单笔任务终局不影响其他交易。EVM 排队任务已占用
    nonce，终止会留下 nonce 空洞卡死该热钱包后续全部交易，故 EVM 只拦新任务、存量照常发完。
    """
    Chain.objects.filter(pk=chain.pk).update(auto_collect_enabled=False)
    chain.auto_collect_enabled = False
    if chain.type != ChainType.TRON:
        return 0
    task_pks = list(
        TxTask.objects.filter(
            chain=chain,
            status=TxTaskStatus.QUEUED,
            tx_hash__isnull=True,
            tx_type__in=(TxTaskType.VaultSlotDeploy, TxTaskType.VaultSlotCollect),
        ).values_list("pk", flat=True)
    )
    return sum(cancel_unbroadcast_tron_task(task_pk) for task_pk in task_pks)


def cancel_unbroadcast_tron_task(task_pk: int) -> bool:
    """把一笔从未广播的 Tron 部署 / 归集任务置为失败终局，返回是否真正终止。

    与广播互斥：Tron 签名后经 persist_signed_payload 锁住同一任务行，复核未终局才写入
    tx_hash。这里同样先锁行、复核仍是「待提交且没有 hash」再终局：广播方先拿到锁则 hash
    已写入、此处跳过；此处先终局则广播方看到终局后放弃发送。

    归集任务终局后立即为同一槽位 × 币种补一条 pending 计划：否则余额对账会把它当作
    「最近一次归集失败、等待人工重试」反复告警；新计划在开关关闭期间被闸门顺延，
    重新开启后自动执行。部署任务无需补偿：schedule_deploy 遇到已失败的部署任务会重新建。
    """
    with db_transaction.atomic():
        task = (
            TxTask.objects.select_for_update()
            .filter(pk=task_pk, status=TxTaskStatus.QUEUED, tx_hash__isnull=True)
            .first()
        )
        if task is None:
            return False
        if not TxTask.mark_finalized_failed(
            task_id=task.pk, expected_status=TxTaskStatus.QUEUED
        ):
            return False
        if task.tx_type == TxTaskType.VaultSlotCollect:
            schedule = VaultSlotCollectSchedule.objects.filter(tx_task=task).first()
            if schedule is not None:
                VaultSlotCollectSchedule.ensure_pending(
                    chain=schedule.chain,
                    vault_slot=schedule.vault_slot,
                    crypto=schedule.crypto,
                )
    logger.info(
        "已终止未广播的 Tron VaultSlot 任务（平台自动归集已关闭）",
        tx_task_id=task_pk,
        tx_type=task.tx_type,
        chain_id=task.chain_id,
    )
    return True
