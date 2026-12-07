"""SaaS 模式下，对锁定操作（deposit）做权限校验。

设计原则（高可用优先，availability over consistency）：
- IS_SAAS=False 视为未对接 SaaS（自托管），直接放行
- 缓存值带 `_fetched_at` 时间戳；判定完全基于缓存
- 命中缓存且 fetched_at 落后 > REFRESH_AFTER：提交后台刷新，本次仍按旧缓存判定
- 未命中缓存：默认放行，并提交后台刷新（让下次有数据可用）
- 后台刷新失败只 log，不破坏旧缓存；同一 appid REFRESH_AFTER 秒内只提交一次

后台刷新跑在本进程的单线程执行器里，不进任务队列：刷新是缓存维护，不是业务事件。
check_saas_permission 在 ATOMIC_REQUESTS 的请求事务里调用，缓存显示冻结时抛
ACCOUNT_FROZEN，请求事务随之回滚——若刷新在事务内入队，会跟着一起回滚：商户在 SaaS
已解冻，xcash 却每次请求都拒绝、每次都刷新失败，要等缓存 TTL 过期才恢复。刷新只读写
缓存与 HTTP、不碰数据库，与请求事务完全解耦。进程回收时排队中的刷新会丢失，去重锁
REFRESH_AFTER 秒后过期，下一个请求会重新提交。

这样设计的目的：SaaS 暂时不可用不会阻塞 xcash 主链路；权限变更靠异步刷新在秒级生效。

关于缓存 TTL：新鲜度由 `_fetched_at` + 异步刷新负责，TTL 只是防止条目永久滞留的
兜底，因此必须显著长于刷新周期。TTL 若取得很短（曾经是 10s），一旦刷新任务因队列
积压或 SaaS 短暂 5xx 没能按时完成，缓存条目就会消失——而缓存缺失走的是 fail-open
放行分支，等于被冻结的商户在空窗期恢复全部权限。让 stale 缓存继续拒绝，比让它消失
后放行安全得多。
"""

from __future__ import annotations

import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import httpx
import structlog
from django.conf import settings
from django.core.cache import cache

from common import http_client
from common.error_codes import ErrorCode
from common.exceptions import APIError

logger = structlog.get_logger()

# SaaS 侧 endpoint 路径；SAAS_CALLBACK_URL 只配 scheme+host
_SAAS_PERMISSION_PATH = "/callbacks/xcash/permission"

# fetched_at 落后超过此秒数即提交后台刷新；同时也是去重锁 TTL
REFRESH_AFTER = 5
# 权限缓存条目的存活上限。远大于 REFRESH_AFTER：新鲜度由异步刷新保证，
# 这里只防条目永久滞留，绝不能短到让刷新一慢缓存就消失、进而 fail-open 放行。
PERMISSION_CACHE_TTL = 3600
# 「已开通原生币收款」的长期记录存活时间。SaaS 侧 predeploy 一经开通长期有效，
# 这里记住最近一次明确的开通结果，SaaS 长时间不可达、权限缓存过期后已开通商户照常收款；
# 每次成功刷新都会续期，SaaS 明确下发 predeploy=False 时立即删除。
PREDEPLOY_GRANTED_TTL = 30 * 24 * 3600

_TIMEOUT = httpx.Timeout(connect=2.0, read=3.0, write=3.0, pool=5.0)

# 后台刷新执行器：按进程惰性创建并记录创建者 pid，fork 出的子进程首次使用时重建
# （与 common.http_client 相同的处理）。单线程即可：刷新按 appid 去重，量很小。
_refresh_executor: ThreadPoolExecutor | None = None
_refresh_executor_pid: int | None = None
_refresh_executor_lock = threading.Lock()


def refresh_executor() -> ThreadPoolExecutor:
    global _refresh_executor, _refresh_executor_pid  # noqa: PLW0603
    pid = os.getpid()
    if _refresh_executor is None or _refresh_executor_pid != pid:
        with _refresh_executor_lock:
            if _refresh_executor is None or _refresh_executor_pid != pid:
                _refresh_executor = ThreadPoolExecutor(
                    max_workers=1,
                    thread_name_prefix="saas-permission",
                )
                _refresh_executor_pid = pid
    return _refresh_executor


def _cache_key(appid: str) -> str:
    return f"saas:permission:{appid}"


def _predeploy_granted_key(appid: str) -> str:
    return f"saas:predeploy_granted:{appid}"


def _refresh_lock_key(appid: str) -> str:
    return f"saas:permission:refresh_lock:{appid}"


