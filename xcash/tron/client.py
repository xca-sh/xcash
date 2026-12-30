from __future__ import annotations

import json
import time

import httpx
import structlog
from django.conf import settings

from chains.constants import TRON_MAINNET_BASE_URL
from chains.constants import TRON_TESTNET_BASE_URL
from common import http_client
from common.tron_codec import TronAddressCodec

logger = structlog.get_logger()

# HTTP 失败时的退避时长（秒），数组长度即"最多重试次数"。
# 初次失败 → 等 0.2s 重试 → 等 0.8s 重试 → 仍失败上抛，整体上限约 1s 的等待开销。
_TRON_HTTP_RETRY_BACKOFF_SECONDS = (0.2, 0.8)


class TronClientError(RuntimeError):
    """Tron HTTP 客户端异常。"""


def describe_http_error(exc: Exception) -> str:
    """把 HTTP 异常概括成可写日志的文本，只含状态码或异常类名。

    第三方节点的密钥通常就在 URL 路径里，而 httpx 的异常文本会带完整 URL，
    因此不能把 str(exc) 写进日志、异常信息或 Chain.scan_last_error。
    """
    if isinstance(exc, httpx.HTTPStatusError):
        return f"HTTP {exc.response.status_code}"
    return type(exc).__name__


class TronHttpClient:
    # 主网地址作为兜底；真实 Chain 走 chain.tron_base_url（自定义 RPC 优先）。
    BASE_URL = TRON_MAINNET_BASE_URL

    def __init__(self, *, chain):
        self.chain = chain
        self.base_url = getattr(chain, "tron_base_url", "") or self.BASE_URL
        self.timeout = settings.TRON_RPC_TIMEOUT

    @property
    def is_trongrid(self) -> bool:
        return self.base_url in (TRON_MAINNET_BASE_URL, TRON_TESTNET_BASE_URL)

    @property
    def jsonrpc_url(self) -> str:
        """eth_* 接口地址：TronGrid 挂在 /jsonrpc，自定义节点（如 dRPC）与 HTTP 接口同址。"""
        return f"{self.base_url}/jsonrpc" if self.is_trongrid else self.base_url

    def _headers(self) -> dict[str, str]:
        headers = {
            "Accept": "application/json",
            "Content-Type": "application/json",
        }
        # tron_api_key 是 TronGrid 的密钥，只发给 TronGrid；自定义节点不得收到它。
        if self.is_trongrid and self.chain.tron_api_key:
            headers["TRON-PRO-API-KEY"] = self.chain.tron_api_key
        return headers

    @staticmethod
    def _is_retriable_http_error(exc: Exception) -> bool:
        """4xx 客户端错误（除 408 / 429）属永久性错误，不重试；其余 HTTP 错误视为瞬时。

        409 / 422 等也属客户端责任范畴，重试只会重复触发；429 受限要等节点退避后再发，
        和 5xx / 网络层超时归为可重试。
        """
        if isinstance(exc, httpx.HTTPStatusError):
            status = exc.response.status_code
            return not (400 <= status < 500 and status not in (408, 429))
        return isinstance(exc, httpx.HTTPError)

    def _request_with_retry(
        self,
        *,
        method: str,
        url: str,
        request_label: str,
        params: dict | None = None,
        json_body: dict | None = None,
    ) -> httpx.Response:
        """统一封装 Tron HTTP 调用的指数退避重试 + raise_for_status。

        非瞬时错误（4xx 客户端错误）立即上抛，瞬时错误（5xx / 429 / 网络层超时 / 连接）
        按 _TRON_HTTP_RETRY_BACKOFF_SECONDS 退避重试，最多尝试 3 次。

        上抛时一律 from None 切断异常链：原始 httpx 异常带完整 URL（可能含节点密钥），
        保留它会让 logger.exception 的 traceback 把密钥打进日志。
        """
        last_exc: Exception | None = None
        max_attempts = len(_TRON_HTTP_RETRY_BACKOFF_SECONDS) + 1
        chain_code = getattr(self.chain, "code", None) or getattr(
            self.chain,
            "chain",
            "unknown",
        )
        for attempt in range(max_attempts):
            try:
                # 复用进程级共享 Client（见 common.http_client）：Tron 扫描每块都要发请求，
                # 每次新建客户端要多付一次 SSLContext 构造与 TCP+TLS 握手。
                if method == "GET":
                    response = http_client.get(
                        url,
                        headers=self._headers(),
                        timeout=self.timeout,
                        params=params,
                    )
                elif method == "POST":
                    response = http_client.post(
                        url,
                        headers=self._headers(),
                        timeout=self.timeout,
                        params=params,
                        json=json_body,
                    )
                else:
                    raise ValueError(  # noqa: TRY301
                        f"unsupported HTTP method: {method}"
                    )
            except Exception as exc:  # noqa: BLE001
                if not self._is_retriable_http_error(exc):
                    raise TronClientError(
                        f"{request_label} from {chain_code}: {describe_http_error(exc)}"
                    ) from None
                last_exc = exc
                if attempt == max_attempts - 1:
                    break
                backoff_seconds = _TRON_HTTP_RETRY_BACKOFF_SECONDS[attempt]
                logger.warning(
                    "Tron HTTP 调用失败，准备重试",
                    chain=chain_code,
                    request=request_label,
                    attempt=attempt + 1,
                    backoff_seconds=backoff_seconds,
                    error=describe_http_error(exc),
                )
                time.sleep(backoff_seconds)
            else:
                try:
                    response.raise_for_status()
                except httpx.HTTPStatusError as exc:
                    if not self._is_retriable_http_error(exc):
                        raise TronClientError(
                            f"{request_label} from {chain_code}: "
                            f"{describe_http_error(exc)}"
                        ) from None
                    last_exc = exc
                    if attempt == max_attempts - 1:
                        break
                    backoff_seconds = _TRON_HTTP_RETRY_BACKOFF_SECONDS[attempt]
                    logger.warning(
                        "Tron HTTP 调用失败，准备重试",
                        chain=chain_code,
                        request=request_label,
                        attempt=attempt + 1,
                        backoff_seconds=backoff_seconds,
                        error=describe_http_error(exc),
                    )
                    time.sleep(backoff_seconds)
                else:
                    return response

        raise TronClientError(
            f"{request_label} from {chain_code}: {describe_http_error(last_exc)}"
        ) from None

    def get_energy_fee(self) -> int:
        """读取当前 sun/Energy 单价；缺失或异常时拒绝构造能量预算。"""
        response = self._request_with_retry(
            method="GET",
            url=f"{self.base_url}/wallet/getchainparameters",
            request_label="failed to fetch chain parameters",
        )
        try:
            payload = response.json()
            for parameter in payload["chainParameter"]:
                if parameter.get("key") == "getEnergyFee":
                    value = parameter.get("value")
                    if type(value) is int and value > 0:
                        return value
                    break
        except (ValueError, TypeError, KeyError, AttributeError) as exc:
            raise TronClientError(f"invalid energy fee from {self.chain.code}") from exc
        raise TronClientError(f"invalid energy fee from {self.chain.code}")

    def get_latest_solid_block_number(self) -> int:
        response = self._request_with_retry(
            method="GET",
            url=f"{self.base_url}/walletsolidity/getnowblock",
            request_label="failed to fetch latest solid block",
        )
        payload = response.json()
        try:
            block_number = int(
                ((payload.get("block_header") or {}).get("raw_data") or {}).get(
                    "number",
                    0,
                )
            )
        except (TypeError, ValueError) as exc:
            raise TronClientError(
                f"invalid latest solid block from {self.chain.code}"
            ) from exc
        if block_number <= 0:
            raise TronClientError(f"invalid latest solid block from {self.chain.code}")
        return block_number

    def get_solid_block_id(self, *, block_number: int) -> str:
        payload = self.get_solid_block_header(block_number=block_number)
        block_id = ""
        if isinstance(payload, dict):
            block_id = str(payload.get("blockID") or "").strip().lower()
        if len(block_id) != 64:
            raise TronClientError(f"invalid solid block id from {self.chain.code}")
        return block_id

    def get_solid_block_header(self, *, block_number: int) -> dict:
        """拉取已固化块的 blockID 与块头，不含交易。

        主网整块约 440KB，只取块头约 0.5KB；回执确认、重组判定这些只要
        blockID / 时间戳的场景不必下载整块。
        """
        response = self._request_with_retry(
            method="POST",
            url=f"{self.base_url}/walletsolidity/getblock",
            request_label="failed to fetch solid block header",
            json_body={"id_or_num": str(block_number), "detail": False},
        )
        # 节点对尚未固化的块返回 {}，由调用方按「拿不到 blockID」报错。
        return response.json()

    def get_solid_blocks(self, *, from_block: int, to_block: int) -> list[dict]:
        """一次拉取 [from_block, to_block]（含两端）的已固化整块，按块号升序返回。

        节点落后时只会返回它已固化的那几块，对整段都在未来的区间甚至可能返回区间外的
        块，且都不报错。故要求返回的块号与请求区间逐一相等，少块、多块、错块一律抛错，
        绝不让调用方把没拿到的块当成已扫过。
        """
        response = self._request_with_retry(
            method="POST",
            url=f"{self.base_url}/walletsolidity/getblockbylimitnext",
            request_label="failed to fetch solid blocks",
            # 该接口的 endNum 是开区间。
            json_body={"startNum": from_block, "endNum": to_block + 1},
        )
        try:
            blocks = sorted(
                response.json().get("block") or [],
                key=lambda block: block["block_header"]["raw_data"]["number"],
            )
            block_numbers = [
                block["block_header"]["raw_data"]["number"] for block in blocks
            ]
        except (ValueError, TypeError, KeyError, AttributeError) as exc:
            raise TronClientError(
                f"invalid solid blocks from {self.chain.code}"
            ) from exc
        if block_numbers != list(range(from_block, to_block + 1)):
            raise TronClientError(
                f"incomplete solid blocks {from_block}-{to_block} from {self.chain.code}"
            )
        return blocks

    def get_event_logs(
        self,
        *,
        from_block: int,
        to_block: int,
        contract_addresses: list[str],
        topic0: str,
    ) -> list[dict]:
        """用 eth_getLogs 查询 [from_block, to_block] 内指定合约（base58）的事件日志。

        该接口读的是全节点数据而非固化数据面，节点落后时会把区间上界静默截到自己的
        链头、只返回部分日志。结果只能当作索引，完整性与归属由调用方对照固化块核验。
        """
        response = self._request_with_retry(
            method="POST",
            url=self.jsonrpc_url,
            request_label="failed to fetch event logs",
            json_body={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "eth_getLogs",
                "params": [
                    {
                        "fromBlock": hex(from_block),
                        "toBlock": hex(to_block),
                        "address": [
                            f"0x{TronAddressCodec.base58_to_hex41(address)[2:]}"
                            for address in contract_addresses
                        ],
                        "topics": [f"0x{topic0}"],
                    }
                ],
            },
        )
        # JSON-RPC 的错误随 HTTP 200 返回（如结果超过 10000 条），绝不能当作没有日志。
        payload = response.json()
        logs = payload.get("result") if isinstance(payload, dict) else None
        if not isinstance(logs, list):
            error = payload.get("error") if isinstance(payload, dict) else None
            error_code = error.get("code") if isinstance(error, dict) else None
            raise TronClientError(
                f"invalid event logs from {self.chain.code}: error code {error_code}"
            )
        return logs

    def get_transaction_info_by_id(self, tx_hash: str) -> dict:
        response = self._request_with_retry(
            method="POST",
            url=f"{self.base_url}/walletsolidity/gettransactioninfobyid",
            request_label="failed to fetch transaction info",
            json_body={"value": tx_hash},
        )
        return response.json()

    def get_account(self, *, address: str) -> dict:
        response = self._request_with_retry(
            method="POST",
            url=f"{self.base_url}/wallet/getaccount",
            request_label="failed to fetch account",
            json_body={"address": address, "visible": True},
        )
        return response.json()

    def get_account_resource(self, *, address: str) -> dict:
        response = self._request_with_retry(
            method="POST",
            url=f"{self.base_url}/wallet/getaccountresource",
            request_label="failed to fetch account resource",
            json_body={"address": address, "visible": True},
        )
        return response.json()

    def get_contract(self, *, address: str) -> dict:
        response = self._request_with_retry(
            method="POST",
            url=f"{self.base_url}/wallet/getcontract",
            request_label="failed to fetch contract",
            json_body={"value": address, "visible": True},
        )
        return response.json()

    def trigger_constant_contract(
        self,
        *,
        owner_address: str,
        contract_address: str,
        function_selector: str,
        parameter: str,
    ) -> dict:
        response = self._request_with_retry(
            method="POST",
            url=f"{self.base_url}/wallet/triggerconstantcontract",
            request_label="failed to trigger constant contract",
            json_body={
                "owner_address": owner_address,
                "contract_address": contract_address,
                "function_selector": function_selector,
                "parameter": parameter,
                "visible": True,
            },
        )
        return response.json()

    def trigger_smart_contract(
        self,
        *,
        owner_address: str,
        contract_address: str,
        function_selector: str,
        parameter: str,
        fee_limit: int,
    ) -> dict:
        response = self._request_with_retry(
            method="POST",
            url=f"{self.base_url}/wallet/triggersmartcontract",
            request_label="failed to trigger smart contract",
            json_body={
                "owner_address": owner_address,
                "contract_address": contract_address,
                "function_selector": function_selector,
                "parameter": parameter,
                "fee_limit": int(fee_limit),
                "visible": True,
            },
        )
        return response.json()

    def broadcast_transaction(self, *, transaction: dict) -> dict:
        response = self._request_with_retry(
            method="POST",
            url=f"{self.base_url}/wallet/broadcasttransaction",
            request_label="failed to broadcast transaction",
            json_body=transaction,
        )
        return response.json()

    def create_trx_transfer(
        self,
        *,
        owner_address: str,
        to_address: str,
        amount_sun: int,
    ) -> dict:
        response = self._request_with_retry(
            method="POST",
            url=f"{self.base_url}/wallet/createtransaction",
            request_label="failed to create TRX transfer",
            json_body={
                "owner_address": owner_address,
                "to_address": to_address,
                "amount": int(amount_sun),
                "visible": True,
            },
        )
        return response.json()

    def deploy_contract(
        self,
        *,
        owner_address: str,
        name: str,
        abi: list,
        bytecode: str,
        fee_limit: int,
        parameter: str = "",
    ) -> dict:
        response = self._request_with_retry(
            method="POST",
            url=f"{self.base_url}/wallet/deploycontract",
            request_label="failed to deploy contract",
            json_body={
                "owner_address": owner_address,
                "name": name,
                "abi": json.dumps(abi, separators=(",", ":")),
                "bytecode": bytecode.removeprefix("0x"),
                "parameter": parameter,
                "fee_limit": int(fee_limit),
                "call_value": "0",
                "consume_user_resource_percent": 100,
                "origin_energy_limit": int(fee_limit),
                "visible": True,
            },
        )
        return response.json()

    def list_confirmed_trc20_history(
        self,
        *,
        address: str,
        contract_address: str,
        fingerprint: str | None = None,
        limit: int = 200,
    ) -> dict:
        params = {
            "limit": limit,
            "only_confirmed": "true",
            "contract_address": contract_address,
        }
        if fingerprint:
            params["fingerprint"] = fingerprint

        response = self._request_with_retry(
            method="GET",
            url=f"{self.base_url}/v1/accounts/{address}/transactions/trc20",
            request_label="failed to fetch confirmed TRC20 history",
            params=params,
        )
        return response.json()

    def get_transaction_infos_by_block(self, *, block_number: int) -> list:
        """拉取已固化块内全部交易的 TransactionInfo（含 receipt 与 raw TVM log）。

        与 walletsolidity 固化头同一数据面：块已固化则其 receipt 必可读，不存在
        /v1 事件索引器滞后时"未索引被当作无事件"而静默漏账的问题。空块返回 []；
        错误形态（dict 等非 list 响应）必须抛错，绝不能被当作空块推进游标。
        """
        response = self._request_with_retry(
            method="POST",
            url=f"{self.base_url}/walletsolidity/gettransactioninfobyblocknum",
            request_label="failed to fetch block transaction infos",
            json_body={"num": block_number},
        )
        payload = response.json()
        if not isinstance(payload, list):
            raise TronClientError(
                f"invalid block transaction infos from {self.chain.code}"
            )
        return payload
