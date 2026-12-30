"""跨 app 复用的链构造器（测试用）。

active 链受 chain_active_requires_runtime_config 约束：EVM 必须有非空 rpc、Tron 必须有
非空 tron_api_key；且 Chain.save() 会对非空 rpc 触发远端 chain_id 校验。单元测试既不连
真实节点、也不想被约束挡住，故统一"先建 inactive、再用 update() 直接落库激活 + 占位
配置"，绕过 full_clean 的约束与 RPC 校验。
"""

from __future__ import annotations

from chains.constants import ChainCode
from chains.models import Chain
from common.tron_codec import TronAddressCodec
from currencies.models import Crypto


def make_evm_chain(
    *,
    code: str,
    chain_id: int | None = None,
    native_coin: Crypto | None = None,
    confirm_block_count: int = 6,
    rpc: str = "",
    latest_block_number: int = 0,
    evm_log_max_block_range: int | None = None,
    active: bool = True,
) -> Chain:
    # Chain 已收窄为 spec 驱动：chain_id / native_coin / confirm_block_count 全部由
    # ChainCode 常量推导，不再是可写字段，这里仅为兼容旧调用签名而保留并忽略。
    _ = (chain_id, native_coin, confirm_block_count)
    chain_code = code if code in ChainCode.values else ChainCode.Anvil
    chain = Chain.objects.create(
        code=chain_code,
        rpc="",
        active=False,
    )
    updates: dict[str, object] = {}
    if rpc:
        updates["rpc"] = rpc
    if active:
        updates.setdefault("rpc", "http://evm-test.invalid")
        updates["active"] = True
    if latest_block_number:
        updates["latest_block_number"] = latest_block_number
    if evm_log_max_block_range is not None:
        updates["evm_log_max_block_range"] = evm_log_max_block_range
    if updates:
        Chain.objects.filter(pk=chain.pk).update(**updates)
        chain.refresh_from_db()
    return chain


def make_tron_chain(
    *,
    code: str = ChainCode.Tron,
    tron_api_key: str = "test-tron-key",
    latest_block_number: int = 0,
    active: bool = True,
) -> Chain:
    chain = Chain.objects.create(code=code, active=False)
    updates: dict[str, object] = {}
    if active:
        updates["tron_api_key"] = tron_api_key
        updates["active"] = True
    if latest_block_number:
        updates["latest_block_number"] = latest_block_number
    if updates:
        Chain.objects.filter(pk=chain.pk).update(**updates)
        chain.refresh_from_db()
    return chain


def serve_tron_blocks(client, *, infos=(), native_txs=(), native_block=None):
    """让 mock 的 TronHttpClient 像一个数据自洽的节点那样回应区间扫描的四类请求。

    infos 是 TransactionInfo 列表：每条都会出现在所属块的整块交易、整块回执与按交易回执里，
    其中成功交易的日志再以 eth_getLogs 的格式（0x 前缀）提供。native_txs 是 native_block
    内的原始交易。未提到的块都是空块，blockID 由块号决定。
    """

    def solid_block(number):
        transactions = [
            {
                "txID": info["id"],
                "ret": [{"contractRet": "SUCCESS"}],
                "raw_data": {"contract": [{"type": "TriggerSmartContract"}]},
            }
            for info in infos
            if info["blockNumber"] == number
        ]
        if number == native_block:
            transactions += native_txs
        return {
            "blockID": tron_block_id(number),
            "block_header": {
                "raw_data": {"number": number, "timestamp": 1_700_000_000_000}
            },
            "transactions": transactions,
        }

    def event_logs(*, from_block, to_block, contract_addresses, topic0):
        addresses = {
            TronAddressCodec.base58_to_hex41(address)[2:]
            for address in contract_addresses
        }
        return [
            {
                "blockNumber": hex(info["blockNumber"]),
                "blockHash": f"0x{tron_block_id(info['blockNumber'])}",
                "transactionHash": f"0x{info['id']}",
                "address": f"0x{log['address']}",
                "topics": [f"0x{topic}" for topic in log["topics"]],
                "data": f"0x{log['data']}",
            }
            for info in infos
            if from_block <= info["blockNumber"] <= to_block
            for log in info.get("log", [])
            if log.get("address") in addresses and log["topics"][:1] == [topic0]
        ]

    client.get_solid_blocks.side_effect = lambda *, from_block, to_block: [
        solid_block(number) for number in range(from_block, to_block + 1)
    ]
    client.get_event_logs.side_effect = event_logs
    client.get_transaction_info_by_id.side_effect = lambda tx_hash: next(
        (info for info in infos if info["id"] == tx_hash), {}
    )
    client.get_transaction_infos_by_block.side_effect = lambda *, block_number: [
        info for info in infos if info["blockNumber"] == block_number
    ] + [{"id": tx["txID"]} for tx in native_txs if block_number == native_block]


def tron_block_id(number):
    return f"{number:064x}"