def _schedule_refresh(appid: str) -> None:
    """提交后台刷新；同一 appid 在 REFRESH_AFTER 秒内只提交一次。"""
    # cache.add 是原子操作：仅当 key 不存在时写入并返回 True，避免并发请求重复提交
    if cache.add(_refresh_lock_key(appid), "1", REFRESH_AFTER):
        refresh_executor().submit(refresh_saas_permission, appid=appid)


def _read_saas_perm(appid: str) -> dict | None:
    """读取 SaaS 权限缓存，必要时触发后台刷新。

    Returns:
        None: 自托管、未对接 SaaS、或冷缓存（fail-open 场景）
        dict: 缓存中的权限数据
    """
    if not settings.IS_SAAS or not appid:
        return None

    perm = cache.get(_cache_key(appid))
    if perm is None:
        _schedule_refresh(appid)
        return None

    fetched_at = perm.get("_fetched_at", 0)
    if time.time() - fetched_at > REFRESH_AFTER:
        _schedule_refresh(appid)

    return perm


def check_saas_permission(
    *,
    appid: str,
    action: str,
) -> None:
    """对锁定操作做权限校验。

    Args:
        appid: xcash Project appid
        action: 调用方业务动作名；当前仅用于日志/调用语义区分，权限判定只看冻结态。

    Raises:
        APIError: 用户已 frozen / appid 缺失

    Returns:
        None — 不抛异常即放行
    """
    # 自托管模式：未对接 SaaS，所有功能默认开放
    if not settings.IS_SAAS:
        return

    # 防御：appid 缺失（header 没传 / 中间件未过滤）→ 直接 INVALID_APPID
    if not appid:
        raise APIError(ErrorCode.INVALID_APPID)

    perm = _read_saas_perm(appid)
    if perm is None:
        return

    if perm.get("frozen"):
        raise APIError(ErrorCode.ACCOUNT_FROZEN)


def is_saas_frozen(*, appid: str) -> bool:
    """读取 SaaS 是否已冻结该项目对应的商户（不抛异常的冻结判断）。

    给异步任务这类没有请求上下文、不能靠 APIError 拒绝的调用方用；判定口径与
    check_saas_permission 一致：自托管、appid 缺失、冷缓存都按未冻结处理（fail-open），
    只有缓存里明确 frozen=True 才返回 True。
    """
    perm = _read_saas_perm(appid)
    if perm is None:
        return False
    return bool(perm.get("frozen"))


def get_saas_deposit_customer_limit(*, appid: str) -> int | None:
    """读取 SaaS 下发的充值 Customer 软限额。

    None 表示无限：包括自托管、冷缓存、老缓存缺 key、SaaS 下发 null 或非法值。
    0 是有效限额，表示不允许新增充值 Customer。
    """
    perm = _read_saas_perm(appid)
    if perm is None:
        return None

    raw_limit = perm.get("max_deposit_customers")
    if raw_limit in (None, ""):
        return None
    try:
        limit = int(raw_limit)
    except (TypeError, ValueError):
        return None
    return limit if limit >= 0 else None


def get_saas_aml_supported(*, appid: str) -> bool:
    """读取 SaaS 是否支持 AML 查询（SaaS 侧 AML 单价为 0 即暂不支持）。

    缺省按支持处理：自托管、冷缓存、老缓存缺 key 都返回 True，避免 SaaS 升级前后
    已开启 AML 的项目被静默关掉筛查；只有 SaaS 明确下发 False 才跳过。
    """
    perm = _read_saas_perm(appid)
    if perm is None:
        return True
    return perm.get("aml_supported", True) is not False


def get_saas_auto_collect_enabled(*, appid: str) -> bool:
    """读取 SaaS 是否允许引擎为该项目自动部署 / 归集 VaultSlot。

    SaaS 按商户余额下发：余额不足以覆盖链上 gas 时关闭，避免平台热钱包替低价值
    商户垫付 gas 后收不回。关闭后商户仍可在商户中心用自己的钱包手动归集。
    缺省按开启处理：自托管、冷缓存、老缓存缺 key 都返回 True，避免 SaaS 升级前后
    或 SaaS 短暂不可达时全平台归集停摆；只有 SaaS 明确下发 False 才暂停。
    """
    perm = _read_saas_perm(appid)
    if perm is None:
        return True
    return perm.get("auto_collect", True) is not False


def get_saas_predeploy_enabled(*, appid: str) -> bool:
    """读取 SaaS 是否允许引擎代付 gas 预部署 EVM 原生币收款合约。

    EVM 原生币收款地址必须先部署 VaultSlot 才能识别入账，部署 gas 由平台热钱包垫付，
    而地址由商户按 uid 随意索取。SaaS 按商户累计充值下发 predeploy：从未付费的账号
    不予垫付，挡住批量注册空账号白耗热钱包。

    与其他开关的 fail-open 不同，冷缓存在这里按「未开通」处理：新注册的项目首次请求
    必然是冷缓存，若照常放行，刷号者每个新号都能先白耗一轮 gas。判定顺序：
    - 自托管（IS_SAAS=False）或 appid 缺失：放行。
    - 权限缓存命中：按缓存判定；老版本 SaaS 未下发该 key 时放行，避免先升级引擎时
      全平台原生币收款停摆。
    - 冷缓存但有「已开通」长期记录：放行。权限缓存在 SaaS 不可达时不会续期，一小时后
      全部过期；SaaS 侧开通又是长期有效的，靠这条记录让已开通商户不受 SaaS 故障影响。
    - 都没有：同步向 SaaS 拉一次（超时数秒），拉不到才拒绝。
    """
    if not settings.IS_SAAS or not appid:
        return True
    perm = _read_saas_perm(appid)
    if perm is None:
        if cache.get(_predeploy_granted_key(appid)):
            return True
        perm = fetch_saas_permission_now(appid=appid)
        if perm is None:
            logger.warning("saas_predeploy_permission_unavailable", appid=appid)
            return False
    return perm.get("predeploy", True) is not False


def fetch_saas_permission_now(*, appid: str) -> dict | None:
    """同步向 SaaS 拉取权限并写入缓存，返回拉到的权限；拉取失败返回 None。

    只给冷缓存时必须当场判定、不能 fail-open 的开关用（见 get_saas_predeploy_enabled）；
    常规路径仍走后台刷新，不阻塞主链路。
    """
    refresh_saas_permission(appid=appid)
    return cache.get(_cache_key(appid))


def get_saas_invoice_vault_slot_limit(*, appid: str) -> int | None:
    """读取 SaaS 下发的账单 VaultSlot 单项目单链上限。

    None 表示回退 Xcash SystemSettings：包括自托管、冷缓存、老缓存缺 key、
    SaaS 下发 null/0 或非法值。
    """
    perm = _read_saas_perm(appid)
    if perm is None:
        return None

    raw_limit = perm.get("max_invoice_vault_slots_per_chain")
    if raw_limit in (None, ""):
        return None
    try:
        limit = int(raw_limit)
    except (TypeError, ValueError):
        return None
    return limit if limit > 0 else None


def refresh_saas_permission(*, appid: str) -> None:
    """从 SaaS 拉取最新 permission 并覆写缓存（在后台执行器里运行）。

    失败只 log，不重试也不清缓存——下一次主调用发现 stale 会再次提交。执行器里的
    异常不会被任何人取走，所以这里兜住全部异常并记录。
    """
    if not settings.IS_SAAS:
        return

    try:
        perm = _fetch_from_saas(appid)
        perm["_fetched_at"] = time.time()
        cache.set(_cache_key(appid), perm, PERMISSION_CACHE_TTL)
        # 只跟随 SaaS 的明确结果维护「已开通」记录：缺 key（老版本 SaaS）不动它
        predeploy = perm.get("predeploy")
        if predeploy is True:
            cache.set(_predeploy_granted_key(appid), True, PREDEPLOY_GRANTED_TTL)
        elif predeploy is False:
            cache.delete(_predeploy_granted_key(appid))
    except httpx.HTTPError as exc:
        # SaaS 暂时不可达：保留旧缓存继续兜底，下次主调用还会提交新刷新
        logger.warning("saas_permission_refresh_failed", appid=appid, error=str(exc))
    except Exception:
        logger.exception("saas_permission_refresh_crashed", appid=appid)


def _fetch_from_saas(appid: str) -> dict:
    url = f"{settings.SAAS_CALLBACK_URL.rstrip('/')}{_SAAS_PERMISSION_PATH}"
    resp = http_client.post(
        url,
        timeout=_TIMEOUT,
        json={"appid": appid},
        headers={
            "Authorization": f"Bearer {settings.SAAS_API_TOKEN}",
            "Content-Type": "application/json",
        },
    )
    resp.raise_for_status()
    try:
        data = resp.json()
    except ValueError as exc:
        # 非 JSON 响应（502 HTML 网关页等）→ 包成 HTTPError 让调用方按"SaaS 不可达"处理
        raise httpx.HTTPError(f"non-JSON response: {exc}") from exc
    if not isinstance(data, dict):
        raise httpx.HTTPError(f"unexpected response type: {type(data).__name__}")
    return data
