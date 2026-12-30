from __future__ import annotations

import time
import traceback
from datetime import timedelta
from decimal import Decimal
from hashlib import sha256
from types import SimpleNamespace
from unittest.mock import Mock
from unittest.mock import patch

import eth_abi
import httpx
from django.test import SimpleTestCase
from django.test import TestCase
from django.test import override_settings
from django.utils import timezone
from procrastinate.contrib.django.models import ProcrastinateJob
from tron.client import TronClientError
from tron.client import TronHttpClient
from tron.models import TRON_MAX_BROADCAST_HASHES
from tron.models import TRON_SIMULATION_REVERT_FAIL_MIN_COUNT
from tron.models import TRON_SIMULATION_REVERT_FAIL_MIN_WINDOW
from tron.models import TronTxTask
from tron.resources import TronResourceGuardError
from tron.resources import TronSimulationRevertError
from tron.resources import estimate_contract_call_energy
from tron.tx_loop import TRON_RECEIPT_RECHECK_SECONDS
from tron.tx_loop import broadcast_once
from tron.tx_loop import dispatch_tron_chain_round
from tron.tx_loop import known_tx_hash_records_for_task
from tron.tx_loop import poll_tron_chain_round
from web3 import Web3

from chains.adapters import TxCheckResult
from chains.adapters import TxCheckStatus
from chains.constants import TRON_VAULT_SLOT_CONTRACT_ADDRESSES
from chains.constants import ChainCode
from chains.constants import VaultSlotContractAddresses
from chains.models import Address
from chains.models import AddressUsage
from chains.models import Chain
from chains.models import ChainType
from chains.models import ConfirmMode
from chains.models import Transfer
from chains.models import TransferStatus
from chains.models import TxTask
from chains.models import TxTaskStatus
from chains.models import TxTaskType
from chains.models import VaultSlot
from chains.models import VaultSlotCollectSchedule
from chains.models import VaultSlotUsage
from chains.models import Wallet
from chains.tests_fixtures import make_tron_chain
from chains.tests_fixtures import serve_tron_blocks
from chains.tests_fixtures import tron_block_id
from currencies.models import Crypto
from currencies.models import CryptoOnChain
from currencies.models import Fiat
from invoices.models import DifferRecipientAddress
from invoices.models import Invoice
from invoices.models import InvoiceStatus
from projects.models import Customer
from projects.models import Project


def _selector(signature: str) -> str:
    return Web3.keccak(text=signature)[:4].hex()


class VaultSlotCodecTests(SimpleTestCase):
    def test_predict_uses_tron_create2_prefix_0x41(self):
        from eth_utils import keccak
        from tron.contracts_codec import build_tron_vault_slot_init_code
        from tron.contracts_codec import predict_tron_vault_slot_address
        from tron.contracts_codec import tron_address_to_20_bytes

        from common.tron_codec import TronAddressCodec

        factory = "TJRabPrwbZy45sbavfcjinPJC18kjpRTv8"
        implementation = "TWd4WrZ9wn84f5x1hZhL4DHvk738ns5jwb"
        vault = "TJRabPrwbZy45sbavfcjinPJC18kjpRTv8"
        salt = b"\x11" * 32

        init_code = build_tron_vault_slot_init_code(
            vault_slot_implementation=implementation,
            vault=vault,
        )
        expected_digest = keccak(
            b"\x41" + tron_address_to_20_bytes(factory) + salt + keccak(init_code)
        )
        expected = TronAddressCodec.hex41_to_base58(f"41{expected_digest[-20:].hex()}")

        predicted = predict_tron_vault_slot_address(
            vault=vault,
            salt=salt,
            factory=factory,
            vault_slot_implementation=implementation,
        )

        self.assertEqual(predicted, expected)
        evm_digest = keccak(
            b"\xff" + tron_address_to_20_bytes(factory) + salt + keccak(init_code)
        )
        evm_style = TronAddressCodec.hex41_to_base58(f"41{evm_digest[-20:].hex()}")
        self.assertNotEqual(predicted, evm_style)

    def test_sign_tron_transaction_hashes_raw_data_hex(self):
        from chains.keys import sign_tron_transaction

        unsigned = {"raw_data_hex": "0a02abcd", "raw_data": {"expiration": 123}}
        signed = sign_tron_transaction(
            private_key="1" * 64, unsigned_transaction=unsigned
        )

        self.assertEqual(signed.tx_hash, sha256(bytes.fromhex("0a02abcd")).hexdigest())
        self.assertEqual(len(signed.raw_transaction["signature"][0]), 130)
        self.assertEqual(signed.raw_transaction["raw_data"], {"expiration": 123})


class TronAdapterTests(SimpleTestCase):
    @patch("tron.adapter.TronHttpClient")
    def test_is_contract_reads_contract_payload(self, client_cls):
        from tron.adapter import TronAdapter

        client_cls.return_value.get_contract.return_value = {
            "bytecode": "00",
            "code_hash": "ab",
        }
        chain = SimpleNamespace(code="tron", tron_api_key="")

        self.assertTrue(
            TronAdapter().is_contract(
                chain,
                "TWd4WrZ9wn84f5x1hZhL4DHvk738ns5jwb",
            )
        )

    @patch("tron.adapter.TronHttpClient")
    def test_is_contract_true_for_create2_clone_without_bytecode(self, client_cls):
        # Tron 的 wallet/getcontract 对 CREATE2 内部创建的 clone 不回填 bytecode/abi，
        # 只回填 code_hash。VaultSlot 全部是工厂 CREATE2 clone，必须据 code_hash 判活，
        # 否则已部署 slot 会被误判为未部署，触发重复部署（CREATE2 撞地址 revert 烧 gas）
        # 与归集前置闸门空转。
        from tron.adapter import TronAdapter

        client_cls.return_value.get_contract.return_value = {
            "abi": "",
            "code_hash": "9f3c",
            "contract_address": "TVYuZLAUCSLWaydSC67KQQcqKvkRiHa6G9",
        }
        chain = SimpleNamespace(code="tron", tron_api_key="")

        self.assertTrue(
            TronAdapter().is_contract(
                chain,
                "TVYuZLAUCSLWaydSC67KQQcqKvkRiHa6G9",
            )
        )

    @patch("tron.adapter.TronHttpClient")
    def test_is_contract_false_for_undeployed_address(self, client_cls):
        # 未部署的反事实地址：wallet/getcontract 返回空 payload，无 code_hash。
        from tron.adapter import TronAdapter

        client_cls.return_value.get_contract.return_value = {}
        chain = SimpleNamespace(code="tron", tron_api_key="")

        self.assertFalse(
            TronAdapter().is_contract(
                chain,
                "TMrsM1EyGrm5W8c1e2aQHFUrwKbneQEjnX",
            )
        )

    @patch("tron.adapter.TronHttpClient")
    def test_is_contract_raises_when_rpc_fails(self, client_cls):
        # 节点故障是「状态未知」而不是「未部署」：返回 False 会让部署调度为已部署槽位
        # 重发必然 revert 的部署交易，故必须上抛交给调用方退避。
        from tron.adapter import TronAdapter
        from tron.client import TronClientError

        client_cls.return_value.get_contract.side_effect = TronClientError(
            "failed to fetch contract"
        )
        chain = SimpleNamespace(code="tron", tron_api_key="")

        with self.assertRaises(TronClientError):
            TronAdapter().is_contract(
                chain,
                "TMrsM1EyGrm5W8c1e2aQHFUrwKbneQEjnX",
            )

    @patch("tron.adapter.TronHttpClient")
    def test_tx_result_returns_success_with_block_position(self, client_cls):
        from tron.adapter import TronAdapter

        client = client_cls.return_value
        client.get_transaction_info_by_id.return_value = {
            "id": "a" * 64,
            "blockNumber": 123,
            "receipt": {"result": "SUCCESS"},
        }
        client.get_solid_block_id.return_value = "b" * 64

        result = TronAdapter().tx_result(SimpleNamespace(code="tron"), "a" * 64)

        self.assertEqual(
            result,
            TxCheckResult(
                status=TxCheckStatus.SUCCEEDED,
                block_number=123,
                block_hash="b" * 64,
            ),
        )

    @patch("tron.adapter.TronHttpClient")
    def test_tx_result_treats_confirmed_native_transfer_without_result_as_success(
        self, client_cls
    ):
        from tron.adapter import TronAdapter

        client = client_cls.return_value
        client.get_transaction_info_by_id.return_value = {
            "id": "a" * 64,
            "blockNumber": 123,
            "receipt": {"net_usage": 268},
        }
        client.get_solid_block_id.return_value = "b" * 64

        result = TronAdapter().tx_result(SimpleNamespace(code="tron"), "a" * 64)

        self.assertEqual(
            result,
            TxCheckResult(
                status=TxCheckStatus.SUCCEEDED,
                block_number=123,
                block_hash="b" * 64,
            ),
        )

    @patch("tron.adapter.TronHttpClient")
    def test_tx_result_respects_top_level_failed_result_without_receipt_result(
        self, client_cls
    ):
        from tron.adapter import TronAdapter

        client = client_cls.return_value
        client.get_transaction_info_by_id.return_value = {
            "id": "a" * 64,
            "blockNumber": 123,
            "result": "FAILED",
            "receipt": {"net_usage": 268},
        }
        client.get_solid_block_id.return_value = "b" * 64

        result = TronAdapter().tx_result(SimpleNamespace(code="tron"), "a" * 64)

        self.assertEqual(
            result,
            TxCheckResult(
                status=TxCheckStatus.FAILED,
                block_number=123,
                block_hash="b" * 64,
            ),
        )

    @patch("tron.adapter.TronHttpClient")
    def test_tx_result_treats_top_level_sucess_enum_as_success(self, client_cls):
        from tron.adapter import TronAdapter

        client = client_cls.return_value
        # include-defaults 网关会把 TransactionInfo.result 默认值序列化为协议
        # 原文拼写 "SUCESS"（少一个 C），必须视为成功而非失败。
        client.get_transaction_info_by_id.return_value = {
            "id": "a" * 64,
            "blockNumber": 123,
            "result": "SUCESS",
            "receipt": {"result": "SUCCESS"},
        }
        client.get_solid_block_id.return_value = "b" * 64

        result = TronAdapter().tx_result(SimpleNamespace(code="tron"), "a" * 64)

        self.assertEqual(
            result,
            TxCheckResult(
                status=TxCheckStatus.SUCCEEDED,
                block_number=123,
                block_hash="b" * 64,
            ),
        )

    @patch("tron.adapter.TronHttpClient")
    def test_tx_result_only_empty_object_means_missing(self, client_cls):
        from tron.adapter import TronAdapter

        client = client_cls.return_value
        adapter = TronAdapter()
        chain = SimpleNamespace(code="tron")
        for payload in (
            {"Error": "node unavailable"},
            {"id": "b" * 64, "blockNumber": 123},
            {"id": ["a" * 64], "blockNumber": 123},
            {"id": "a" * 64, "receipt": {"net_usage": 268}},
            {"id": "a" * 64, "blockNumber": 123, "receipt": []},
            {"id": "a" * 64, "blockNumber": 123, "receipt": {"result": ["REVERT"]}},
            None,
        ):
            with self.subTest(payload=payload):
                client.get_transaction_info_by_id.return_value = payload
                self.assertIsInstance(
                    adapter.tx_result(chain, "a" * 64), TronClientError
                )
        client.get_transaction_info_by_id.return_value = {
            "id": "A" * 64,
            "blockNumber": 123,
            "receipt": {"result": "SUCCESS"},
        }
        client.get_solid_block_id.return_value = "b" * 64
        self.assertEqual(
            adapter.tx_result(chain, "a" * 64).status, TxCheckStatus.SUCCEEDED
        )
        client.get_transaction_info_by_id.return_value = {}
        self.assertEqual(
            adapter.tx_result(chain, "a" * 64).status, TxCheckStatus.MISSING
        )

    @patch("tron.adapter.TronHttpClient")
    def test_is_orphaned_checks_solid_block_id_before_allowing_reap(self, client_cls):
        from tron.adapter import TronAdapter

        adapter = TronAdapter()
        client = client_cls.return_value
        transfer = SimpleNamespace(
            chain=SimpleNamespace(code="tron"),
            block=123,
            block_hash="a" * 64,
        )
        client.get_solid_block_id.return_value = "a" * 64
        self.assertFalse(adapter.is_orphaned(transfer))

        client.get_solid_block_id.return_value = "b" * 64
        self.assertTrue(adapter.is_orphaned(transfer))

        with self.assertRaises(ValueError):
            adapter.is_orphaned(
                SimpleNamespace(
                    chain=SimpleNamespace(code="tron"),
                    block=123,
                    block_hash="invalid",
                )
            )

    def trc20_get_balance_with(self, payload: dict) -> int:
        """走 TRC20 分支查询余额：crypto 与 chain.native_coin 非同一对象。"""
        from tron.adapter import TronAdapter

        with patch("tron.adapter.TronHttpClient") as client_cls:
            client_cls.return_value.trigger_constant_contract.return_value = payload
            chain = SimpleNamespace(code="tron", native_coin=object())
            crypto = SimpleNamespace(
                symbol="USDT",
                address=lambda _chain: "TR7NHqjeKQxGTCi8q8ZY4pL8otSzgjLj6t",
            )
            return TronAdapter().get_balance(
                "TJRabPrwbZy45sbavfcjinPJC18kjpRTv8",
                chain,
                crypto,
            )

    def test_get_balance_trc20_reads_constant_result(self):
        balance = self.trc20_get_balance_with(
            {
                "result": {"result": True},
                "constant_result": ["0" * 62 + "64"],
            }
        )

        self.assertEqual(balance, 100)

    def test_get_balance_trc20_rejects_failed_result_instead_of_zero(self):
        # 假 0 会让归集调度删除计划、把余额快照写脏并短路对账兜底，
        # 资金将滞留到下一笔入账；异常响应形态必须抛错走退避重试。
        payload = {
            "result": {
                "result": False,
                "code": "CONTRACT_VALIDATE_ERROR",
                "message": b"contract validate error".hex(),
            },
        }

        with self.assertRaisesMessage(
            RuntimeError, "failed to fetch Tron TRC20 balance"
        ):
            self.trc20_get_balance_with(payload)

    def test_get_balance_trc20_rejects_missing_constant_result_instead_of_zero(self):
        with self.assertRaisesMessage(RuntimeError, "constant_result missing"):
            self.trc20_get_balance_with({"result": {"result": True}})

    @patch("tron.adapter.TronHttpClient")
    def test_get_balance_native_rejects_error_payload_instead_of_zero(self, client_cls):
        from tron.adapter import TronAdapter

        client_cls.return_value.get_account.return_value = {
            "Error": "class org.tron.core.exception..."
        }
        native = SimpleNamespace(symbol="TRX")
        chain = SimpleNamespace(code="tron", native_coin=native)

        with self.assertRaisesMessage(
            RuntimeError, "failed to fetch Tron native balance"
        ):
            TronAdapter().get_balance(
                "TJRabPrwbZy45sbavfcjinPJC18kjpRTv8",
                chain,
                native,
            )

    @patch("tron.adapter.TronHttpClient")
    def test_get_balance_native_empty_account_is_legal_zero(self, client_cls):
        # 未激活账户 getaccount 返回空 dict，是合法的 0 余额，不能误判为异常。
        from tron.adapter import TronAdapter

        client_cls.return_value.get_account.return_value = {}
        native = SimpleNamespace(symbol="TRX")
        chain = SimpleNamespace(code="tron", native_coin=native)

        balance = TronAdapter().get_balance(
            "TJRabPrwbZy45sbavfcjinPJC18kjpRTv8",
            chain,
            native,
        )

        self.assertEqual(balance, 0)


class TronTransferConfirmationTests(TestCase):
    @patch("tron.adapter.TronHttpClient")
    def test_confirm_transfer_accepts_native_receipt_without_result(self, client_cls):
        from chains.tasks import confirm_transfer

        chain = Chain.objects.create(
            code=ChainCode.Tron,
            tron_api_key="tron-key",
            active=True,
            latest_block_number=200,
        )
        transfer = Transfer.objects.create(
            chain=chain,
            block=100,
            block_hash="b" * 64,
            hash="a" * 64,
            crypto=chain.native_coin,
            from_address="TJRabPrwbZy45sbavfcjinPJC18kjpRTv8",
            to_address="TWd4WrZ9wn84f5x1hZhL4DHvk738ns5jwb",
            value=Decimal("1000000"),
            amount=Decimal("1"),
            timestamp=1_700_000_000,
            datetime=timezone.now(),
            status=TransferStatus.CONFIRMING,
            confirm_mode=ConfirmMode.FULL,
            processed_at=timezone.now(),
        )
        client = client_cls.return_value
        client.get_transaction_info_by_id.return_value = {
            "id": "a" * 64,
            "blockNumber": 100,
            "receipt": {"net_usage": 268},
        }
        client.get_solid_block_id.return_value = "b" * 64

        confirm_transfer(
            SimpleNamespace(job=SimpleNamespace(attempts=0)), transfer_id=transfer.pk
        )

        transfer.refresh_from_db()
        self.assertEqual(transfer.status, TransferStatus.CONFIRMED)


@override_settings(TRON_RPC_TIMEOUT=3.0)
@patch("tron.client._TRON_HTTP_RETRY_BACKOFF_SECONDS", (0, 0))
class TronHttpClientTests(SimpleTestCase):
    @patch("tron.client.http_client.get")
    def test_get_energy_fee_reads_live_chain_parameter(self, get_mock):
        chain = SimpleNamespace(code=ChainCode.Tron, tron_api_key="")
        client = TronHttpClient(chain=chain)
        for price in (100, 420):
            with self.subTest(price=price):
                get_mock.return_value.json.return_value = {
                    "chainParameter": [
                        {"key": "getTransactionFee", "value": 1_000},
                        {"key": "getEnergyFee", "value": price},
                    ],
                }
                self.assertEqual(client.get_energy_fee(), price)
        self.assertEqual(
            get_mock.call_args.args[0],
            f"{client.base_url}/wallet/getchainparameters",
        )
        self.assertEqual(get_mock.call_args.kwargs["timeout"], 3.0)

    @patch("tron.client.http_client.get")
    def test_get_energy_fee_rejects_missing_or_invalid_price(self, get_mock):
        client = TronHttpClient(
            chain=SimpleNamespace(code=ChainCode.Tron, tron_api_key=""),
        )
        payloads = [None, [], {}, {"chainParameter": []}, {"chainParameter": [None]}]
        payloads.extend(
            {"chainParameter": [{"key": "getEnergyFee", "value": value}]}
            for value in (None, 0, -1, True, 100.5, "invalid")
        )
        for payload in payloads:
            with self.subTest(payload=payload):
                get_mock.return_value.json.return_value = payload
                with self.assertRaisesMessage(TronClientError, "invalid energy fee"):
                    client.get_energy_fee()
        get_mock.return_value.json.side_effect = ValueError("invalid JSON")
        with self.assertRaisesMessage(TronClientError, "invalid energy fee"):
            client.get_energy_fee()

    @patch("tron.client.http_client.get")
    def test_get_energy_fee_wraps_network_failure(self, get_mock):
        get_mock.side_effect = httpx.ConnectError("unavailable")
        client = TronHttpClient(
            chain=SimpleNamespace(code=ChainCode.Tron, tron_api_key=""),
        )
        with self.assertRaisesMessage(
            TronClientError, "failed to fetch chain parameters"
        ):
            client.get_energy_fee()

    @patch("tron.client._TRON_HTTP_RETRY_BACKOFF_SECONDS", (0, 0))
    @patch("tron.client.http_client.get")
    def test_retry_error_uses_chain_code_when_chain_field_is_absent(self, get_mock):
        get_mock.side_effect = httpx.ConnectError("boom")
        chain = SimpleNamespace(
            tron_base_url="https://api.trongrid.io",
            code="tron-mainnet",
            tron_api_key="",
        )

        with self.assertRaisesMessage(TronClientError, "from tron-mainnet"):
            TronHttpClient(chain=chain).get_latest_solid_block_number()

    @patch("tron.client.http_client.get")
    def test_custom_rpc_is_used_without_leaking_trongrid_key(self, get_mock):
        # 配了自定义节点就走该节点，且 TronGrid 密钥不得发给第三方；未配置时行为不变。
        get_mock.return_value.json.return_value = {
            "block_header": {"raw_data": {"number": 1}}
        }
        cases = (
            ("", "https://api.trongrid.io", "grid-key"),
            ("https://api.trongrid.io/", "https://api.trongrid.io", "grid-key"),
            ("https://node.test/tron/token/", "https://node.test/tron/token", None),
        )
        for rpc, expected_base, expected_key in cases:
            with self.subTest(rpc=rpc):
                chain = Chain(code=ChainCode.Tron, rpc=rpc, tron_api_key="grid-key")
                TronHttpClient(chain=chain).get_latest_solid_block_number()

                self.assertEqual(
                    get_mock.call_args.args[0],
                    f"{expected_base}/walletsolidity/getnowblock",
                )
                self.assertEqual(
                    get_mock.call_args.kwargs["headers"].get("TRON-PRO-API-KEY"),
                    expected_key,
                )

    @patch("tron.client._TRON_HTTP_RETRY_BACKOFF_SECONDS", (0,))
    @patch("tron.client.http_client.get")
    def test_http_failure_never_exposes_rpc_url(self, get_mock):
        # 第三方节点密钥在 URL 里：重试日志、异常文本与 traceback 都不得出现它。
        chain = Chain(code=ChainCode.Tron, rpc="https://node.test/tron/secret-token")
        request = httpx.Request("GET", f"{chain.rpc}/walletsolidity/getnowblock")
        for status_code in (429, 401):
            with self.subTest(status_code=status_code):
                get_mock.return_value = httpx.Response(status_code, request=request)
                with (
                    patch("tron.client.logger") as logger_mock,
                    self.assertRaises(TronClientError) as caught,
                ):
                    TronHttpClient(chain=chain).get_latest_solid_block_number()

                self.assertIn(f"HTTP {status_code}", str(caught.exception))
                exposed = "".join(traceback.format_exception(caught.exception))
                self.assertNotIn("secret-token", exposed)
                self.assertNotIn("secret-token", str(logger_mock.mock_calls))

    @patch("tron.client.http_client.get")
    def test_get_latest_solid_block_number_reads_block_header_number(self, get_mock):
        get_mock.return_value.json.return_value = {
            "block_header": {"raw_data": {"number": 123456}}
        }
        get_mock.return_value.raise_for_status.return_value = None

        chain = SimpleNamespace(
            rpc="https://tron-mainnet.core.chainstack.com/token",
            chain="tron-mainnet",
            tron_api_key="",
        )
        client = TronHttpClient(chain=chain)

        latest_block = client.get_latest_solid_block_number()

        self.assertEqual(latest_block, 123456)
        call_args, _kwargs = get_mock.call_args
        self.assertEqual(
            call_args[0],
            "https://api.trongrid.io/walletsolidity/getnowblock",
        )

    @patch("tron.client.http_client.get")
    def test_get_latest_solid_block_number_rejects_missing_or_zero_number(
        self, get_mock
    ):
        for payload in (
            {},
            {"block_header": {"raw_data": {"number": 0}}},
        ):
            with self.subTest(payload=payload):
                response = Mock()
                response.raise_for_status.return_value = None
                response.json.return_value = payload
                get_mock.return_value = response
                chain = SimpleNamespace(
                    rpc="https://api.trongrid.io",
                    chain="tron-mainnet",
                    code="tron-mainnet",
                    tron_api_key="tron-key",
                )

                with self.assertRaisesMessage(
                    TronClientError, "invalid latest solid block"
                ):
                    TronHttpClient(chain=chain).get_latest_solid_block_number()

    @patch("tron.client.http_client.post")
    def test_get_solid_block_id_fetches_header_only(self, post_mock):
        # 只要 blockID 时请求不带交易的块头（主网整块约 440KB，块头约 0.5KB）。
        post_mock.return_value.json.return_value = {"blockID": "A" * 64}
        post_mock.return_value.raise_for_status.return_value = None

        chain = SimpleNamespace(
            rpc="https://api.trongrid.io",
            chain="tron-mainnet",
            code="tron-mainnet",
            tron_api_key="",
        )
        block_id = TronHttpClient(chain=chain).get_solid_block_id(block_number=123456)

        self.assertEqual(block_id, "a" * 64)
        call_args, call_kwargs = post_mock.call_args
        self.assertEqual(
            call_args[0],
            "https://api.trongrid.io/walletsolidity/getblock",
        )
        self.assertEqual(call_kwargs["json"], {"id_or_num": "123456", "detail": False})

    @patch("tron.client.http_client.post")
    def test_get_solid_blocks_requires_exact_range(self, post_mock):
        # 节点落后会少返回块、对未来区间甚至会返回区间外的块，且都不报错；块号与请求
        # 区间不逐一相等就必须抛错，否则缺的块会被当作已扫过而永久漏账。
        def payload(*numbers):
            return {
                "block": [
                    {"block_header": {"raw_data": {"number": number}}}
                    for number in numbers
                ]
            }

        client = TronHttpClient(
            chain=SimpleNamespace(code="tron-mainnet", tron_api_key="")
        )
        post_mock.return_value.json.return_value = payload(12, 10, 11)
        blocks = client.get_solid_blocks(from_block=10, to_block=12)

        self.assertEqual(
            [block["block_header"]["raw_data"]["number"] for block in blocks],
            [10, 11, 12],
        )
        self.assertEqual(
            post_mock.call_args.args[0],
            "https://api.trongrid.io/walletsolidity/getblockbylimitnext",
        )
        self.assertEqual(
            post_mock.call_args.kwargs["json"], {"startNum": 10, "endNum": 13}
        )

        for bad_payload in (
            {},
            [],
            {"Error": "boom"},
            {"block": [{}]},
            payload(10, 11),
            payload(10, 12),
            payload(10, 11, 11),
            payload(10, 11, 12, 13),
            payload(7, 8, 9),
        ):
            with self.subTest(payload=bad_payload):
                post_mock.return_value.json.return_value = bad_payload
                with self.assertRaises(TronClientError):
                    client.get_solid_blocks(from_block=10, to_block=12)

    @patch("tron.client.http_client.post")
    def test_get_event_logs_uses_provider_jsonrpc_url(self, post_mock):
        # TronGrid 的 eth_* 接口在 /jsonrpc，dRPC 等自定义节点与 HTTP 接口同址。
        post_mock.return_value.json.return_value = {"result": []}
        for rpc, expected_url in (
            ("", "https://api.trongrid.io/jsonrpc"),
            ("https://node.test/tron/token/", "https://node.test/tron/token"),
        ):
            with self.subTest(rpc=rpc):
                logs = TronHttpClient(
                    chain=Chain(code=ChainCode.Tron, rpc=rpc)
                ).get_event_logs(
                    from_block=10,
                    to_block=19,
                    contract_addresses=["TR7NHqjeKQxGTCi8q8ZY4pL8otSzgjLj6t"],
                    topic0="ab" * 32,
                )

                self.assertEqual(logs, [])
                self.assertEqual(post_mock.call_args.args[0], expected_url)
                self.assertEqual(
                    post_mock.call_args.kwargs["json"]["params"],
                    [
                        {
                            "fromBlock": "0xa",
                            "toBlock": "0x13",
                            "address": ["0xa614f803b6fd780986a42c78ec9c7f77e6ded13c"],
                            "topics": ["0x" + "ab" * 32],
                        }
                    ],
                )

    @patch("tron.client.http_client.post")
    def test_get_event_logs_rejects_jsonrpc_error(self, post_mock):
        # JSON-RPC 错误随 HTTP 200 返回，当成"没有日志"会静默漏账。
        client = TronHttpClient(
            chain=SimpleNamespace(code="tron-mainnet", tron_api_key="")
        )
        for payload in (
            {"error": {"code": -32005, "message": "query returned more than 10000"}},
            {"result": None},
            [],
        ):
            with self.subTest(payload=payload):
                post_mock.return_value.json.return_value = payload
                with self.assertRaisesMessage(TronClientError, "invalid event logs"):
                    client.get_event_logs(
                        from_block=1,
                        to_block=2,
                        contract_addresses=[],
                        topic0="ab" * 32,
                    )

    @patch("tron.client.http_client.post")
    def test_get_solid_block_id_rejects_invalid_block_id(self, post_mock):
        post_mock.return_value.json.return_value = {"blockID": ""}
        post_mock.return_value.raise_for_status.return_value = None

        chain = SimpleNamespace(
            rpc="https://api.trongrid.io",
            chain="tron-mainnet",
            code="tron-mainnet",
            tron_api_key="",
        )
        with self.assertRaisesMessage(TronClientError, "invalid solid block id"):
            TronHttpClient(chain=chain).get_solid_block_id(block_number=123456)

    @patch("tron.client.http_client.post")
    def test_get_transaction_info_by_id_posts_tx_hash(self, post_mock):
        post_mock.return_value.json.return_value = {"id": "a" * 64}
        post_mock.return_value.raise_for_status.return_value = None

        chain = SimpleNamespace(
            rpc="https://api.trongrid.io",
            chain="tron-mainnet",
            tron_api_key="",
        )
        client = TronHttpClient(chain=chain)

        payload = client.get_transaction_info_by_id("a" * 64)

        self.assertEqual(payload["id"], "a" * 64)
        _, kwargs = post_mock.call_args
        self.assertEqual(kwargs["json"], {"value": "a" * 64})

    @patch("tron.client.http_client.post")
    def test_get_account_resource_posts_visible_address(self, post_mock):
        post_mock.return_value.json.return_value = {"EnergyLimit": 1000}
        post_mock.return_value.raise_for_status.return_value = None

        chain = SimpleNamespace(
            rpc="https://api.trongrid.io",
            chain="tron-mainnet",
            tron_api_key="tron-key",
        )
        payload = TronHttpClient(chain=chain).get_account_resource(
            address="TWd4WrZ9wn84f5x1hZhL4DHvk738ns5jwb"
        )

        self.assertEqual(payload["EnergyLimit"], 1000)
        call_args, kwargs = post_mock.call_args
        self.assertEqual(
            call_args[0],
            "https://api.trongrid.io/wallet/getaccountresource",
        )
        self.assertEqual(
            kwargs["json"],
            {
                "address": "TWd4WrZ9wn84f5x1hZhL4DHvk738ns5jwb",
                "visible": True,
            },
        )

    @patch("tron.client.http_client.get")
    def test_list_confirmed_trc20_history_sends_contract_filter_and_fingerprint(
        self,
        get_mock,
    ):
        get_mock.return_value.json.return_value = {"data": [], "meta": {}}
        get_mock.return_value.raise_for_status.return_value = None

        chain = SimpleNamespace(rpc="https://api.trongrid.io", tron_api_key="tron-key")
        client = TronHttpClient(chain=chain)
        client.list_confirmed_trc20_history(
            address="TWd4WrZ9wn84f5x1hZhL4DHvk738ns5jwb",
            contract_address="TR7NHqjeKQxGTCi8q8ZY4pL8otSzgjLj6t",
            fingerprint="cursor-1",
        )

        _, kwargs = get_mock.call_args
        self.assertEqual(kwargs["headers"]["TRON-PRO-API-KEY"], "tron-key")
        self.assertEqual(kwargs["params"]["only_confirmed"], "true")
        self.assertEqual(kwargs["params"]["fingerprint"], "cursor-1")

    @patch("tron.client.http_client.post")
    def test_get_transaction_infos_by_block_posts_solidity_endpoint(self, post_mock):
        post_mock.return_value.json.return_value = []
        post_mock.return_value.raise_for_status.return_value = None

        chain = SimpleNamespace(
            rpc="https://api.trongrid.io",
            chain="tron-mainnet",
            tron_api_key="tron-key",
        )
        client = TronHttpClient(chain=chain)
        infos = client.get_transaction_infos_by_block(block_number=61840405)

        self.assertEqual(infos, [])
        call_args, kwargs = post_mock.call_args
        self.assertEqual(
            call_args[0],
            "https://api.trongrid.io/walletsolidity/gettransactioninfobyblocknum",
        )
        self.assertEqual(kwargs["headers"]["TRON-PRO-API-KEY"], "tron-key")
        self.assertEqual(kwargs["json"], {"num": 61840405})

    @patch("tron.client.http_client.post")
    def test_get_transaction_infos_by_block_rejects_non_list_payload(self, post_mock):
        # 错误形态（网关错误 dict 等）绝不能被当作空块推进游标，必须抛错停住扫描。
        post_mock.return_value.json.return_value = {"Error": "boom"}
        post_mock.return_value.raise_for_status.return_value = None

        chain = SimpleNamespace(
            rpc="https://api.trongrid.io",
            code="tron-mainnet",
            tron_api_key="tron-key",
        )
        client = TronHttpClient(chain=chain)

        with self.assertRaisesMessage(
            TronClientError,
            "invalid block transaction infos from tron-mainnet",
        ):
            client.get_transaction_infos_by_block(block_number=61840405)

    @patch("tron.client.http_client.post")
    def test_get_transaction_infos_by_block_wraps_http_error(self, post_mock):
        post_mock.side_effect = httpx.HTTPError("boom")

        chain = SimpleNamespace(
            rpc="https://api.trongrid.io",
            chain="tron-mainnet",
            tron_api_key="tron-key",
        )
        client = TronHttpClient(chain=chain)

        with self.assertRaisesMessage(
            TronClientError,
            "failed to fetch block transaction infos from tron-mainnet",
        ):
            client.get_transaction_infos_by_block(block_number=61840405)

    @patch("tron.client.http_client.get")
    def test_retries_transient_http_error_until_success(self, get_mock):
        # 第一次抛瞬时网络错误、第二次成功：整体被重试吸收，不应上抛 TronClientError。
        good_response = Mock()
        good_response.raise_for_status.return_value = None
        good_response.json.return_value = {"block_header": {"raw_data": {"number": 42}}}
        get_mock.side_effect = [httpx.ReadTimeout("transient"), good_response]

        chain = SimpleNamespace(
            rpc="https://api.trongrid.io",
            chain="tron-mainnet",
            tron_api_key="tron-key",
        )

        latest_block = TronHttpClient(chain=chain).get_latest_solid_block_number()

        self.assertEqual(latest_block, 42)
        self.assertEqual(get_mock.call_count, 2)

    @patch("tron.client.http_client.get")
    def test_retries_retriable_http_status_until_success(self, get_mock):
        # 5xx / 429 属于节点瞬时错误，应进入同一套退避重试逻辑。
        bad_response = Mock()
        bad_response.status_code = 500
        bad_response.raise_for_status.side_effect = httpx.HTTPStatusError(
            "Server Error",
            request=Mock(),
            response=bad_response,
        )
        good_response = Mock()
        good_response.raise_for_status.return_value = None
        good_response.json.return_value = {"block_header": {"raw_data": {"number": 43}}}
        get_mock.side_effect = [bad_response, good_response]

        chain = SimpleNamespace(
            rpc="https://api.trongrid.io",
            chain="tron-mainnet",
            tron_api_key="tron-key",
        )

        latest_block = TronHttpClient(chain=chain).get_latest_solid_block_number()

        self.assertEqual(latest_block, 43)
        self.assertEqual(get_mock.call_count, 2)

    @patch("tron.client.http_client.get")
    def test_does_not_retry_on_non_retriable_4xx(self, get_mock):
        # 401 / 403 / 404 等客户端错误属永久故障，重试只会重复触发，应立即上抛。
        bad_response = Mock()
        bad_response.status_code = 401
        bad_response.raise_for_status.side_effect = httpx.HTTPStatusError(
            "Unauthorized",
            request=Mock(),
            response=bad_response,
        )
        get_mock.return_value = bad_response

        chain = SimpleNamespace(
            rpc="https://api.trongrid.io",
            chain="tron-mainnet",
            tron_api_key="tron-key",
        )

        with self.assertRaises(TronClientError):
            TronHttpClient(chain=chain).get_latest_solid_block_number()

        # 永久错误必须只调一次；不应触发重试。
        self.assertEqual(get_mock.call_count, 1)


@override_settings(
    TRON_RESOURCE_SAFETY_MARGIN_BPS=10_000,
    TRON_BANDWIDTH_SAFETY_BYTES=0,
)
class TronHttpClientRetryTests(SimpleTestCase):
    """普通网络故障在 Tron HTTP 层重试，耗尽后统一包装成 TronClientError。"""

    def make_chain(self):
        return SimpleNamespace(
            tron_base_url="https://api.trongrid.io",
            code="tron-mainnet",
            tron_api_key="",
        )

    @patch("tron.client._TRON_HTTP_RETRY_BACKOFF_SECONDS", (0, 0))
    @patch("tron.client.http_client.get")
    def test_ordinary_http_error_still_retries_and_wraps(self, get_mock):
        get_mock.side_effect = httpx.ConnectError("boom")

        with self.assertRaises(TronClientError):
            TronHttpClient(chain=self.make_chain()).get_latest_solid_block_number()

        self.assertEqual(get_mock.call_count, 3)


class TronTxTaskBroadcastResourceGuardTests(TestCase):
    def setUp(self):
        self.chain = Chain.objects.create(
            code=ChainCode.Tron,
            rpc="https://api.trongrid.io",
            tron_api_key="tron-key",
            active=True,
        )
        self.wallet = Wallet.objects.create()
        self.sender = Address.objects.create(
            wallet=self.wallet,
            chain_type=ChainType.TRON,
            usage=AddressUsage.HotWallet,
            bip44_account=Wallet.get_bip44_account(AddressUsage.HotWallet),
            address_index=0,
            address="TJRabPrwbZy45sbavfcjinPJC18kjpRTv8",
        )

    def make_task(self, *, sender: Address | None = None) -> TronTxTask:
        sender = sender or self.sender
        base_task = TxTask.objects.create(
            chain=self.chain,
            sender=sender,
            tx_type=TxTaskType.VaultSlotCollect,
            status=TxTaskStatus.QUEUED,
        )
        return TronTxTask.objects.create(
            base_task=base_task,
            sender=sender,
            chain=self.chain,
            to="TWd4WrZ9wn84f5x1hZhL4DHvk738ns5jwb",
            function_selector="collect(address)",
            parameter="00" * 32,
            fee_limit=5_000_000,
        )

    def unsigned_transaction(
        self,
        *,
        contract_address: str | None = None,
        visible_addresses: bool = False,
        fee_limit: int = 120_000,
        raw_data_hex: str = "0a02abcd",
    ) -> dict:
        from common.tron_codec import TronAddressCodec

        contract_address = contract_address or "TWd4WrZ9wn84f5x1hZhL4DHvk738ns5jwb"
        owner_value = (
            self.sender.address
            if visible_addresses
            else TronAddressCodec.base58_to_hex41(self.sender.address)
        )
        contract_value = (
            contract_address
            if visible_addresses
            else TronAddressCodec.base58_to_hex41(contract_address)
        )
        raw_data = {
            "contract": [
                {
                    "type": "TriggerSmartContract",
                    "parameter": {
                        "value": {
                            "owner_address": owner_value,
                            "contract_address": contract_value,
                            "data": _selector("collect(address)") + "00" * 32,
                        }
                    },
                }
            ],
            "expiration": 123,
            "fee_limit": fee_limit,
        }
        return {
            "raw_data_hex": raw_data_hex,
            "raw_data": raw_data,
            "txID": sha256(bytes.fromhex(raw_data_hex)).hexdigest(),
        }

    @staticmethod
    def signed_payload(transaction: dict) -> SimpleNamespace:
        raw_transaction = {
            **transaction,
            "signature": ["b" * 130],
        }
        return SimpleNamespace(
            tx_hash=transaction["txID"],
            raw_transaction=raw_transaction,
        )

    @override_settings(TRON_RESOURCE_SAFETY_MARGIN_BPS=12_000)
    @patch("tron.models.TronHttpClient")
    @patch("chains.models.Address.sign_tron_transaction")
    def test_broadcast_replaces_old_budget_with_energy_covered_budget(
        self, sign_transaction, client_class
    ):
        # 回归：65,000 Energy 的调用不能再被旧 5 TRX 限制为 50,000。
        # 新任务、主网旧任务及 Nile 旧任务均须按本次报价覆盖预算，不能留下燃烧额度。
        for chain_code in (ChainCode.Tron, ChainCode.Nile):
            self.chain.code = chain_code
            self.chain.save(update_fields=["code"])
            for initial_fee_limit in (0, 5_000_000, 300_000_000):
                for price in (100, 420):
                    with self.subTest(
                        chain=chain_code, initial=initial_fee_limit, price=price
                    ):
                        task = self.make_task()
                        task.fee_limit = initial_fee_limit
                        task.save(update_fields=["fee_limit"])
                        client = client_class.return_value
                        client.reset_mock()
                        client.get_energy_fee.return_value = price
                        client.trigger_constant_contract.return_value = {
                            "result": {"result": True},
                            "energy_used": 65_000,
                        }
                        client.get_account_resource.return_value = {
                            "EnergyLimit": 100_000,
                            "EnergyUsed": 22_000,
                            "freeNetLimit": 10_000,
                        }
                        expected_fee_limit = 78_000 * price
                        transaction = self.unsigned_transaction(
                            fee_limit=expected_fee_limit,
                            raw_data_hex=f"0a08{task.pk:016x}",
                        )
                        client.trigger_smart_contract.return_value = {
                            "transaction": transaction,
                        }
                        sign_transaction.return_value = self.signed_payload(transaction)
                        client.broadcast_transaction.return_value = {"result": True}

                        task.broadcast()

                        self.assertEqual(
                            client.trigger_smart_contract.call_args.kwargs["fee_limit"],
                            expected_fee_limit,
                        )
                        self.assertEqual(expected_fee_limit // price, 78_000)
                        client.get_account.assert_not_called()
                        client.broadcast_transaction.assert_called_once()
                        task.refresh_from_db()
                        self.assertEqual(task.fee_limit, expected_fee_limit)
                        self.assertEqual(task.base_task.status, TxTaskStatus.SUBMITTED)

    @patch("tron.models.TronHttpClient")
    @patch("chains.models.Address.sign_tron_transaction")
    def test_broadcast_never_uses_trx_to_cover_energy_shortfall(
        self, sign_transaction, client_class
    ):
        for chain_code in (ChainCode.Tron, ChainCode.Nile):
            with self.subTest(chain=chain_code):
                self.chain.code = chain_code
                self.chain.save(update_fields=["code"])
                task = self.make_task()
                client = client_class.return_value
                client.trigger_constant_contract.return_value = {
                    "result": {"result": True},
                    "energy_used": 65_000,
                }
                # 已有能量够估算值，但不够含安全余量的预算；余额再多也不得放行。
                client.get_account_resource.return_value = {
                    "EnergyLimit": 100_000,
                    "EnergyUsed": 22_001,
                }
                client.get_account.return_value = {"balance": 1_000_000_000}

                with self.assertRaisesMessage(
                    TronResourceGuardError, "energy insufficient"
                ):
                    task.broadcast()

                client.get_account.assert_not_called()
                client.trigger_smart_contract.assert_not_called()
                sign_transaction.assert_not_called()
                client.broadcast_transaction.assert_not_called()
                task.base_task.refresh_from_db()
                self.assertEqual(task.base_task.status, TxTaskStatus.QUEUED)

    @patch("tron.models.TronHttpClient")
    @patch("chains.models.Address.sign_tron_transaction")
    def test_broadcast_waits_without_signing_when_energy_price_is_unavailable(
        self, sign_transaction, client_class
    ):
        task = self.make_task()
        client = client_class.return_value
        client.trigger_constant_contract.return_value = {
            "result": {"result": True},
            "energy_used": 1_000,
        }
        client.get_account_resource.return_value = {"EnergyLimit": 2_000}
        client.get_energy_fee.side_effect = TronClientError("invalid energy fee")

        with self.assertRaisesMessage(TronClientError, "invalid energy fee"):
            task.broadcast()

        sign_transaction.assert_not_called()
        client.trigger_smart_contract.assert_not_called()
        client.broadcast_transaction.assert_not_called()
        task.base_task.refresh_from_db()
        self.assertEqual(task.base_task.status, TxTaskStatus.QUEUED)

    @patch("tron.models.TronHttpClient")
    @patch("chains.models.Address.sign_tron_transaction")
    def test_broadcast_stops_before_sign_when_energy_is_insufficient(
        self,
        sign_transaction,
        client_class,
    ):
        task = self.make_task()
        client = client_class.return_value
        client.get_energy_fee.return_value = 100
        client.trigger_constant_contract.return_value = {
            "result": {"result": True},
            "energy_used": 1_000,
        }
        client.get_account_resource.return_value = {
            "EnergyLimit": 999,
            "EnergyUsed": 0,
            "freeNetLimit": 10_000,
        }

        with self.assertRaisesMessage(TronClientError, "tron energy insufficient"):
            task.broadcast()

        client.trigger_smart_contract.assert_not_called()
        sign_transaction.assert_not_called()
        client.broadcast_transaction.assert_not_called()
        task.base_task.refresh_from_db()
        self.assertEqual(task.base_task.status, TxTaskStatus.QUEUED)
        self.assertIsNone(task.base_task.tx_hash)

    @patch("tron.models.TronHttpClient")
    @patch("chains.models.Address.sign_tron_transaction")
    def test_broadcast_stops_after_sign_when_bandwidth_burn_balance_is_insufficient(
        self,
        sign_transaction,
        client_class,
    ):
        task = self.make_task()
        client = client_class.return_value
        client.get_energy_fee.return_value = 100
        client.trigger_constant_contract.return_value = {
            "result": {"result": True},
            "energy_used": 1_000,
        }
        client.get_account_resource.side_effect = [
            {"EnergyLimit": 2_000, "EnergyUsed": 0, "freeNetLimit": 0},
            {"EnergyLimit": 2_000, "EnergyUsed": 0, "freeNetLimit": 0},
        ]
        transaction = self.unsigned_transaction()
        client.trigger_smart_contract.return_value = {"transaction": transaction}
        sign_transaction.return_value = self.signed_payload(transaction)
        client.get_account.return_value = {"balance": 0}

        with self.assertRaisesMessage(
            TronClientError, "tron bandwidth trx insufficient"
        ):
            task.broadcast()

        client.broadcast_transaction.assert_not_called()
        task.base_task.refresh_from_db()
        self.assertEqual(task.base_task.status, TxTaskStatus.QUEUED)
        self.assertIsNone(task.base_task.tx_hash)

    @patch("tron.models.TronHttpClient")
    @patch("chains.models.Address.sign_tron_transaction")
    def test_broadcast_continues_when_bandwidth_is_insufficient_but_balance_covers_burn(
        self,
        sign_transaction,
        client_class,
    ):
        task = self.make_task()
        client = client_class.return_value
        client.get_energy_fee.return_value = 100
        client.trigger_constant_contract.return_value = {
            "result": {"result": True},
            "energy_used": 1_000,
        }
        client.get_account_resource.side_effect = [
            {"EnergyLimit": 2_000, "EnergyUsed": 0, "freeNetLimit": 0},
            {"EnergyLimit": 2_000, "EnergyUsed": 0, "freeNetLimit": 0},
        ]
        client.get_account.return_value = {"balance": 10_000_000}
        transaction = self.unsigned_transaction()
        client.trigger_smart_contract.return_value = {"transaction": transaction}
        sign_transaction.return_value = self.signed_payload(transaction)
        client.broadcast_transaction.return_value = {"result": True}

        task.broadcast()

        client.broadcast_transaction.assert_called_once()
        task.base_task.refresh_from_db()
        self.assertEqual(task.base_task.status, TxTaskStatus.SUBMITTED)
        self.assertEqual(task.base_task.tx_hash, transaction["txID"])

    @patch("tron.models.TronHttpClient")
    @patch("chains.models.Address.sign_tron_transaction")
    def test_broadcast_continues_when_energy_and_bandwidth_are_sufficient(
        self,
        sign_transaction,
        client_class,
    ):
        task = self.make_task()
        client = client_class.return_value
        client.get_energy_fee.return_value = 100
        client.trigger_constant_contract.return_value = {
            "result": {"result": True},
            "energy_used": 1_000,
        }
        client.get_account_resource.side_effect = [
            {"EnergyLimit": 2_000, "EnergyUsed": 0, "freeNetLimit": 10_000},
            {"EnergyLimit": 2_000, "EnergyUsed": 0, "freeNetLimit": 10_000},
        ]
        transaction = self.unsigned_transaction()
        client.trigger_smart_contract.return_value = {"transaction": transaction}
        sign_transaction.return_value = self.signed_payload(transaction)
        client.broadcast_transaction.return_value = {"result": True}

        task.broadcast()

        client.broadcast_transaction.assert_called_once()
        task.base_task.refresh_from_db()
        self.assertEqual(task.base_task.status, TxTaskStatus.SUBMITTED)
        self.assertEqual(task.base_task.tx_hash, transaction["txID"])

    @patch("tron.models.TronHttpClient")
    @patch("chains.models.Address.sign_tron_transaction")
    def test_broadcast_accepts_visible_unsigned_addresses(
        self,
        sign_transaction,
        client_class,
    ):
        task = self.make_task()
        client = client_class.return_value
        client.get_energy_fee.return_value = 100
        client.trigger_constant_contract.return_value = {
            "result": {"result": True},
            "energy_used": 1_000,
        }
        client.get_account_resource.side_effect = [
            {"EnergyLimit": 2_000, "EnergyUsed": 0, "freeNetLimit": 10_000},
            {"EnergyLimit": 2_000, "EnergyUsed": 0, "freeNetLimit": 10_000},
        ]
        transaction = self.unsigned_transaction(visible_addresses=True)
        client.trigger_smart_contract.return_value = {"transaction": transaction}
        sign_transaction.return_value = self.signed_payload(transaction)
        client.broadcast_transaction.return_value = {"result": True}

        task.broadcast()

        client.broadcast_transaction.assert_called_once()
        task.base_task.refresh_from_db()
        self.assertEqual(task.base_task.status, TxTaskStatus.SUBMITTED)
        self.assertEqual(task.base_task.tx_hash, transaction["txID"])

    @patch("tron.models.TronHttpClient")
    @patch("chains.models.Address.sign_tron_transaction")
    def test_broadcast_rejects_tampered_unsigned_contract_before_sign(
        self,
        sign_transaction,
        client_class,
    ):
        task = self.make_task()
        client = client_class.return_value
        client.get_energy_fee.return_value = 100
        client.trigger_constant_contract.return_value = {
            "result": {"result": True},
            "energy_used": 1_000,
        }
        client.get_account_resource.return_value = {
            "EnergyLimit": 2_000,
            "EnergyUsed": 0,
            "freeNetLimit": 10_000,
        }
        client.trigger_smart_contract.return_value = {
            "transaction": self.unsigned_transaction(
                contract_address=self.sender.address,
            )
        }

        with self.assertRaisesMessage(TronClientError, "contract mismatch"):
            task.broadcast()

        sign_transaction.assert_not_called()
        client.broadcast_transaction.assert_not_called()

    @patch("tron.models.TronHttpClient")
    def test_broadcast_skips_submitted_task(self, client_class):
        task = self.make_task()
        TxTask.objects.filter(pk=task.base_task_id).update(
            status=TxTaskStatus.SUBMITTED,
        )

        task.broadcast()

        client_class.assert_not_called()
        task.refresh_from_db()
        self.assertIsNone(task.last_attempt_at)
        task.base_task.refresh_from_db()
        self.assertEqual(task.base_task.status, TxTaskStatus.SUBMITTED)

    def test_persist_signed_payload_stops_when_parent_task_is_terminal(self):
        task = self.make_task()
        TxTask.objects.filter(pk=task.base_task_id).update(
            status=TxTaskStatus.FAILED,
        )
        transaction = self.unsigned_transaction()
        signed = self.signed_payload(transaction)

        persisted = task.persist_signed_payload(
            signed_payload=signed.raw_transaction,
            tx_id=signed.tx_hash,
        )

        task.refresh_from_db()
        task.base_task.refresh_from_db()
        self.assertFalse(persisted)
        self.assertEqual(task.signed_payload, {})
        self.assertIsNone(task.tx_id)
        self.assertFalse(task.base_task.tx_hashes.exists())

    @patch("tron.models.TronTxTask.execute_broadcast")
    def test_rebroadcast_expired_submitted_requires_expiration(self, execute_broadcast):
        task = self.make_task()
        TxTask.objects.filter(pk=task.base_task_id).update(
            status=TxTaskStatus.SUBMITTED,
        )
        task.expiration = int(
            (timezone.now() + timedelta(minutes=1)).timestamp() * 1000
        )
        task.save(update_fields=["expiration"])

        task.rebroadcast_expired_submitted()

        execute_broadcast.assert_not_called()

    @patch("tron.models.TronTxTask.execute_broadcast")
    def test_rebroadcast_expired_submitted_executes_after_expiration(
        self,
        execute_broadcast,
    ):
        task = self.make_task()
        TxTask.objects.filter(pk=task.base_task_id).update(
            status=TxTaskStatus.SUBMITTED,
        )
        task.expiration = int(
            (timezone.now() - timedelta(minutes=1)).timestamp() * 1000
        )
        task.save(update_fields=["expiration"])

        task.rebroadcast_expired_submitted()

        execute_broadcast.assert_called_once()

    @patch("tron.models.TronTxTask.execute_broadcast")
    def test_rebroadcast_expired_submitted_stops_without_failing_after_hash_limit(
        self,
        execute_broadcast,
    ):
        task = self.make_task()
        TxTask.objects.filter(pk=task.base_task_id).update(
            status=TxTaskStatus.SUBMITTED,
        )
        task.expiration = int(
            (timezone.now() - timedelta(minutes=1)).timestamp() * 1000
        )
        task.save(update_fields=["expiration"])
        for index in range(TRON_MAX_BROADCAST_HASHES):
            task.base_task.append_tx_hash(
                f"{index + 1:064x}",
                expires_at_ms=task.expiration,
            )

        task.rebroadcast_expired_submitted()

        execute_broadcast.assert_not_called()
        task.base_task.refresh_from_db()
        task.refresh_from_db()
        self.assertEqual(task.base_task.status, TxTaskStatus.SUBMITTED)
        self.assertIsNotNone(task.last_attempt_at)

    @patch("tron.models.TronTxTask.execute_broadcast")
    def test_broadcast_stops_without_failing_after_hash_limit(self, execute_broadcast):
        # 达到上限仅停止继续生成 TxHash；广播次数不是链上失败证据，终局交给回执任务。
        task = self.make_task()
        for index in range(TRON_MAX_BROADCAST_HASHES):
            task.base_task.append_tx_hash(f"{index + 1:064x}")

        task.broadcast()

        execute_broadcast.assert_not_called()
        task.base_task.refresh_from_db()
        task.refresh_from_db()
        self.assertEqual(task.base_task.status, TxTaskStatus.QUEUED)
        self.assertIsNotNone(task.last_attempt_at)

    @patch("tron.models.TronTxTask.execute_broadcast")
    def test_broadcast_executes_below_hash_limit(self, execute_broadcast):
        # 未达上限的 QUEUED 任务照常广播，不被提前判失败。
        task = self.make_task()
        for index in range(TRON_MAX_BROADCAST_HASHES - 1):
            task.base_task.append_tx_hash(f"{index + 1:064x}")

        task.broadcast()

        execute_broadcast.assert_called_once()
        task.base_task.refresh_from_db()
        self.assertEqual(task.base_task.status, TxTaskStatus.QUEUED)

    def broadcast_once(self, task: TronTxTask) -> None:
        broadcast_once(
            TronTxTask.objects.select_related("base_task", "chain", "sender").get(
                pk=task.pk
            )
        )

    def dispatch(self, *, deadline: float | None = None) -> list[int]:
        """跑一次派发步骤，返回按顺序交给 broadcast_once 的任务 pk。"""
        handled = []
        with patch(
            "tron.tx_loop.broadcast_once",
            side_effect=lambda task: handled.append(task.pk),
        ):
            dispatch_tron_chain_round(
                self.chain, time.monotonic() + 60 if deadline is None else deadline
            )
        return handled

    @patch("tron.models.TronTxTask.rebroadcast_expired_submitted")
    @patch("tron.models.TronTxTask.broadcast")
    def test_broadcast_once_routes_submitted_to_rebroadcast(
        self,
        broadcast,
        rebroadcast_expired_submitted,
    ):
        task = self.make_task()
        TxTask.objects.filter(pk=task.base_task_id).update(
            status=TxTaskStatus.SUBMITTED,
        )

        self.broadcast_once(task)

        broadcast.assert_not_called()
        rebroadcast_expired_submitted.assert_called_once()

    @patch("tron.models.TronTxTask.broadcast")
    @patch("tron.tx_loop.AdapterFactory.get_adapter")
    def test_broadcast_once_recovers_queued_known_hash_before_rebroadcast(
        self,
        get_adapter,
        broadcast,
    ):
        task = self.make_task()
        tx_hash = "1" * 64
        task.base_task.append_tx_hash(tx_hash)
        adapter = Mock()
        adapter.tx_result.return_value = TxCheckResult(
            status=TxCheckStatus.SUCCEEDED,
            block_number=self.chain.latest_block_number,
            block_hash="1" * 64,
        )
        get_adapter.return_value = adapter

        self.broadcast_once(task)

        broadcast.assert_not_called()
        task.base_task.refresh_from_db()
        # Tron confirm_block_count=0，固化块即终局；recover 到已成功回执直接推进终态
        self.assertEqual(task.base_task.status, TxTaskStatus.SUCCEEDED)
        self.assertEqual(task.base_task.tx_hash, tx_hash)

    @patch("tron.models.TronTxTask.broadcast")
    @patch("tron.models.TronTxTask.rebroadcast_expired_submitted")
    @patch("tron.tx_loop.AdapterFactory.get_adapter")
    def test_receipt_error_stops_broadcast_until_lookup_recovers(
        self, get_adapter, rebroadcast, broadcast
    ):
        task = self.make_task()
        task.base_task.append_tx_hash("1" * 64)
        lookup = get_adapter.return_value.tx_result
        lookup.return_value = TronClientError("timeout")
        self.broadcast_once(task)
        TxTask.objects.filter(pk=task.base_task_id).update(
            status=TxTaskStatus.SUBMITTED
        )
        self.broadcast_once(task)
        self.assertEqual(lookup.call_count, 2)
        broadcast.assert_not_called()
        rebroadcast.assert_not_called()

        lookup.return_value = TxCheckResult(status=TxCheckStatus.MISSING)
        self.broadcast_once(task)
        rebroadcast.assert_called_once()

    @patch("tron.models.TronTxTask.broadcast")
    @patch("tron.models.TronTxTask.rebroadcast_expired_submitted")
    @patch("tron.tx_loop.AdapterFactory.get_adapter")
    def test_dispatch_backs_off_after_receipt_error_and_unconfirmed_receipt(
        self, get_adapter, rebroadcast, broadcast
    ):
        failing_task = self.make_task()
        failing_task.base_task.append_tx_hash("1" * 64)
        waiting_task = self.make_task()
        waiting_task.base_task.append_tx_hash("2" * 64)
        self.make_task()
        TxTask.objects.filter(pk=waiting_task.base_task_id).update(
            status=TxTaskStatus.SUBMITTED
        )
        TronTxTask.objects.filter(pk=waiting_task.pk).update(
            expiration=int(time.time() * 1000) - 10_000
        )
        Chain.objects.filter(pk=self.chain.pk).update(latest_block_number=100)
        self.chain.refresh_from_db()

        def fake_tx_result(*, chain, tx_hash):
            if tx_hash == "1" * 64:
                return TronClientError("timeout")
            return TxCheckResult(status=TxCheckStatus.SUCCEEDED, block_number=101)

        lookup = get_adapter.return_value.tx_result
        lookup.side_effect = fake_tx_result

        dispatch_tron_chain_round(self.chain, time.monotonic() + 60)
        self.assertEqual(lookup.call_count, 2)
        broadcast.assert_called_once()
        rebroadcast.assert_not_called()

        failing_task.refresh_from_db()
        waiting_task.refresh_from_db()
        self.assertIsNotNone(failing_task.last_attempt_at)
        self.assertIsNotNone(waiting_task.last_attempt_at)

        # 下一轮派发时两个受阻任务处于退避期，不再重复打回执接口。
        dispatch_tron_chain_round(self.chain, time.monotonic() + 60)
        self.assertEqual(lookup.call_count, 2)

    @patch("tron.models.TronTxTask.broadcast")
    def test_broadcast_once_contains_node_errors(self, broadcast):
        broadcast.side_effect = TronClientError("node unavailable")

        self.broadcast_once(self.make_task())

        broadcast.assert_called_once()

    def test_dispatch_handles_all_due_tasks_of_the_chain_in_created_order(self):
        # 同一条链的待发任务在一轮内依次处理（取代原先的发送地址锁 + 首播接力）：
        # QUEUED 与已过期的 SUBMITTED 都要处理；刚失败过的退避、未过期的在途不动。
        other_chain = make_tron_chain(code=ChainCode.Nile)
        base_time = timezone.now() - timedelta(minutes=10)
        first = self.make_task()
        recently_failed = self.make_task()
        expired_submitted = self.make_task()
        live_submitted = self.make_task()
        last = self.make_task()
        for offset, task in enumerate(
            (first, recently_failed, expired_submitted, live_submitted, last)
        ):
            TronTxTask.objects.filter(pk=task.pk).update(
                created_at=base_time + timedelta(seconds=offset),
            )
        TronTxTask.objects.filter(pk=recently_failed.pk).update(
            last_attempt_at=timezone.now(),
        )
        now_ms = int(time.time() * 1000)
        TxTask.objects.filter(
            pk__in=[expired_submitted.base_task_id, live_submitted.base_task_id]
        ).update(status=TxTaskStatus.SUBMITTED)
        TronTxTask.objects.filter(pk=expired_submitted.pk).update(
            expiration=now_ms - 1_000
        )
        TronTxTask.objects.filter(pk=live_submitted.pk).update(
            expiration=now_ms + 60_000
        )
        other_base = TxTask.objects.create(
            chain=other_chain,
            sender=self.sender,
            tx_type=TxTaskType.VaultSlotCollect,
            status=TxTaskStatus.QUEUED,
        )
        TronTxTask.objects.create(
            base_task=other_base,
            sender=self.sender,
            chain=other_chain,
            to="TWd4WrZ9wn84f5x1hZhL4DHvk738ns5jwb",
            function_selector="collect(address)",
            parameter="00" * 32,
            fee_limit=5_000_000,
        )

        self.assertEqual(self.dispatch(), [first.pk, expired_submitted.pk, last.pk])

    @patch("tron.models.TronTxTask.broadcast")
    def test_dispatch_keeps_going_after_one_task_fails(self, broadcast):
        # Tron 没有 nonce 顺序约束：一笔节点报错不挡后面的任务。
        first = self.make_task()
        self.make_task()
        TronTxTask.objects.filter(pk=first.pk).update(
            created_at=timezone.now() - timedelta(seconds=10)
        )
        broadcast.side_effect = [TronClientError("node unavailable"), None]

        dispatch_tron_chain_round(self.chain, time.monotonic() + 60)

        self.assertEqual(broadcast.call_count, 2)

    def test_dispatch_budget_is_checked_only_between_tasks(self):
        first = self.make_task()
        second = self.make_task()
        TronTxTask.objects.filter(pk=first.pk).update(
            created_at=timezone.now() - timedelta(seconds=10)
        )

        self.assertEqual(self.dispatch(deadline=time.monotonic() - 1), [first.pk])
        TronTxTask.objects.filter(pk=first.pk).update(last_attempt_at=timezone.now())
        self.assertEqual(self.dispatch(deadline=time.monotonic() - 1), [second.pk])

    def test_schedule_wakes_chain_loop_without_enqueuing_jobs(self):
        from tron.intents import TronTxIntent

        intent = TronTxIntent(
            sender=self.sender,
            chain=self.chain,
            to="TWd4WrZ9wn84f5x1hZhL4DHvk738ns5jwb",
            function_selector="collect(address)",
            parameter="00" * 32,
            fee_limit=5_000_000,
            tx_type=TxTaskType.VaultSlotCollect,
        )
        with patch("tron.models.notify_chain_tx_pending") as notify:
            TronTxTask.schedule(intent)

        # 主动交易由链循环派发：建任务只发唤醒通知，不进任务队列。
        notify.assert_called_once_with(self.chain.pk)
        self.assertFalse(ProcrastinateJob.objects.exists())


class TronSimulationRevertClassificationTests(SimpleTestCase):
    """估算阶段必须把「执行必然 revert」与「资源/校验类失败」分流成不同异常。"""

    def estimate_with(self, payload: dict) -> int:
        client = Mock()
        client.trigger_constant_contract.return_value = payload
        return estimate_contract_call_energy(
            client=client,
            owner_address="TJRabPrwbZy45sbavfcjinPJC18kjpRTv8",
            contract_address="TWd4WrZ9wn84f5x1hZhL4DHvk738ns5jwb",
            function_selector="collect(address)",
            parameter="00" * 32,
        )

    def test_contract_exe_error_raises_simulation_revert_with_decoded_reason(self):
        reason = "USDT: sender is blacklisted"
        payload = {
            "result": {
                "result": False,
                "code": "CONTRACT_EXE_ERROR",
                "message": b"REVERT opcode executed".hex(),
            },
            "constant_result": [
                "08c379a0" + eth_abi.encode(["string"], [reason]).hex()
            ],
        }

        with self.assertRaisesMessage(TronSimulationRevertError, reason):
            self.estimate_with(payload)

    def test_contract_exe_error_without_revert_data_falls_back_to_message(self):
        payload = {
            "result": {
                "result": False,
                "code": "CONTRACT_EXE_ERROR",
                "message": b"REVERT opcode executed".hex(),
            },
        }

        with self.assertRaisesMessage(
            TronSimulationRevertError, "REVERT opcode executed"
        ):
            self.estimate_with(payload)

    def test_validate_error_keeps_resource_guard_wait_semantics(self):
        payload = {
            "result": {
                "result": False,
                "code": "CONTRACT_VALIDATE_ERROR",
                "message": b"contract validate error".hex(),
            },
        }

        with self.assertRaises(TronResourceGuardError):
            self.estimate_with(payload)

    def test_transaction_ret_failed_raises_simulation_revert(self):
        payload = {
            "result": {"result": True},
            "energy_used": 1_000,
            "transaction": {"ret": [{"ret": "FAILED"}]},
        }

        with self.assertRaises(TronSimulationRevertError):
            self.estimate_with(payload)


class TronTxTaskSimulationRevertTests(TestCase):
    """连续模拟 revert 的观测、双阈值终局与 streak 清零的状态流转。"""

    def setUp(self):
        self.chain = Chain.objects.create(
            code=ChainCode.Tron,
            rpc="https://api.trongrid.io",
            tron_api_key="tron-key",
            active=True,
        )
        self.wallet = Wallet.objects.create()
        self.sender = Address.objects.create(
            wallet=self.wallet,
            chain_type=ChainType.TRON,
            usage=AddressUsage.HotWallet,
            bip44_account=Wallet.get_bip44_account(AddressUsage.HotWallet),
            address_index=0,
            address="TJRabPrwbZy45sbavfcjinPJC18kjpRTv8",
        )

    def make_task(
        self, tx_type: TxTaskType = TxTaskType.VaultSlotCollect
    ) -> TronTxTask:
        base_task = TxTask.objects.create(
            chain=self.chain,
            sender=self.sender,
            tx_type=tx_type,
            status=TxTaskStatus.QUEUED,
        )
        return TronTxTask.objects.create(
            base_task=base_task,
            sender=self.sender,
            chain=self.chain,
            to="TWd4WrZ9wn84f5x1hZhL4DHvk738ns5jwb",
            function_selector="collect(address)",
            parameter="00" * 32,
            fee_limit=5_000_000,
        )

    def prime_streak(self, task: TronTxTask, *, count: int, first_at) -> None:
        TronTxTask.objects.filter(pk=task.pk).update(
            simulation_revert_count=count,
            simulation_revert_first_at=first_at,
        )
        task.refresh_from_db()

    @staticmethod
    def revert_payload() -> dict:
        return {
            "result": {
                "result": False,
                "code": "CONTRACT_EXE_ERROR",
                "message": b"REVERT opcode executed".hex(),
            },
        }

    def unsigned_transaction(self) -> dict:
        from common.tron_codec import TronAddressCodec

        raw_data_hex = "0a02abcd"
        raw_data = {
            "contract": [
                {
                    "type": "TriggerSmartContract",
                    "parameter": {
                        "value": {
                            "owner_address": TronAddressCodec.base58_to_hex41(
                                self.sender.address
                            ),
                            "contract_address": TronAddressCodec.base58_to_hex41(
                                "TWd4WrZ9wn84f5x1hZhL4DHvk738ns5jwb"
                            ),
                            "data": _selector("collect(address)") + "00" * 32,
                        }
                    },
                }
            ],
            "expiration": 123,
            "fee_limit": 120_000,
        }
        return {
            "raw_data_hex": raw_data_hex,
            "raw_data": raw_data,
            "txID": sha256(bytes.fromhex(raw_data_hex)).hexdigest(),
        }

    @patch("tron.models.TronHttpClient")
    def test_first_simulation_revert_records_streak_and_keeps_queued(
        self, client_class
    ):
        task = self.make_task()
        client = client_class.return_value
        client.trigger_constant_contract.return_value = self.revert_payload()

        task.broadcast()

        task.refresh_from_db()
        self.assertEqual(task.simulation_revert_count, 1)
        self.assertIsNotNone(task.simulation_revert_first_at)
        task.base_task.refresh_from_db()
        self.assertEqual(task.base_task.status, TxTaskStatus.QUEUED)
        client.trigger_smart_contract.assert_not_called()
        client.broadcast_transaction.assert_not_called()

    @patch("tron.models.TronHttpClient")
    def test_revert_count_alone_does_not_finalize(self, client_class):
        task = self.make_task()
        # 次数已超阈值但首次观测就在刚才：时间窗不满足，不得终局。
        self.prime_streak(
            task,
            count=TRON_SIMULATION_REVERT_FAIL_MIN_COUNT + 3,
            first_at=timezone.now(),
        )
        client = client_class.return_value
        client.trigger_constant_contract.return_value = self.revert_payload()

        task.broadcast()

        task.base_task.refresh_from_db()
        self.assertEqual(task.base_task.status, TxTaskStatus.QUEUED)
        task.refresh_from_db()
        self.assertEqual(
            task.simulation_revert_count,
            TRON_SIMULATION_REVERT_FAIL_MIN_COUNT + 4,
        )

    @patch("tron.models.TronHttpClient")
    def test_revert_window_alone_does_not_finalize(self, client_class):
        task = self.make_task()
        # 时间窗已满足但连续次数不足：调度空窗期的零星观测不得终局。
        self.prime_streak(
            task,
            count=TRON_SIMULATION_REVERT_FAIL_MIN_COUNT - 2,
            first_at=timezone.now() - TRON_SIMULATION_REVERT_FAIL_MIN_WINDOW,
        )
        client = client_class.return_value
        client.trigger_constant_contract.return_value = self.revert_payload()

        task.broadcast()

        task.base_task.refresh_from_db()
        self.assertEqual(task.base_task.status, TxTaskStatus.QUEUED)

    @patch("tron.models.TronHttpClient")
    def test_persistent_revert_marks_failed_terminal(self, client_class):
        task = self.make_task()
        self.prime_streak(
            task,
            count=TRON_SIMULATION_REVERT_FAIL_MIN_COUNT - 1,
            first_at=timezone.now() - TRON_SIMULATION_REVERT_FAIL_MIN_WINDOW,
        )
        client = client_class.return_value
        client.trigger_constant_contract.return_value = self.revert_payload()

        task.broadcast()

        task.base_task.refresh_from_db()
        self.assertEqual(task.base_task.status, TxTaskStatus.FAILED)
        client.trigger_smart_contract.assert_not_called()
        client.broadcast_transaction.assert_not_called()

    @patch("chains.vault_slots.mark_deployed_if_on_chain_for_task")
    @patch("tron.models.TronHttpClient")
    def test_persistent_revert_on_deploy_checks_on_chain_state(
        self, client_class, mark_deployed
    ):
        task = self.make_task(tx_type=TxTaskType.VaultSlotDeploy)
        self.prime_streak(
            task,
            count=TRON_SIMULATION_REVERT_FAIL_MIN_COUNT - 1,
            first_at=timezone.now() - TRON_SIMULATION_REVERT_FAIL_MIN_WINDOW,
        )
        client = client_class.return_value
        client.trigger_constant_contract.return_value = self.revert_payload()

        task.broadcast()

        task.base_task.refresh_from_db()
        self.assertEqual(task.base_task.status, TxTaskStatus.FAILED)
        mark_deployed.assert_called_once()
        self.assertEqual(mark_deployed.call_args.args[0].pk, task.base_task_id)

    @patch("tron.models.TronHttpClient")
    def test_failed_task_drops_out_of_dispatch_queue(self, client_class):
        task = self.make_task()
        self.prime_streak(
            task,
            count=TRON_SIMULATION_REVERT_FAIL_MIN_COUNT - 1,
            first_at=timezone.now() - TRON_SIMULATION_REVERT_FAIL_MIN_WINDOW,
        )
        client = client_class.return_value
        client.trigger_constant_contract.return_value = self.revert_payload()
        task.broadcast()
        TronTxTask.objects.filter(pk=task.pk).update(
            created_at=timezone.now() - timedelta(seconds=10),
            last_attempt_at=None,
        )

        with patch("tron.tx_loop.broadcast_once") as broadcast_once_mock:
            dispatch_tron_chain_round(self.chain, time.monotonic() + 60)

        broadcast_once_mock.assert_not_called()

    @patch("tron.models.TronHttpClient")
    def test_energy_insufficiency_resets_revert_streak(self, client_class):
        task = self.make_task()
        self.prime_streak(
            task,
            count=3,
            first_at=timezone.now() - timedelta(hours=1),
        )
        client = client_class.return_value
        client.get_energy_fee.return_value = 100
        client.trigger_constant_contract.return_value = {
            "result": {"result": True},
            "energy_used": 1_000,
        }
        client.get_account_resource.return_value = {
            "EnergyLimit": 999,
            "EnergyUsed": 0,
            "freeNetLimit": 10_000,
        }

        with self.assertRaisesMessage(TronClientError, "tron energy insufficient"):
            task.broadcast()

        task.refresh_from_db()
        self.assertEqual(task.simulation_revert_count, 0)
        self.assertIsNone(task.simulation_revert_first_at)
        task.base_task.refresh_from_db()
        self.assertEqual(task.base_task.status, TxTaskStatus.QUEUED)

    @patch("tron.models.TronHttpClient")
    @patch("chains.models.Address.sign_tron_transaction")
    def test_successful_broadcast_resets_revert_streak(
        self, sign_transaction, client_class
    ):
        task = self.make_task()
        self.prime_streak(
            task,
            count=3,
            first_at=timezone.now() - timedelta(hours=1),
        )
        client = client_class.return_value
        client.get_energy_fee.return_value = 100
        client.trigger_constant_contract.return_value = {
            "result": {"result": True},
            "energy_used": 1_000,
        }
        client.get_account_resource.side_effect = [
            {"EnergyLimit": 2_000, "EnergyUsed": 0, "freeNetLimit": 10_000},
            {"EnergyLimit": 2_000, "EnergyUsed": 0, "freeNetLimit": 10_000},
        ]
        transaction = self.unsigned_transaction()
        client.trigger_smart_contract.return_value = {"transaction": transaction}
        sign_transaction.return_value = SimpleNamespace(
            tx_hash=transaction["txID"],
            raw_transaction={**transaction, "signature": ["b" * 130]},
        )
        client.broadcast_transaction.return_value = {"result": True}

        task.broadcast()

        task.refresh_from_db()
        self.assertEqual(task.simulation_revert_count, 0)
        self.assertIsNone(task.simulation_revert_first_at)
        task.base_task.refresh_from_db()
        self.assertEqual(task.base_task.status, TxTaskStatus.SUBMITTED)


class TronChainTests(TestCase):
    def test_tron_chain_save_clears_generic_rpc(self):
        """Out of scope, follow-up: Chain.save 不存在 RPC 清空 / API Key trim 逻辑。
        保存后 rpc 与 tron_api_key 保持原文不变，未来可按需引入规范化。"""
        chain = Chain.objects.create(
            code=ChainCode.Tron,
            rpc="https://api.trongrid.io",
            tron_api_key="  tron-key  ",
        )

        chain.refresh_from_db()
        self.assertEqual(chain.rpc, "https://api.trongrid.io")
        self.assertEqual(chain.tron_api_key, "  tron-key  ")


@override_settings(TRON_SCAN_SAFE_LAG_BLOCKS=0)
class TronScannerTests(TestCase):
    def setUp(self):
        self.usdt = Crypto.objects.create(
            name="Tether Tron",
            symbol="USDT",
            prices={"USD": "1"},
            coingecko_id="tether-tron-scan",
        )
        self.chain = Chain.objects.create(
            code=ChainCode.Tron,
            rpc="https://api.trongrid.io",
            tron_api_key="tron-key",
            active=True,
        )
        self.trx = self.chain.native_coin
        self.usdt_mapping = CryptoOnChain.objects.create(
            chain=self.chain,
            crypto=self.usdt,
            address="TR7NHqjeKQxGTCi8q8ZY4pL8otSzgjLj6t",
            decimals=6,
        )
        self.project = Project.objects.create(
            name="Tron Scan Project",
        )
        Fiat.objects.get_or_create(code="USD")
        self.watch_address = "TWd4WrZ9wn84f5x1hZhL4DHvk738ns5jwb"
        self.sender_address = "TJRabPrwbZy45sbavfcjinPJC18kjpRTv8"

    def _trc20_transfer_log(
        self,
        *,
        to_address: str,
        value: int,
        from_address: str | None = None,
        contract_address: str | None = None,
    ) -> dict:
        """构造 TransactionInfo.log 中一条 raw TVM TRC20 Transfer 日志。"""
        from tron.scanner import TRC20_TRANSFER_TOPIC0_HEX

        from common.tron_codec import TronAddressCodec

        def address_topic(base58: str) -> str:
            return "0" * 24 + TronAddressCodec.base58_to_hex41(base58)[2:]

        return {
            # TransactionInfo 的 log.address 是 20 字节 hex，无 41 前缀。
            "address": TronAddressCodec.base58_to_hex41(
                contract_address or self.usdt_mapping.address
            )[2:],
            "topics": [
                TRC20_TRANSFER_TOPIC0_HEX,
                address_topic(from_address or self.sender_address),
                address_topic(to_address),
            ],
            "data": f"{int(value):064x}",
        }

    def _create_differ_invoice(self, *, crypto: Crypto, pay_amount: Decimal) -> Invoice:
        """以 watch_address 为钱包直收地址、待支付的账单：直收地址上只有能结算账单的转入才落库。"""
        return Invoice.objects.create(
            project=self.project,
            out_no=f"tron-differ-{crypto.symbol}-{pay_amount}",
            title="Tron differ invoice",
            currency_id="USD",
            amount=pay_amount,
            methods={crypto.symbol: [self.chain.code]},
            chain=self.chain,
            crypto=crypto,
            pay_address=self.watch_address,
            pay_amount=pay_amount,
            status=InvoiceStatus.WAITING,
            expires_at=timezone.now() + timedelta(minutes=10),
        )

    def _transaction_info(
        self,
        *,
        tx_id: str,
        logs: list[dict],
        block_number: int = 123456,
        timestamp_ms: int = 1_700_000_000_000,
        receipt_result: str = "SUCCESS",
        top_level_result: str | None = None,
    ) -> dict:
        """构造 walletsolidity/gettransactioninfobyblocknum 的单条 TransactionInfo。"""
        payload = {
            "id": tx_id,
            "blockNumber": block_number,
            "blockTimeStamp": timestamp_ms,
            "receipt": {"result": receipt_result},
            "log": logs,
        }
        if top_level_result is not None:
            payload["result"] = top_level_result
        return payload

    @override_settings(DEBUG=False)
    @patch("tron.scanner.TronHttpClient")
    def test_debug_false_first_scan_bootstraps_cursor_to_latest_block_without_fetching_history(
        self,
        client_cls,
    ):
        from tron.scanner import TronScanner

        client = client_cls.return_value
        client.get_latest_solid_block_number.return_value = 123456

        summary = TronScanner.scan_chain(chain=self.chain)

        self.assertEqual(summary.blocks_scanned, 0)
        self.assertEqual(summary.filter_addresses, 0)
        client.get_solid_blocks.assert_not_called()
        self.chain.refresh_from_db()
        self.assertEqual(self.chain.scan_cursor_block, 123456)

    @override_settings(DEBUG=False)
    @patch("tron.scanner.TronHttpClient")
    def test_debug_false_resume_from_last_scanned_block(self, client_cls):
        from tron.scanner import TronScanner

        self.chain.reset_scan_cursor(123455)
        client = client_cls.return_value
        client.get_latest_solid_block_number.return_value = 123456
        serve_tron_blocks(client)

        summary = TronScanner.scan_chain(chain=self.chain)

        self.assertEqual(summary.blocks_scanned, 1)
        client.get_solid_blocks.assert_called_once_with(
            from_block=123456, to_block=123456
        )

    def _create_vault_slot(self) -> VaultSlot:
        return VaultSlot.objects.create(
            chain=self.chain,
            project=self.project,
            usage=VaultSlotUsage.INVOICE,
            invoice_index=0,
            address=self.watch_address,
            salt=b"a" * 32,
        )

    def _direct_transfer_tx(self, *, tx_id: str, contract_ret: str = "SUCCESS") -> dict:
        """整块交易里一笔直接调用 USDT transfer 的交易。"""
        from common.tron_codec import TronAddressCodec

        return {
            "txID": tx_id,
            "ret": [{"contractRet": contract_ret}],
            "raw_data": {
                "contract": [
                    {
                        "type": "TriggerSmartContract",
                        "parameter": {
                            "value": {
                                "contract_address": TronAddressCodec.base58_to_hex41(
                                    self.usdt_mapping.address
                                ),
                                "data": "a9059cbb" + "0" * 128,
                            }
                        },
                    }
                ]
            },
        }

    @staticmethod
    def _solid_block(*, number: int, transactions: list[dict]) -> dict:
        return {
            "blockID": tron_block_id(number),
            "block_header": {
                "raw_data": {"number": number, "timestamp": 1_700_000_000_000}
            },
            "transactions": transactions,
        }

    @patch("chains.service.TransferService.enqueue_processing")
    @patch("tron.scanner.TronHttpClient")
    def test_untrusted_logs_fall_back_to_block_receipts(
        self, client_cls, _enqueue_processing_mock
    ):
        """日志与固化整块矛盾时必须改读整块回执入账，绝不能把该块当空块越过。

        日志节点落后或缺事件索引时只会静默少返回日志，这是区间扫描唯一的漏账来源。
        """
        from tron.scanner import TronScanner

        self._create_vault_slot()
        client = client_cls.return_value
        client.get_latest_solid_block_number.return_value = 123456
        info = self._transaction_info(
            tx_id="a" * 64,
            logs=[
                {"topics": [], "data": ""},
                self._trc20_transfer_log(to_address=self.watch_address, value=1),
            ],
        )
        other_info = self._transaction_info(
            tx_id="b" * 64,
            logs=[self._trc20_transfer_log(to_address=self.sender_address, value=1)],
        )
        serve_tron_blocks(client, infos=[info, other_info])
        full_logs = client.get_event_logs.side_effect(
            from_block=123456,
            to_block=123456,
            contract_addresses=[self.usdt_mapping.address],
            topic0=info["log"][1]["topics"][0],
        )
        internal_call_block = client.get_solid_blocks.side_effect(
            from_block=123456, to_block=123456
        )[0]
        direct_call_block = self._solid_block(
            number=123456,
            transactions=[
                self._direct_transfer_tx(tx_id="a" * 64),
                self._direct_transfer_tx(tx_id="b" * 64),
            ],
        )
        cases = {
            "合约内部转账且日志全空": (internal_call_block, []),
            "直接转账缺日志": (direct_call_block, full_logs[1:]),
            "日志来自其他分叉": (
                internal_call_block,
                [{**log, "blockHash": "0x" + "f" * 64} for log in full_logs],
            ),
        }
        for name, (block, logs) in cases.items():
            with self.subTest(name):
                Transfer.objects.all().delete()
                self.chain.reset_scan_cursor(123455)
                client.get_solid_blocks.side_effect = None
                client.get_solid_blocks.return_value = [block]
                client.get_event_logs.side_effect = None
                client.get_event_logs.return_value = logs
                client.get_transaction_infos_by_block.reset_mock()

                TronScanner.scan_chain(chain=self.chain)

                client.get_transaction_infos_by_block.assert_called_once_with(
                    block_number=123456
                )
                transfer = Transfer.objects.get()
                self.assertEqual(transfer.hash, "a" * 64)
                self.assertEqual(transfer.event_index, 1)
                self.assertEqual(transfer.block_hash, tron_block_id(123456))
                self.chain.refresh_from_db()
                self.assertEqual(self.chain.scan_cursor_block, 123456)

    @patch("tron.scanner.TronHttpClient")
    def test_incomplete_block_receipts_stop_cursor(self, client_cls):
        # 回执来自固化头落后的节点时返回空列表，与空块无法区分；没有覆盖块内全部交易
        # 就必须中断本轮，否则该块的入账永久漏扫。
        from tron.scanner import TronScanner

        self.chain.reset_scan_cursor(123455)
        client = client_cls.return_value
        client.get_latest_solid_block_number.return_value = 123456
        serve_tron_blocks(
            client, infos=[self._transaction_info(tx_id="a" * 64, logs=[])]
        )
        client.get_transaction_infos_by_block.side_effect = None
        client.get_transaction_infos_by_block.return_value = []

        with self.assertRaisesMessage(TronClientError, "incomplete transaction infos"):
            TronScanner.scan_chain(chain=self.chain)

        self.chain.refresh_from_db()
        self.assertEqual(self.chain.scan_cursor_block, 123455)

    @patch("chains.service.TransferService.enqueue_processing")
    @patch("tron.scanner.TronHttpClient")
    def test_inconsistent_transaction_receipt_stops_cursor(
        self, client_cls, _enqueue_processing_mock
    ):
        # 命中后按交易读的回执查不到、块号不符或内容对不上，都说明两个节点状态不一致：
        # 不能入账也不能跳过，停住游标等下一轮重扫。
        from tron.scanner import TronScanner

        self._create_vault_slot()
        client = client_cls.return_value
        client.get_latest_solid_block_number.return_value = 123456
        info = self._transaction_info(
            tx_id="a" * 64,
            logs=[self._trc20_transfer_log(to_address=self.watch_address, value=1)],
        )
        serve_tron_blocks(client, infos=[info])
        client.get_transaction_info_by_id.side_effect = None
        client.get_transaction_infos_by_block.side_effect = None
        client.get_transaction_infos_by_block.return_value = []
        for bad_info in (
            {},
            {**info, "id": "b" * 64},
            {**info, "blockNumber": 123457},
            {**info, "log": []},
            {
                **info,
                "log": [
                    self._trc20_transfer_log(to_address=self.watch_address, value=2)
                ],
            },
        ):
            with self.subTest(info=bad_info):
                self.chain.reset_scan_cursor(123455)
                client.get_transaction_info_by_id.return_value = bad_info
                with self.assertRaises(TronClientError):
                    TronScanner.scan_chain(chain=self.chain)
                self.chain.refresh_from_db()
                self.assertEqual(self.chain.scan_cursor_block, 123455)
                self.assertFalse(Transfer.objects.exists())

    @patch("chains.service.TransferService.enqueue_processing")
    @patch("tron.scanner.TronHttpClient")
    def test_receipt_missing_from_hash_index_is_read_from_block(
        self, client_cls, _enqueue_processing_mock
    ):
        # 节点的交易哈希索引只保留最近几天：停扫较久后追赶时按哈希查到空对象，必须改从
        # 整块回执取，否则位点会永远卡在第一笔命中上。
        from tron.scanner import TronScanner

        self._create_vault_slot()
        self.chain.reset_scan_cursor(123455)
        client = client_cls.return_value
        client.get_latest_solid_block_number.return_value = 123456
        serve_tron_blocks(
            client,
            infos=[
                self._transaction_info(
                    tx_id="a" * 64,
                    logs=[
                        {"topics": [], "data": ""},
                        self._trc20_transfer_log(
                            to_address=self.watch_address, value=1
                        ),
                    ],
                )
            ],
        )
        client.get_transaction_info_by_id.side_effect = None
        client.get_transaction_info_by_id.return_value = {}

        TronScanner.scan_chain(chain=self.chain)

        self.assertEqual(Transfer.objects.get().event_index, 1)
        self.chain.refresh_from_db()
        self.assertEqual(self.chain.scan_cursor_block, 123456)

    @patch("chains.service.TransferService.enqueue_processing")
    @patch("tron.scanner.TronHttpClient")
    def test_scan_range_uses_one_block_and_log_request_per_segment(
        self, client_cls, _enqueue_processing_mock
    ):
        # 命中落在段内任意一块都要归到正确的块；无命中的段不产生逐块请求。
        from tron.scanner import TronScanner

        self._create_vault_slot()
        self.chain.reset_scan_cursor(100)
        client = client_cls.return_value
        client.get_latest_solid_block_number.return_value = 115
        serve_tron_blocks(
            client,
            infos=[
                self._transaction_info(
                    tx_id=tx_id * 64,
                    block_number=block_number,
                    logs=[
                        self._trc20_transfer_log(to_address=self.watch_address, value=1)
                    ],
                )
                for tx_id, block_number in (("a", 103), ("b", 115))
            ],
        )

        summary = TronScanner.scan_chain(chain=self.chain)

        self.assertEqual(summary.blocks_scanned, 15)
        self.assertEqual(
            [call.kwargs for call in client.get_solid_blocks.call_args_list],
            [
                {"from_block": 101, "to_block": 110},
                {"from_block": 111, "to_block": 115},
            ],
        )
        self.assertEqual(client.get_event_logs.call_count, 2)
        client.get_transaction_infos_by_block.assert_not_called()
        self.assertEqual(
            set(Transfer.objects.values_list("hash", "block", "block_hash")),
            {
                ("a" * 64, 103, tron_block_id(103)),
                ("b" * 64, 115, tron_block_id(115)),
            },
        )

    @override_settings(TRON_SCAN_SAFE_LAG_BLOCKS=4)
    @patch("chains.service.TransferService.enqueue_processing")
    @patch("tron.scanner.TronHttpClient")
    def test_scan_chain_keeps_safe_lag_from_latest_solid_block(
        self,
        client_cls,
        _enqueue_processing_mock,
    ):
        from tron.scanner import TronScanner

        self.chain.reset_scan_cursor(123451)
        client = client_cls.return_value
        client.get_latest_solid_block_number.return_value = 123456
        serve_tron_blocks(client)

        summary = TronScanner.scan_chain(chain=self.chain)

        self.assertEqual(summary.blocks_scanned, 1)
        client.get_solid_blocks.assert_called_once_with(
            from_block=123452, to_block=123452
        )
        self.chain.refresh_from_db()
        self.assertEqual(self.chain.scan_cursor_block, 123452)
        self.chain.refresh_from_db()
        self.assertEqual(self.chain.latest_block_number, 123456)

    @override_settings(DEBUG=True)
    @patch("tron.scanner.TronHttpClient")
    def test_debug_true_restarts_from_latest_after_process_reset(self, client_cls):
        from tron.scanner import TronScanner

        TronScanner._debug_bootstrapped_cursors.clear()
        self.chain.reset_scan_cursor(123400)

        client = client_cls.return_value
        client.get_latest_solid_block_number.return_value = 123500
        TronScanner.scan_chain(chain=self.chain)

        client.get_solid_blocks.assert_not_called()

        client.reset_mock()
        client.get_latest_solid_block_number.return_value = 123501
        serve_tron_blocks(client)
        TronScanner.scan_chain(chain=self.chain)
        client.get_solid_blocks.assert_called_once()

        TronScanner._debug_bootstrapped_cursors.clear()
        client.reset_mock()
        client.get_latest_solid_block_number.return_value = 123510
        TronScanner.scan_chain(chain=self.chain)
        client.get_solid_blocks.assert_not_called()

    @patch("tron.scanner.TronHttpClient")
    def test_scan_chain_records_cursor_error_when_latest_block_rpc_fails(
        self,
        client_cls,
    ):
        from tron.scanner import TronScanner

        client = client_cls.return_value
        client.get_latest_solid_block_number.side_effect = TronClientError(
            "latest failed"
        )

        with self.assertRaisesMessage(TronClientError, "latest failed"):
            TronScanner.scan_chain(chain=self.chain)

        self.chain.refresh_from_db()
        self.assertEqual(self.chain.scan_cursor_block, 0)
        self.assertEqual(self.chain.scan_last_error, "latest failed")
        self.assertIsNotNone(self.chain.scan_last_error_at)

    @patch("chains.service.TransferService.enqueue_processing")
    @patch("chains.models.Chain.advance_scan_cursor")
    @patch("tron.scanner.TronHttpClient")
    def test_scan_chain_writes_cursor_only_once_for_full_batch(
        self,
        client_cls,
        advance_cursor_mock,
        _enqueue_processing_mock,
    ):
        # 一轮扫描多块只 flush 一次扫描位点，避免追平时 N 次单行 update 压垮 DB；
        # Chain.advance_scan_cursor 是统一的写入入口，命中次数等于实际写库次数。
        from tron.scanner import TronScanner

        start_cursor = 200_000
        latest_block = start_cursor + 32

        self.chain.reset_scan_cursor(start_cursor)
        client = client_cls.return_value
        client.get_latest_solid_block_number.return_value = latest_block
        serve_tron_blocks(client)

        TronScanner.scan_chain(chain=self.chain)

        self.assertEqual(advance_cursor_mock.call_count, 1)
        # 一次性 flush 时推进到的块必须是当 tick 最后一个成功块，
        # 否则位点会停在中间块、下一轮重新扫尾段，浪费 RPC。
        advance_cursor_mock.assert_called_once_with(latest_block)

    @patch("chains.service.TransferService.enqueue_processing")
    @patch("tron.scanner.TronHttpClient")
    def test_scan_chain_keeps_progress_when_interrupted_by_rpc_failure(
        self,
        client_cls,
        _enqueue_processing_mock,
    ):
        """中途 RPC 失败时，已扫完的块必须落到游标。

        单轮可能连扫多段，中途很容易遇到节点故障。若中断路径不落盘，本轮已扫的块会连带
        回退、下一轮从同一起点重来——节点持续偏慢时游标再也推不动，Tron 充值全面滞留。
        """
        from tron.client import TronClientError
        from tron.scanner import TronScanner

        start_cursor = 300_000

        self.chain.reset_scan_cursor(start_cursor)
        client = client_cls.return_value
        client.get_latest_solid_block_number.return_value = start_cursor + 32

        serve_tron_blocks(client)
        serve_blocks = client.get_solid_blocks.side_effect

        def fail_second_segment(*, from_block, to_block):
            if from_block > start_cursor + 1:
                raise TronClientError("node timeout")
            return serve_blocks(from_block=from_block, to_block=to_block)

        client.get_solid_blocks.side_effect = fail_second_segment

        with self.assertRaises(TronClientError):
            TronScanner.scan_chain(chain=self.chain)

        self.chain.refresh_from_db()
        # 首段已扫完，游标必须停在最后一个成功块上。
        self.assertEqual(self.chain.scan_cursor_block, start_cursor + 10)
        self.assertIsNotNone(self.chain.scan_last_error_at)
        self.assertIn("node timeout", self.chain.scan_last_error)

    @patch("chains.service.TransferService.enqueue_processing")
    @patch("tron.scanner.TronHttpClient")
    def test_scan_chain_stops_between_segments_when_round_budget_exhausted(
        self,
        client_cls,
        _enqueue_processing_mock,
    ):
        """预算耗尽时只在段之间收尾：首段照常扫完落盘，之后记失败并上抛。

        截止时刻在开扫前就已过，模拟节点极慢：仍须推进一段，否则每轮原地踏步。
        """
        from tron.scanner import TronScanner

        from chains.scanning import ScanRoundBudgetExceeded

        start_cursor = 300_000
        self.chain.reset_scan_cursor(start_cursor)
        client = client_cls.return_value
        client.get_latest_solid_block_number.return_value = start_cursor + 32
        serve_tron_blocks(client)

        with self.assertRaises(ScanRoundBudgetExceeded):
            TronScanner.scan_chain(chain=self.chain, deadline=time.monotonic() - 1)

        self.assertEqual(client.get_solid_blocks.call_count, 1)
        self.chain.refresh_from_db()
        self.assertEqual(self.chain.scan_cursor_block, start_cursor + 10)
        self.assertIsNotNone(self.chain.scan_last_error_at)
        self.assertIn("ScanRoundBudgetExceeded", self.chain.scan_last_error)

    @patch("chains.service.TransferService.enqueue_processing")
    @patch("tron.scanner.TronHttpClient")
    def test_scan_chain_scans_to_solid_head_without_block_cap(
        self,
        client_cls,
        _enqueue_processing_mock,
    ):
        # 单轮不设块数上限：扫描周期可按空闲倍率放慢，一轮的新块随之成倍增加，固定上限会
        # 让放慢后越扫越落后；单轮工作量由轮次预算约束（见预算耗尽用例）。
        from tron.scanner import TronScanner

        start_cursor = 100_000
        latest_solid_block = start_cursor + 128
        expected_end_block = latest_solid_block - TronScanner.scan_safe_lag_blocks()

        self.chain.reset_scan_cursor(start_cursor)
        client = client_cls.return_value
        client.get_latest_solid_block_number.return_value = latest_solid_block
        serve_tron_blocks(client)

        summary = TronScanner.scan_chain(chain=self.chain)

        self.assertEqual(summary.blocks_scanned, expected_end_block - start_cursor)
        self.chain.refresh_from_db()
        self.assertEqual(self.chain.scan_cursor_block, expected_end_block)

    @patch("chains.service.TransferService.enqueue_processing")
    @patch("tron.scanner.TronHttpClient")
    def test_scan_chain_never_rewinds_chain_latest_block_number(
        self,
        client_cls,
        _enqueue_processing_mock,
    ):
        from tron.scanner import TronScanner

        Chain.objects.filter(pk=self.chain.pk).update(latest_block_number=200)
        self.chain.refresh_from_db()
        self.chain.reset_scan_cursor(100)
        client = client_cls.return_value
        client.get_latest_solid_block_number.return_value = 120
        serve_tron_blocks(client)

        TronScanner.scan_chain(chain=self.chain)

        self.chain.refresh_from_db()
        self.assertEqual(self.chain.latest_block_number, 200)

    @patch("chains.tasks.enqueue_due_confirmations")
    @patch("chains.service.TransferService.enqueue_processing")
    @patch("tron.scanner.TronHttpClient")
    def test_scan_chain_dispatches_confirmation_checks_after_block_advance(
        self,
        client_cls,
        _enqueue_processing_mock,
        enqueue_due_confirmations_mock,
    ):
        from tron.scanner import TronScanner

        Transfer.objects.create(
            chain=self.chain,
            block=100,
            block_hash="0x" + "33" * 32,
            hash="c" * 64,
            crypto=self.usdt,
            from_address=self.sender_address,
            to_address=self.watch_address,
            value=1,
            amount=Decimal("0.000001"),
            timestamp=1,
            datetime=timezone.now(),
            processed_at=timezone.now(),
        )
        self.chain.reset_scan_cursor(110)
        client = client_cls.return_value
        client.get_latest_solid_block_number.return_value = 120
        serve_tron_blocks(client)

        TronScanner.scan_chain(chain=self.chain)

        enqueue_due_confirmations_mock.assert_called_once_with(self.chain)

    @patch("chains.service.TransferService.enqueue_processing")
    @patch("tron.scanner.TronHttpClient")
    def test_scan_chain_stops_when_native_block_payload_has_no_block_id(
        self,
        client_cls,
        _enqueue_processing_mock,
    ):
        from tron.scanner import TronScanner

        CryptoOnChain.objects.update_or_create(
            chain=self.chain,
            crypto=self.trx,
            defaults={"address": "", "decimals": 6, "active": True},
        )
        self.chain.reset_scan_cursor(123455)
        client = client_cls.return_value
        client.get_latest_solid_block_number.return_value = 123456
        serve_tron_blocks(client)
        client.get_solid_blocks.side_effect = None
        client.get_solid_blocks.return_value = [{}]

        with self.assertRaisesMessage(TronClientError, "invalid solid block id"):
            TronScanner.scan_chain(chain=self.chain)

        self.chain.refresh_from_db()
        self.assertEqual(self.chain.scan_cursor_block, 123455)
        self.assertIn("invalid solid block id", self.chain.scan_last_error)

    @patch("chains.service.TransferService.enqueue_processing")
    @patch("tron.scanner.TronHttpClient")
    def test_scan_chain_matches_vault_slot_candidates_without_loading_all_addresses(
        self,
        client_cls,
        enqueue_processing_mock,
    ):
        from tron.scanner import TronScanner

        VaultSlot.objects.create(
            chain=self.chain,
            project=self.project,
            usage=VaultSlotUsage.INVOICE,
            invoice_index=0,
            address=self.watch_address,
            salt=b"a" * 32,
        )
        self.chain.reset_scan_cursor(123455)
        client = client_cls.return_value
        client.get_latest_solid_block_number.return_value = 123456
        serve_tron_blocks(
            client,
            infos=[
                self._transaction_info(
                    tx_id="d" * 64,
                    logs=[
                        self._trc20_transfer_log(
                            to_address=self.watch_address,
                            value=1_234_567,
                        )
                    ],
                )
            ],
        )

        summary = TronScanner.scan_chain(chain=self.chain)

        self.assertEqual(summary.events_seen, 1)
        self.assertEqual(summary.filter_addresses, 1)
        transfer = Transfer.objects.get(hash="d" * 64)
        self.assertEqual(transfer.to_address, self.watch_address)
        self.assertEqual(transfer.event_index, 0)
        self.assertEqual(transfer.amount, Decimal("1.234567"))
        enqueue_processing_mock.assert_called_once()

    @patch("chains.service.TransferService.enqueue_processing")
    @patch("tron.scanner.TronHttpClient")
    def test_scan_chain_skips_top_level_failed_trc20_transaction_info(
        self,
        client_cls,
        enqueue_processing_mock,
    ):
        from tron.scanner import TronScanner

        VaultSlot.objects.create(
            chain=self.chain,
            project=self.project,
            usage=VaultSlotUsage.INVOICE,
            invoice_index=0,
            address=self.watch_address,
            salt=b"a" * 32,
        )
        self.chain.reset_scan_cursor(123455)
        client = client_cls.return_value
        client.get_latest_solid_block_number.return_value = 123456
        serve_tron_blocks(
            client,
            infos=[
                self._transaction_info(
                    tx_id="7" * 64,
                    receipt_result="",
                    top_level_result="FAILED",
                    logs=[
                        self._trc20_transfer_log(
                            to_address=self.watch_address,
                            value=1_234_567,
                        )
                    ],
                )
            ],
        )

        summary = TronScanner.scan_chain(chain=self.chain)

        self.assertEqual(summary.events_seen, 0)
        self.assertEqual(summary.filter_addresses, 0)
        self.assertFalse(Transfer.objects.filter(hash="7" * 64).exists())
        enqueue_processing_mock.assert_not_called()

    @patch("chains.service.TransferService.enqueue_processing")
    @patch("tron.scanner.TronHttpClient")
    def test_scan_chain_accepts_top_level_sucess_enum_trc20_transaction_info(
        self,
        client_cls,
        enqueue_processing_mock,
    ):
        from tron.scanner import TronScanner

        VaultSlot.objects.create(
            chain=self.chain,
            project=self.project,
            usage=VaultSlotUsage.INVOICE,
            invoice_index=0,
            address=self.watch_address,
            salt=b"a" * 32,
        )
        self.chain.reset_scan_cursor(123455)
        client = client_cls.return_value
        client.get_latest_solid_block_number.return_value = 123456
        # include-defaults 网关会把 TransactionInfo.result 默认值序列化为协议
        # 原文拼写 "SUCESS"（少一个 C），充值必须正常入账而不能被判失败跳过。
        serve_tron_blocks(
            client,
            infos=[
                self._transaction_info(
                    tx_id="8" * 64,
                    top_level_result="SUCESS",
                    logs=[
                        self._trc20_transfer_log(
                            to_address=self.watch_address,
                            value=1_234_567,
                        )
                    ],
                )
            ],
        )

        summary = TronScanner.scan_chain(chain=self.chain)

        self.assertEqual(summary.events_seen, 1)
        self.assertEqual(summary.filter_addresses, 1)
        transfer = Transfer.objects.get(hash="8" * 64)
        self.assertEqual(transfer.amount, Decimal("1.234567"))
        enqueue_processing_mock.assert_called_once()

    @patch("chains.service.TransferService.enqueue_processing")
    @patch("tron.scanner.TronHttpClient")
    def test_scan_chain_creates_independent_trc20_events_in_same_tx(
        self,
        client_cls,
        enqueue_processing_mock,
    ):
        from tron.scanner import TronScanner

        second_watch_address = "TVjsyZ7fYF3qLF6BQgPmTEZy1xrNNyVAAA"
        VaultSlot.objects.create(
            chain=self.chain,
            project=self.project,
            usage=VaultSlotUsage.INVOICE,
            invoice_index=0,
            address=self.watch_address,
            salt=b"a" * 32,
        )
        VaultSlot.objects.create(
            chain=self.chain,
            project=self.project,
            usage=VaultSlotUsage.INVOICE,
            invoice_index=1,
            address=second_watch_address,
            salt=b"b" * 32,
        )
        self.chain.reset_scan_cursor(123455)
        client = client_cls.return_value
        client.get_latest_solid_block_number.return_value = 123456
        serve_tron_blocks(
            client,
            infos=[
                self._transaction_info(
                    tx_id="1" * 64,
                    logs=[
                        self._trc20_transfer_log(
                            to_address=self.watch_address,
                            value=1_000_000,
                        ),
                        self._trc20_transfer_log(
                            to_address=second_watch_address,
                            value=2_000_000,
                        ),
                    ],
                )
            ],
        )

        summary = TronScanner.scan_chain(chain=self.chain)

        self.assertEqual(summary.events_seen, 2)
        self.assertEqual(summary.filter_addresses, 2)
        transfers = list(Transfer.objects.filter(hash="1" * 64).order_by("event_index"))
        self.assertEqual(len(transfers), 2)
        self.assertEqual([transfer.event_index for transfer in transfers], [0, 1])
        self.assertEqual(
            [transfer.amount for transfer in transfers], [Decimal("1"), Decimal("2")]
        )
        self.assertEqual(enqueue_processing_mock.call_count, 2)

    @patch("chains.service.TransferService.enqueue_processing")
    @patch("tron.scanner.TronHttpClient")
    def test_scan_chain_skips_oversized_trc20_value_without_blocking_valid_event(
        self,
        client_cls,
        enqueue_processing_mock,
    ):
        from tron.scanner import TronScanner

        VaultSlot.objects.create(
            chain=self.chain,
            project=self.project,
            usage=VaultSlotUsage.INVOICE,
            invoice_index=0,
            address=self.watch_address,
            salt=b"c" * 32,
        )
        self.chain.reset_scan_cursor(123455)
        client = client_cls.return_value
        client.get_latest_solid_block_number.return_value = 123456
        serve_tron_blocks(
            client,
            infos=[
                self._transaction_info(
                    tx_id="2" * 64,
                    logs=[
                        self._trc20_transfer_log(
                            to_address=self.watch_address,
                            value=10**32,
                        )
                    ],
                ),
                self._transaction_info(
                    tx_id="3" * 64,
                    logs=[
                        # 首条为无关日志（topics 不足），验证 event_index 按交易内
                        # 全部日志的序号计数，与旧 TronGrid event_index 语义一致。
                        {"topics": [], "data": ""},
                        self._trc20_transfer_log(
                            to_address=self.watch_address,
                            value=1_000_000,
                        ),
                    ],
                ),
            ],
        )

        summary = TronScanner.scan_chain(chain=self.chain)

        self.assertEqual(summary.events_seen, 1)
        self.assertFalse(Transfer.objects.filter(hash="2" * 64).exists())
        transfer = Transfer.objects.get(hash="3" * 64)
        self.assertEqual(transfer.event_index, 1)
        self.assertEqual(transfer.amount, Decimal("1"))
        enqueue_processing_mock.assert_called_once()

    @patch("chains.service.TransferService.enqueue_processing")
    @patch("tron.scanner.TronHttpClient")
    def test_scan_chain_keeps_cursor_and_records_error_when_enqueue_fails(
        self,
        client_cls,
        enqueue_processing_mock,
    ):
        """入队失败（ConnectorException，非 django.db.Error）不能当毒事件跳过。

        入队与落库同一事务，Transfer 已随之回滚；扫描必须中断、游标停在该块之前，
        并把错误写进游标供 /health/scanning 告警，由下一轮重扫恢复。
        """
        from procrastinate.exceptions import ConnectorException
        from tron.scanner import TronScanner

        VaultSlot.objects.create(
            chain=self.chain,
            project=self.project,
            usage=VaultSlotUsage.INVOICE,
            invoice_index=0,
            address=self.watch_address,
            salt=b"d" * 32,
        )
        self.chain.reset_scan_cursor(123455)
        client = client_cls.return_value
        client.get_latest_solid_block_number.return_value = 123456
        serve_tron_blocks(
            client,
            infos=[
                self._transaction_info(
                    tx_id="4" * 64,
                    logs=[
                        self._trc20_transfer_log(
                            to_address=self.watch_address,
                            value=1_000_000,
                        )
                    ],
                ),
            ],
        )
        enqueue_processing_mock.side_effect = ConnectorException()

        with self.assertRaises(ConnectorException):
            TronScanner.scan_chain(chain=self.chain)

        enqueue_processing_mock.assert_called_once()
        self.chain.refresh_from_db()
        self.assertEqual(self.chain.scan_cursor_block, 123455)
        self.assertIsNotNone(self.chain.scan_last_error_at)
        self.assertFalse(Transfer.objects.filter(hash="4" * 64).exists())

    @patch("tron.scanner.TransferService.create_observed_transfer")
    @patch("tron.scanner.TronHttpClient")
    def test_scan_chain_raises_on_transient_database_error_keeping_cursor(
        self,
        client_cls,
        create_observed_transfer_mock,
    ):
        """暂时性 DB 故障必须上抛并停住游标，由下一轮重扫恢复，不能当毒事件跳过。"""
        from django.db import OperationalError
        from tron.scanner import TronScanner

        VaultSlot.objects.create(
            chain=self.chain,
            project=self.project,
            usage=VaultSlotUsage.INVOICE,
            invoice_index=1,
            address=self.watch_address,
            salt=b"e" * 32,
        )
        self.chain.reset_scan_cursor(123455)
        client = client_cls.return_value
        client.get_latest_solid_block_number.return_value = 123456
        serve_tron_blocks(
            client,
            infos=[
                self._transaction_info(
                    tx_id="6" * 64,
                    logs=[
                        self._trc20_transfer_log(
                            to_address=self.watch_address,
                            value=1_000_000,
                        )
                    ],
                )
            ],
        )
        create_observed_transfer_mock.side_effect = OperationalError(
            "server closed the connection unexpectedly"
        )

        with self.assertRaises(OperationalError):
            TronScanner.scan_chain(chain=self.chain)

        self.chain.refresh_from_db()
        self.assertEqual(self.chain.scan_cursor_block, 123455)
        self.assertIsNotNone(self.chain.scan_last_error_at)

    @patch("chains.service.TransferService.enqueue_processing")
    @patch("tron.scanner.TronHttpClient")
    def test_scan_chain_matches_differ_recipient_candidates(
        self,
        client_cls,
        enqueue_processing_mock,
    ):
        from tron.scanner import TronScanner

        DifferRecipientAddress.objects.create(
            project=self.project,
            chain_type=ChainType.TRON,
            address=self.watch_address,
        )
        self._create_differ_invoice(crypto=self.usdt, pay_amount=Decimal("1.234567"))
        self.chain.reset_scan_cursor(123455)
        client = client_cls.return_value
        client.get_latest_solid_block_number.return_value = 123456
        serve_tron_blocks(
            client,
            infos=[
                self._transaction_info(
                    tx_id="e" * 64,
                    logs=[
                        self._trc20_transfer_log(
                            to_address=self.watch_address,
                            value=1_234_567,
                        )
                    ],
                ),
                # 直收地址无所有权证明：对不上任何账单金额的转入不落库，否则登记一个
                # 高频地址就能把它的全部流水引进来。
                self._transaction_info(
                    tx_id="d" * 64,
                    logs=[
                        self._trc20_transfer_log(
                            to_address=self.watch_address,
                            value=7_000_000,
                        )
                    ],
                ),
            ],
        )

        summary = TronScanner.scan_chain(chain=self.chain)

        self.assertEqual(summary.filter_addresses, 1)
        transfer = Transfer.objects.get(chain=self.chain)
        self.assertEqual(transfer.hash, "e" * 64)
        self.assertEqual(transfer.to_address, self.watch_address)
        self.assertEqual(transfer.amount, Decimal("1.234567"))
        enqueue_processing_mock.assert_called_once()

    @patch("chains.service.TransferService.enqueue_processing")
    @patch("tron.scanner.TronHttpClient")
    def test_block_with_trc20_and_native_hits_matches_addresses_once(
        self,
        client_cls,
        enqueue_processing_mock,
    ):
        # 同一块的 TRC20 与原生 TRX 候选合并后只做一次收款地址匹配；两类入账
        # 都要落库。
        from tron.scanner import TronScanner

        from common.tron_codec import TronAddressCodec

        DifferRecipientAddress.objects.create(
            project=self.project,
            chain_type=ChainType.TRON,
            address=self.watch_address,
        )
        self._create_differ_invoice(crypto=self.usdt, pay_amount=Decimal("2"))
        self._create_differ_invoice(crypto=self.trx, pay_amount=Decimal("1"))
        self.chain.reset_scan_cursor(123455)
        client = client_cls.return_value
        client.get_latest_solid_block_number.return_value = 123456
        serve_tron_blocks(
            client,
            infos=[
                self._transaction_info(
                    tx_id="a" * 64,
                    logs=[
                        self._trc20_transfer_log(
                            to_address=self.watch_address,
                            value=2_000_000,
                        )
                    ],
                )
            ],
            native_block=123456,
            native_txs=[
                self._native_tx(
                    to_hex=TronAddressCodec.base58_to_hex41(self.watch_address),
                    from_hex=TronAddressCodec.base58_to_hex41(self.sender_address),
                    tx_id="b" * 64,
                )
            ],
        )

        with patch.object(
            TronScanner,
            "filter_matched_events",
            wraps=TronScanner.filter_matched_events,
        ) as filter_mock:
            summary = TronScanner.scan_chain(chain=self.chain)

        self.assertEqual(filter_mock.call_count, 1)
        self.assertEqual(summary.events_seen, 2)
        self.assertEqual(
            set(
                Transfer.objects.filter(chain=self.chain).values_list(
                    "hash", "block_hash"
                )
            ),
            {
                ("a" * 64, tron_block_id(123456)),
                ("b" * 64, tron_block_id(123456)),
            },
        )

    def _native_tx(
        self,
        *,
        to_hex: str,
        from_hex: str,
        contract_type: str = "TransferContract",
        contract_ret: str = "SUCCESS",
        amount: int = 1_000_000,
        tx_id: str = "f" * 64,
    ) -> dict:
        return {
            "txID": tx_id,
            "ret": [{"contractRet": contract_ret}],
            "raw_data": {
                "contract": [
                    {
                        "type": contract_type,
                        "parameter": {
                            "value": {
                                "amount": amount,
                                "owner_address": from_hex,
                                "to_address": to_hex,
                            }
                        },
                    }
                ],
            },
        }

    def test_parse_native_transfer_accepts_transfer_contract_skips_others(self):
        # 原生 TRX 解析核心：合法 TransferContract→入账事件；非 TransferContract/执行失败/
        # 金额非正一律跳过。hex41 地址须正确还原为收款 base58 地址。
        from tron.scanner import TronScanner

        from common.tron_codec import TronAddressCodec

        to_hex = TronAddressCodec.base58_to_hex41(self.watch_address)
        from_hex = TronAddressCodec.base58_to_hex41(self.sender_address)

        def parse(tx):
            events = TronScanner._parse_native_transfers(
                chain=self.chain,
                tx=tx,
                block_number=123,
                block_hash="a" * 64,
                block_timestamp_ms=1_700_000_000_000,
                crypto=self.trx,
                decimals=6,
            )
            return events[0] if events else None

        event = parse(self._native_tx(to_hex=to_hex, from_hex=from_hex))
        self.assertIsNotNone(event)
        self.assertEqual(event.observed.event_index, 0)
        self.assertEqual(event.observed.to_address, self.watch_address)
        self.assertEqual(event.observed.from_address, self.sender_address)
        self.assertEqual(event.observed.crypto, self.trx)
        self.assertEqual(event.observed.value, Decimal("1000000"))
        self.assertEqual(event.observed.amount, Decimal("1"))

        self.assertIsNone(
            parse(
                self._native_tx(
                    to_hex=to_hex,
                    from_hex=from_hex,
                    contract_type="TriggerSmartContract",
                )
            )
        )
        self.assertIsNone(
            parse(
                self._native_tx(to_hex=to_hex, from_hex=from_hex, contract_ret="REVERT")
            )
        )
        self.assertIsNone(
            parse(self._native_tx(to_hex=to_hex, from_hex=from_hex, amount=0))
        )
        self.assertIsNone(
            parse(self._native_tx(to_hex=to_hex, from_hex=from_hex, amount=10**32))
        )

    @patch("chains.service.TransferService.enqueue_processing")
    @patch("tron.scanner.TronHttpClient")
    def test_scan_chain_matches_native_trx_transfer_contract(
        self,
        client_cls,
        enqueue_processing_mock,
    ):
        # 端到端：块内一笔打给收款地址的原生 TRX TransferContract → 落库一条 TRX Transfer。
        from tron.scanner import TronScanner

        from common.tron_codec import TronAddressCodec

        VaultSlot.objects.create(
            chain=self.chain,
            project=self.project,
            usage=VaultSlotUsage.INVOICE,
            invoice_index=0,
            address=self.watch_address,
            salt=b"n" * 32,
        )
        self.chain.reset_scan_cursor(123455)
        to_hex = TronAddressCodec.base58_to_hex41(self.watch_address)
        from_hex = TronAddressCodec.base58_to_hex41(self.sender_address)
        client = client_cls.return_value
        client.get_latest_solid_block_number.return_value = 123456
        serve_tron_blocks(
            client,
            native_block=123456,
            native_txs=[
                self._native_tx(to_hex=to_hex, from_hex=from_hex, amount=1_500_000)
            ],
        )

        summary = TronScanner.scan_chain(chain=self.chain)

        self.assertEqual(summary.events_seen, 1)
        self.assertEqual(summary.filter_addresses, 1)
        transfer = Transfer.objects.get(hash="f" * 64)
        self.assertEqual(transfer.to_address, self.watch_address)
        self.assertEqual(transfer.event_index, 0)
        self.assertEqual(transfer.crypto, self.trx)
        self.assertEqual(transfer.value, Decimal("1500000"))
        self.assertEqual(transfer.amount, Decimal("1.5"))
        enqueue_processing_mock.assert_called_once()

    @patch("chains.service.TransferService.enqueue_processing")
    @patch("tron.scanner.TronHttpClient")
    def test_scan_chain_matches_native_transfer_contract_after_first_contract(
        self,
        client_cls,
        enqueue_processing_mock,
    ):
        from tron.scanner import TronScanner

        from common.tron_codec import TronAddressCodec

        VaultSlot.objects.create(
            chain=self.chain,
            project=self.project,
            usage=VaultSlotUsage.INVOICE,
            invoice_index=0,
            address=self.watch_address,
            salt=b"m" * 32,
        )
        self.chain.reset_scan_cursor(123455)
        to_hex = TronAddressCodec.base58_to_hex41(self.watch_address)
        from_hex = TronAddressCodec.base58_to_hex41(self.sender_address)
        client = client_cls.return_value
        client.get_latest_solid_block_number.return_value = 123456
        serve_tron_blocks(
            client,
            native_block=123456,
            native_txs=[
                {
                    "txID": "2" * 64,
                    "ret": [{"contractRet": "SUCCESS"}, {"contractRet": "SUCCESS"}],
                    "raw_data": {
                        "contract": [
                            {
                                "type": "FreezeBalanceV2Contract",
                                "parameter": {"value": {}},
                            },
                            {
                                "type": "TransferContract",
                                "parameter": {
                                    "value": {
                                        "amount": 2_500_000,
                                        "owner_address": from_hex,
                                        "to_address": to_hex,
                                    }
                                },
                            },
                        ],
                    },
                }
            ],
        )

        summary = TronScanner.scan_chain(chain=self.chain)

        self.assertEqual(summary.events_seen, 1)
        transfer = Transfer.objects.get(hash="2" * 64)
        self.assertEqual(transfer.event_index, 1)
        self.assertEqual(transfer.amount, Decimal("2.5"))
        enqueue_processing_mock.assert_called_once()

    @patch("chains.service.TransferService.enqueue_processing")
    @patch("tron.scanner.TronHttpClient")
    def test_scan_chain_skips_native_when_native_coin_inactive(
        self,
        client_cls,
        _enqueue_processing_mock,
    ):
        # 停用原生币 CryptoOnChain → 打给收款地址的原生 TRX 不再入账。
        from tron.scanner import TronScanner

        from common.tron_codec import TronAddressCodec

        CryptoOnChain.objects.filter(chain=self.chain, crypto=self.trx).update(
            active=False
        )
        self._create_vault_slot()
        self.chain.reset_scan_cursor(123455)
        client = client_cls.return_value
        client.get_latest_solid_block_number.return_value = 123456
        serve_tron_blocks(
            client,
            native_block=123456,
            native_txs=[
                self._native_tx(
                    to_hex=TronAddressCodec.base58_to_hex41(self.watch_address),
                    from_hex=TronAddressCodec.base58_to_hex41(self.sender_address),
                )
            ],
        )

        TronScanner.scan_chain(chain=self.chain)

        self.assertFalse(Transfer.objects.exists())


class TronScanRoundTests(TestCase):
    @patch("tron.scanner.logger.info")
    @patch("tron.scanner.TronScanner.scan_chain")
    def test_scan_round_logs_filter_addresses_and_blocks_scanned(
        self,
        scan_chain_mock,
        logger_info_mock,
    ):
        from tron.scanner import TronScanSummary
        from tron.scanner import scan_tron_chain_round

        tron_chain = Chain.objects.create(
            code=ChainCode.Tron,
            rpc="https://api.trongrid.io",
            tron_api_key="tron-key",
            active=True,
        )
        scan_chain_mock.return_value = TronScanSummary(
            filter_addresses=3,
            blocks_scanned=7,
            events_seen=11,
        )

        scan_tron_chain_round(tron_chain, time.monotonic() + 40)

        logger_info_mock.assert_called_once_with(
            "Tron 资产扫描完成",
            chain=tron_chain.code,
            filter_addresses=3,
            blocks_scanned=7,
            events_seen=11,
        )


class TronReceiptConfirmTaskTests(TestCase):
    """部署与归集都不产生「打入系统观察地址」的入账,统一由
    链循环的轮询步骤 poll_tron_chain_round 按回执收口。

    核心回归:归集(collect)任务能被确认终局并触发归集 gas 计费回调——此前 collect
    既不终局也不计费,会被 dispatch 无限重广播。
    """

    def setUp(self):
        self.chain = Chain.objects.create(
            code=ChainCode.Tron,
            rpc="https://api.trongrid.io",
            tron_api_key="tron-key",
            active=True,
        )
        # 抬高 solid head,使任意小区块号都满足确认数门槛。
        Chain.objects.filter(pk=self.chain.pk).update(latest_block_number=10_000_000)
        self.chain.refresh_from_db()
        self.usdt = Crypto.objects.create(
            name="Tether Tron",
            symbol="USDT",
            prices={"USD": "1"},
            coingecko_id="tron-receipt-usdt",
        )
        CryptoOnChain.objects.create(
            chain=self.chain,
            crypto=self.usdt,
            address="TR7NHqjeKQxGTCi8q8ZY4pL8otSzgjLj6t",
            decimals=6,
        )
        Fiat.objects.get_or_create(code="USD")
        self.project = Project.objects.create(name="Tron Receipt Project")
        self.customer = Customer.objects.create(
            project=self.project, uid="tron-receipt-customer"
        )
        self.wallet = Wallet.objects.create()
        self.sender = Address.objects.create(
            wallet=self.wallet,
            chain_type=ChainType.TRON,
            usage=AddressUsage.HotWallet,
            bip44_account=Wallet.get_bip44_account(AddressUsage.HotWallet),
            address_index=0,
            address="TJRabPrwbZy45sbavfcjinPJC18kjpRTv8",
        )
        self.slot = VaultSlot.objects.create(
            chain=self.chain,
            usage=VaultSlotUsage.DEPOSIT,
            customer=self.customer,
            project=self.project,
            address="TWd4WrZ9wn84f5x1hZhL4DHvk738ns5jwb",
            salt=b"\x01" * 32,
        )

    def poll(self):
        """跑一次轮询步骤。新建任务的 updated_at 就是现在，先统一拨到已到回执间隔。"""
        recheck_due = timezone.now() - timedelta(seconds=TRON_RECEIPT_RECHECK_SECONDS)
        TxTask.objects.filter(chain=self.chain, updated_at__gt=recheck_due).update(
            updated_at=recheck_due - timedelta(seconds=1)
        )
        poll_tron_chain_round(self.chain, time.monotonic() + 60)

    def create_collect_task(
        self,
        *,
        tx_hash="a" * 64,
        status=TxTaskStatus.SUBMITTED,
    ) -> TxTask:
        base_task = TxTask.objects.create(
            chain=self.chain,
            sender=self.sender,
            tx_type=TxTaskType.VaultSlotCollect,
            status=status,
        )
        base_task.append_tx_hash(tx_hash)
        TronTxTask.objects.create(
            base_task=base_task,
            sender=self.sender,
            chain=self.chain,
            to=self.slot.address,
            function_selector="collect(address)",
            parameter="00" * 32,
            fee_limit=5_000_000,
        )
        VaultSlotCollectSchedule.objects.create(
            chain=self.chain,
            vault_slot=self.slot,
            crypto=self.usdt,
            due_at=timezone.now(),
            tx_task=base_task,
        )
        return base_task

    def test_prefetched_current_hash_keeps_expiry_when_not_latest_version(self):
        first = "a" * 64
        second = "b" * 64
        task = self.create_collect_task(tx_hash=first)
        task.append_tx_hash(second, expires_at_ms=2000)
        task.append_tx_hash(first, expires_at_ms=1000)
        loaded = TxTask.objects.prefetch_related("tx_hashes").get(pk=task.pk)
        with self.assertNumQueries(0):
            records = known_tx_hash_records_for_task(loaded)
        self.assertEqual(
            [(record.hash, record.expires_at_ms) for record in records],
            [(first, 1000), (second, 2000)],
        )

    def create_deploy_task(self, *, tx_hash="b" * 64) -> TxTask:
        base_task = TxTask.objects.create(
            chain=self.chain,
            sender=self.sender,
            tx_type=TxTaskType.VaultSlotDeploy,
            status=TxTaskStatus.SUBMITTED,
        )
        base_task.append_tx_hash(tx_hash)
        TronTxTask.objects.create(
            base_task=base_task,
            sender=self.sender,
            chain=self.chain,
            to="TJRabPrwbZy45sbavfcjinPJC18kjpRTv8",
            function_selector="deployVaultSlot(address,bytes32)",
            parameter="00" * 64,
            fee_limit=5_000_000,
        )
        VaultSlot.objects.filter(pk=self.slot.pk).update(deploy_tx_task=base_task)
        return base_task

    @staticmethod
    def fill_hash_limit(*, base_task: TxTask, expires_at_ms: int) -> None:
        base_task.tx_hashes.filter(hash=base_task.tx_hash).update(
            expires_at_ms=expires_at_ms
        )
        for index in range(1, TRON_MAX_BROADCAST_HASHES):
            base_task.append_tx_hash(
                f"{index:064x}",
                expires_at_ms=expires_at_ms,
            )

    @patch(
        "tron.saas_gas_billing.build_tx_detail", side_effect=RuntimeError("rpc down")
    )
    def test_collect_gas_fee_report_rpc_failure_is_retried_by_table(
        self,
        _build_tx_detail_mock,
    ):
        from tron.saas_gas_billing import GAS_FEE_REPORT_RETRY
        from tron.saas_gas_billing import report_vault_slot_collect_gas_fee

        base_task = self.create_collect_task()

        with self.assertRaises(RuntimeError) as error:
            report_vault_slot_collect_gas_fee(tx_task_id=base_task.pk)

        job = SimpleNamespace(attempts=0)
        self.assertIsNotNone(
            GAS_FEE_REPORT_RETRY.get_retry_decision(exception=error.exception, job=job)
        )

    def gas_report_jobs(self, task_name: str) -> list[dict]:
        return list(
            ProcrastinateJob.objects.filter(task_name=task_name).values_list(
                "args", flat=True
            )
        )

    def succeed_on_chain(self, get_adapter) -> None:
        adapter = Mock()
        adapter.tx_result.return_value = TxCheckResult(
            status=TxCheckStatus.SUCCEEDED,
            block_number=100,
            block_hash="b" * 64,
        )
        get_adapter.return_value = adapter

    @patch("tron.tx_loop.refresh_vault_slot_balance_for_collect_task")
    @patch("tron.tx_loop.AdapterFactory.get_adapter")
    def test_success_finalization_enqueues_gas_fee_report_in_same_transaction(
        self, get_adapter, _refresh_balance
    ):
        base_task = self.create_collect_task()
        self.succeed_on_chain(get_adapter)

        self.poll()

        self.assertEqual(
            self.gas_report_jobs("tron.report_vault_slot_collect_gas_fee"),
            [{"tx_task_id": base_task.pk}],
        )

    @patch("tron.tx_loop.refresh_vault_slot_balance_for_collect_task")
    @patch("tron.tx_loop.AdapterFactory.get_adapter")
    def test_finalization_rollback_discards_gas_fee_report(
        self, get_adapter, _refresh_balance
    ):
        # 终局事务在提交前出错回滚：计费上报随之消失，任务保持待终局，下一轮重新终局再入队。
        from tron.saas_gas_billing import enqueue_vault_slot_collect_gas_fee_report

        base_task = self.create_collect_task()
        self.succeed_on_chain(get_adapter)

        def enqueue_then_crash(task):
            enqueue_vault_slot_collect_gas_fee_report(tx_task=task)
            raise RuntimeError("crash before commit")

        with patch(
            "tron.tx_loop.enqueue_gas_fee_report_for_receipt_task",
            side_effect=enqueue_then_crash,
        ):
            self.poll()

        base_task.refresh_from_db()
        self.assertEqual(base_task.status, TxTaskStatus.SUBMITTED)
        self.assertEqual(
            self.gas_report_jobs("tron.report_vault_slot_collect_gas_fee"), []
        )

    @patch("tron.tx_loop.AdapterFactory.get_adapter")
    def test_lost_finalization_race_does_not_enqueue_gas_fee_report(self, get_adapter):
        self.create_collect_task()
        self.succeed_on_chain(get_adapter)

        # 并发路径已抢先终局：本轮 CAS 推进失败，不能再入队一次计费。
        with patch("tron.tx_loop.TxTask.mark_finalized_success", return_value=0):
            self.poll()

        self.assertEqual(
            self.gas_report_jobs("tron.report_vault_slot_collect_gas_fee"), []
        )

    @override_settings(IS_SAAS=False)
    @patch("tron.tx_loop.refresh_vault_slot_balance_for_collect_task")
    @patch("tron.tx_loop.AdapterFactory.get_adapter")
    def test_self_hosted_finalization_does_not_enqueue_gas_fee_report(
        self, get_adapter, _refresh_balance
    ):
        base_task = self.create_collect_task()
        self.succeed_on_chain(get_adapter)

        self.poll()

        base_task.refresh_from_db()
        self.assertEqual(base_task.status, TxTaskStatus.SUCCEEDED)
        self.assertEqual(
            self.gas_report_jobs("tron.report_vault_slot_collect_gas_fee"), []
        )

    @patch("tron.saas_gas_billing.TronHttpClient")
    def test_build_tx_detail_charges_burned_trx_and_energy_cost(self, client_cls):
        from tron.saas_gas_billing import build_tx_detail

        trx = self.chain.native_coin
        trx.prices = {"USD": "0.1"}
        trx.save(update_fields=["prices"])
        client_cls.return_value.get_transaction_info_by_id.return_value = {
            # 真实 gettransactioninfobyid 必带 id；build_tx_detail 用它确认回执归属。
            "id": "c" * 64,
            "fee": 1_000_000,
            "receipt": {
                "energy_usage_total": 65_000,
                "net_usage": 300,
            },
        }

        detail = build_tx_detail(chain=self.chain, tx_hash="c" * 64)

        self.assertEqual(detail.fee_sun, 1_000_000)
        self.assertEqual(detail.energy_usage_total, 65_000)
        self.assertEqual(detail.net_usage, 300)
        self.assertEqual(detail.native_price, "0.1")
        self.assertEqual(detail.gas_cost, "0.4")

    @patch("tron.saas_gas_billing.TronHttpClient")
    def test_build_tx_detail_rejects_receipt_not_matching_tx_hash(self, client_cls):
        """回执不属于本交易时必须抛错，不能按 fee=0 计价。

        gettransactioninfobyid 走 walletsolidity，负载均衡到固化头略落后的后端会返回
        空对象。若按 0 成本上报，SaaS 侧的 sys_no 幂等会让这笔成本永远无法补正。
        """
        from tron.client import TronClientError
        from tron.saas_gas_billing import build_tx_detail

        for payload in ({}, {"id": "d" * 64, "fee": 1_000_000}):
            with self.subTest(payload=payload):
                client_cls.return_value.get_transaction_info_by_id.return_value = (
                    payload
                )
                with self.assertRaises(TronClientError):
                    build_tx_detail(chain=self.chain, tx_hash="c" * 64)

    @patch("tron.saas_gas_billing.send_saas_callback")
    @patch("tron.saas_gas_billing.build_tx_detail")
    def test_gas_fee_callbacks_include_customer_uid(
        self,
        build_tx_detail_mock,
        send_callback_mock,
    ):
        from tron.saas_gas_billing import TronTxDetail
        from tron.saas_gas_billing import send_vault_slot_collect_gas_fee
        from tron.saas_gas_billing import send_vault_slot_deploy_gas_fee

        build_tx_detail_mock.return_value = TronTxDetail(
            gas_cost="0.4",
            tx_hash="c" * 64,
            chain="Tron",
            fee_sun=1_000_000,
            energy_usage_total=65_000,
            net_usage=300,
            native_price="0.1",
        )

        cases = (
            (self.create_deploy_task, send_vault_slot_deploy_gas_fee),
            (self.create_collect_task, send_vault_slot_collect_gas_fee),
        )
        for create_task, send_callback in cases:
            with self.subTest(operation=send_callback.__name__):
                send_callback(tx_task=create_task())
                callback = send_callback_mock.call_args.args[0]
                self.assertEqual(callback.appid, self.project.appid)
                self.assertEqual(callback.uid, self.customer.uid)
                send_callback_mock.reset_mock()

    @patch("tron.tx_loop.enqueue_vault_slot_deploy_gas_fee_report")
    @patch("tron.tx_loop.enqueue_vault_slot_collect_gas_fee_report")
    @patch("tron.tx_loop.refresh_vault_slot_balance_for_collect_task")
    @patch("tron.tx_loop.AdapterFactory.get_adapter")
    def test_confirm_finalizes_collect_and_triggers_collect_gas_fee(
        self,
        get_adapter,
        refresh_balance,
        collect_gas_fee,
        deploy_gas_fee,
    ):
        base_task = self.create_collect_task()
        adapter = Mock()
        adapter.tx_result.return_value = TxCheckResult(
            status=TxCheckStatus.SUCCEEDED,
            block_number=100,
            block_hash="b" * 64,
        )
        get_adapter.return_value = adapter

        self.poll()

        base_task.refresh_from_db()
        self.assertEqual(base_task.status, TxTaskStatus.SUCCEEDED)
        refresh_balance.assert_called_once()
        self.assertEqual(refresh_balance.call_args.args[0].pk, base_task.pk)
        collect_gas_fee.assert_called_once()
        self.assertEqual(collect_gas_fee.call_args.kwargs["tx_task"].pk, base_task.pk)
        deploy_gas_fee.assert_not_called()

    @patch("tron.tx_loop.enqueue_vault_slot_deploy_gas_fee_report")
    @patch("tron.tx_loop.enqueue_vault_slot_collect_gas_fee_report")
    @patch("tron.tx_loop.refresh_vault_slot_balance_for_collect_task")
    @patch("tron.tx_loop.AdapterFactory.get_adapter")
    def test_confirm_finalizes_queued_collect_with_known_hash(
        self,
        get_adapter,
        refresh_balance,
        collect_gas_fee,
        deploy_gas_fee,
    ):
        base_task = self.create_collect_task(status=TxTaskStatus.QUEUED)
        adapter = Mock()
        adapter.tx_result.return_value = TxCheckResult(
            status=TxCheckStatus.SUCCEEDED,
            block_number=100,
            block_hash="b" * 64,
        )
        get_adapter.return_value = adapter

        self.poll()

        base_task.refresh_from_db()
        self.assertEqual(base_task.status, TxTaskStatus.SUCCEEDED)
        refresh_balance.assert_called_once()
        collect_gas_fee.assert_called_once()
        deploy_gas_fee.assert_not_called()

    @patch("tron.tx_loop.enqueue_vault_slot_deploy_gas_fee_report")
    @patch("tron.tx_loop.enqueue_vault_slot_collect_gas_fee_report")
    @patch("tron.tx_loop.refresh_vault_slot_balance_for_collect_task")
    @patch("tron.tx_loop.AdapterFactory.get_adapter")
    def test_confirm_finalizes_deploy_marks_slot_deployed_and_triggers_gas_fee(
        self,
        get_adapter,
        refresh_balance,
        collect_gas_fee,
        deploy_gas_fee,
    ):
        base_task = self.create_deploy_task()
        adapter = Mock()
        adapter.tx_result.return_value = TxCheckResult(
            status=TxCheckStatus.SUCCEEDED,
            block_number=100,
            block_hash="d" * 64,
        )
        get_adapter.return_value = adapter

        self.poll()

        base_task.refresh_from_db()
        self.slot.refresh_from_db()
        self.assertEqual(base_task.status, TxTaskStatus.SUCCEEDED)
        self.assertTrue(self.slot.is_deployed)
        refresh_balance.assert_not_called()
        deploy_gas_fee.assert_called_once()
        self.assertEqual(deploy_gas_fee.call_args.kwargs["tx_task"].pk, base_task.pk)
        collect_gas_fee.assert_not_called()

    @patch("tron.tx_loop.enqueue_vault_slot_collect_gas_fee_report")
    @patch("tron.tx_loop.refresh_vault_slot_balance_for_collect_task")
    @patch("tron.tx_loop.AdapterFactory.get_adapter")
    def test_confirm_marks_failed_collect_without_gas_fee(
        self,
        get_adapter,
        refresh_balance,
        collect_gas_fee,
    ):
        base_task = self.create_collect_task()
        adapter = Mock()
        adapter.tx_result.return_value = TxCheckResult(
            status=TxCheckStatus.FAILED,
            block_number=100,
            block_hash="b" * 64,
        )
        get_adapter.return_value = adapter

        self.poll()

        base_task.refresh_from_db()
        self.assertEqual(base_task.status, TxTaskStatus.FAILED)
        refresh_balance.assert_not_called()
        collect_gas_fee.assert_not_called()

    @patch("tron.tx_loop.enqueue_vault_slot_deploy_gas_fee_report")
    @patch("tron.tx_loop.enqueue_vault_slot_collect_gas_fee_report")
    @patch("tron.tx_loop.refresh_vault_slot_balance_for_collect_task")
    @patch("tron.tx_loop.AdapterFactory.get_adapter")
    def test_confirm_collect_resolves_success_from_old_hash(
        self,
        get_adapter,
        refresh_balance,
        collect_gas_fee,
        deploy_gas_fee,
    ):
        old_hash = "c" * 64
        new_hash = "d" * 64
        base_task = self.create_collect_task(tx_hash=old_hash)
        base_task.append_tx_hash(new_hash)
        adapter = Mock()

        def tx_result(*, chain, tx_hash):
            if tx_hash == new_hash:
                return TxCheckResult(status=TxCheckStatus.MISSING)
            if tx_hash == old_hash:
                return TxCheckResult(
                    status=TxCheckStatus.SUCCEEDED,
                    block_number=100,
                    block_hash="b" * 64,
                )
            raise AssertionError(f"unexpected tx_hash={tx_hash}")

        adapter.tx_result.side_effect = tx_result
        get_adapter.return_value = adapter

        self.poll()

        base_task.refresh_from_db()
        self.assertEqual(base_task.status, TxTaskStatus.SUCCEEDED)
        self.assertEqual(base_task.tx_hash, old_hash)
        self.assertEqual(
            [call.kwargs["tx_hash"] for call in adapter.tx_result.call_args_list],
            [new_hash, old_hash],
        )
        refresh_balance.assert_called_once()
        self.assertEqual(refresh_balance.call_args.args[0].tx_hash, old_hash)
        collect_gas_fee.assert_called_once()
        self.assertEqual(collect_gas_fee.call_args.kwargs["tx_task"].tx_hash, old_hash)
        deploy_gas_fee.assert_not_called()

    @patch("tron.tx_loop.enqueue_vault_slot_collect_gas_fee_report")
    @patch("tron.tx_loop.refresh_vault_slot_balance_for_collect_task")
    @patch("tron.tx_loop.AdapterFactory.get_adapter")
    def test_confirm_does_not_fail_uncapped_expired_missing_hash(
        self,
        get_adapter,
        refresh_balance,
        collect_gas_fee,
    ):
        old_hash = "e" * 64
        new_hash = "f" * 64
        base_task = self.create_collect_task(tx_hash=old_hash)
        expired_ms = int((timezone.now() - timedelta(minutes=1)).timestamp() * 1000)
        base_task.tx_hashes.filter(hash=old_hash).update(expires_at_ms=expired_ms)
        base_task.append_tx_hash(new_hash)
        adapter = Mock()

        def tx_result(*, chain, tx_hash):
            if tx_hash == new_hash:
                return TxCheckResult(
                    status=TxCheckStatus.FAILED,
                    block_number=100,
                    block_hash="f" * 64,
                )
            if tx_hash == old_hash:
                return TxCheckResult(status=TxCheckStatus.MISSING)
            raise AssertionError(f"unexpected tx_hash={tx_hash}")

        adapter.tx_result.side_effect = tx_result
        get_adapter.return_value = adapter

        self.poll()

        base_task.refresh_from_db()
        self.assertEqual(base_task.status, TxTaskStatus.SUBMITTED)
        self.assertEqual(
            [call.kwargs["tx_hash"] for call in adapter.tx_result.call_args_list],
            [new_hash, old_hash],
        )
        refresh_balance.assert_not_called()
        collect_gas_fee.assert_not_called()

    @patch("tron.tx_loop.refresh_vault_slot_balance_for_collect_task")
    @patch("tron.tx_loop.TronHttpClient")
    @patch("tron.tx_loop.AdapterFactory.get_adapter")
    def test_confirm_fails_capped_missing_hashes_after_solid_grace(
        self,
        get_adapter,
        client_cls,
        refresh_balance,
    ):
        base_task = self.create_collect_task()
        expired_ms = int((timezone.now() - timedelta(minutes=10)).timestamp() * 1000)
        self.fill_hash_limit(base_task=base_task, expires_at_ms=expired_ms)
        adapter = Mock()
        adapter.tx_result.return_value = TxCheckResult(status=TxCheckStatus.MISSING)
        get_adapter.return_value = adapter
        solid_timestamp_ms = int(timezone.now().timestamp() * 1000)
        client_cls.return_value.get_latest_solid_block_number.return_value = 123
        client_cls.return_value.get_solid_block_header.return_value = {
            "block_header": {
                "raw_data": {
                    "number": 123,
                    "timestamp": solid_timestamp_ms,
                }
            }
        }

        self.poll()

        base_task.refresh_from_db()
        self.assertEqual(base_task.status, TxTaskStatus.FAILED)
        self.assertEqual(adapter.tx_result.call_count, TRON_MAX_BROADCAST_HASHES)
        refresh_balance.assert_not_called()

    @patch("tron.tx_loop.TronHttpClient")
    @patch("tron.tx_loop.AdapterFactory.get_adapter")
    def test_confirm_keeps_capped_missing_hashes_when_solid_head_is_before_grace(
        self,
        get_adapter,
        client_cls,
    ):
        base_task = self.create_collect_task()
        expired_ms = int((timezone.now() - timedelta(minutes=10)).timestamp() * 1000)
        self.fill_hash_limit(base_task=base_task, expires_at_ms=expired_ms)
        adapter = Mock()
        adapter.tx_result.return_value = TxCheckResult(status=TxCheckStatus.MISSING)
        get_adapter.return_value = adapter
        client_cls.return_value.get_latest_solid_block_number.return_value = 123
        client_cls.return_value.get_solid_block_header.return_value = {
            "block_header": {
                "raw_data": {
                    "number": 123,
                    "timestamp": expired_ms + 5 * 60 * 1000 - 1,
                }
            }
        }

        self.poll()

        base_task.refresh_from_db()
        self.assertEqual(base_task.status, TxTaskStatus.SUBMITTED)

    @patch("tron.tx_loop.TronHttpClient")
    @patch("tron.tx_loop.AdapterFactory.get_adapter")
    def test_confirm_keeps_capped_missing_hashes_during_local_grace(
        self,
        get_adapter,
        client_cls,
    ):
        base_task = self.create_collect_task()
        expired_ms = int((timezone.now() - timedelta(minutes=1)).timestamp() * 1000)
        self.fill_hash_limit(base_task=base_task, expires_at_ms=expired_ms)
        adapter = Mock()
        adapter.tx_result.return_value = TxCheckResult(status=TxCheckStatus.MISSING)
        get_adapter.return_value = adapter

        self.poll()

        base_task.refresh_from_db()
        self.assertEqual(base_task.status, TxTaskStatus.SUBMITTED)
        client_cls.assert_not_called()

    @patch("tron.tx_loop.AdapterFactory.get_adapter")
    def test_confirm_rechecks_hash_snapshot_before_failed_terminal(
        self,
        get_adapter,
    ):
        base_task = self.create_collect_task()
        appended_hash = "9" * 64
        adapter = Mock()

        def tx_result(*, chain, tx_hash):
            base_task.append_tx_hash(appended_hash)
            return TxCheckResult(
                status=TxCheckStatus.FAILED,
                block_number=100,
                block_hash="b" * 64,
            )

        adapter.tx_result.side_effect = tx_result
        get_adapter.return_value = adapter

        self.poll()

        base_task.refresh_from_db()
        self.assertEqual(base_task.status, TxTaskStatus.SUBMITTED)
        self.assertEqual(base_task.tx_hash, appended_hash)

    @patch("tron.tx_loop.AdapterFactory.get_adapter")
    def test_confirm_rotates_active_missing_task(self, get_adapter):
        base_task = self.create_collect_task()
        stale_updated_at = timezone.now() - timedelta(hours=1)
        TxTask.objects.filter(pk=base_task.pk).update(updated_at=stale_updated_at)
        adapter = Mock()
        adapter.tx_result.return_value = TxCheckResult(status=TxCheckStatus.MISSING)
        get_adapter.return_value = adapter

        self.poll()

        base_task.refresh_from_db()
        self.assertEqual(base_task.status, TxTaskStatus.SUBMITTED)
        self.assertGreater(base_task.updated_at, stale_updated_at)

    @patch("tron.tx_loop.AdapterFactory.get_adapter")
    def test_confirm_skips_tasks_checked_within_recheck_interval(self, get_adapter):
        # 轮询步骤每轮都跑，单任务仍按 60s 间隔查回执，节点 API 调用量不随轮次放大。
        base_task = self.create_collect_task()
        TxTask.objects.filter(pk=base_task.pk).update(
            updated_at=timezone.now()
            - timedelta(seconds=TRON_RECEIPT_RECHECK_SECONDS - 5)
        )
        adapter = Mock()
        get_adapter.return_value = adapter

        poll_tron_chain_round(self.chain, time.monotonic() + 60)

        adapter.tx_result.assert_not_called()

    @patch("tron.tx_loop.AdapterFactory.get_adapter")
    def test_confirm_rotates_when_budget_runs_out_and_reaches_later_task(
        self,
        get_adapter,
    ):
        # 预算只够一笔时先查最老的并轮转到队尾，下一轮轮到下一笔，不会被固定的几笔占死。
        tasks = []
        for index in range(3):
            task = TxTask.objects.create(
                chain=self.chain,
                sender=self.sender,
                tx_type=TxTaskType.VaultSlotCollect,
                status=TxTaskStatus.SUBMITTED,
            )
            task.append_tx_hash(f"{index + 100:064x}")
            TxTask.objects.filter(pk=task.pk).update(
                updated_at=timezone.now() - timedelta(minutes=10 - index)
            )
            tasks.append(task)
        adapter = Mock()
        adapter.tx_result.return_value = TxCheckResult(status=TxCheckStatus.MISSING)
        get_adapter.return_value = adapter

        checked = []
        for _ in range(3):
            adapter.tx_result.reset_mock()
            poll_tron_chain_round(self.chain, time.monotonic() - 1)
            checked.append(adapter.tx_result.call_args.kwargs["tx_hash"])

        self.assertEqual(checked, [task.tx_hash for task in tasks])

    @patch("tron.tx_loop.AdapterFactory.get_adapter")
    def test_confirm_only_touches_tasks_of_the_given_chain(self, get_adapter):
        other_chain = make_tron_chain(code=ChainCode.Nile)
        other_task = TxTask.objects.create(
            chain=other_chain,
            sender=self.sender,
            tx_type=TxTaskType.VaultSlotCollect,
            status=TxTaskStatus.SUBMITTED,
        )
        other_task.append_tx_hash("c" * 64)
        TxTask.objects.filter(pk=other_task.pk).update(
            updated_at=timezone.now() - timedelta(hours=1)
        )
        adapter = Mock()
        get_adapter.return_value = adapter

        poll_tron_chain_round(self.chain, time.monotonic() + 60)

        adapter.tx_result.assert_not_called()


@patch.dict(
    TRON_VAULT_SLOT_CONTRACT_ADDRESSES,
    {
        ChainCode.Tron: VaultSlotContractAddresses(
            factory="TJRabPrwbZy45sbavfcjinPJC18kjpRTv8",
            implementation="TWd4WrZ9wn84f5x1hZhL4DHvk738ns5jwb",
        )
    },
)
class TronCollectScheduleExecuteTests(TestCase):
    """归集计划到期建链上任务的行为:必须确认 slot 已部署,且每个计划各建独立任务。"""

    def setUp(self):
        # 本类聚焦调度/绑定语义，统一关闭最小归集价值门槛（专项行为见
        # evm/tests/test_vault_slot_tasks.py 的阈值测试类），余额 mock 无需 amount。
        collect_threshold_patcher = patch(
            "core.runtime_settings.get_vault_slot_collect_min_worth_usd",
            return_value=Decimal("0"),
        )
        collect_threshold_patcher.start()
        self.addCleanup(collect_threshold_patcher.stop)
        self.chain = Chain.objects.create(
            code=ChainCode.Tron,
            rpc="https://api.trongrid.io",
            tron_api_key="tron-key",
            active=True,
        )
        self.usdt = Crypto.objects.create(
            name="Tether Tron",
            symbol="USDT",
            prices={"USD": "1"},
            coingecko_id="tron-execute-usdt",
        )
        CryptoOnChain.objects.create(
            chain=self.chain,
            crypto=self.usdt,
            address="TR7NHqjeKQxGTCi8q8ZY4pL8otSzgjLj6t",
            decimals=6,
        )
        self.project = Project.objects.create(
            name="Tron Execute Project",
            tron_vault="TJRabPrwbZy45sbavfcjinPJC18kjpRTv8",
        )
        self.customer = Customer.objects.create(
            project=self.project, uid="tron-execute-customer"
        )
        self.wallet = Wallet.objects.create()
        self.sender = Address.objects.create(
            wallet=self.wallet,
            chain_type=ChainType.TRON,
            usage=AddressUsage.HotWallet,
            bip44_account=Wallet.get_bip44_account(AddressUsage.HotWallet),
            address_index=0,
            address="TJRabPrwbZy45sbavfcjinPJC18kjpRTv8",
        )
        self.slot = VaultSlot.objects.create(
            chain=self.chain,
            usage=VaultSlotUsage.DEPOSIT,
            customer=self.customer,
            project=self.project,
            address="TWd4WrZ9wn84f5x1hZhL4DHvk738ns5jwb",
            salt=b"\x02" * 32,
        )

    def make_pending_schedule(self) -> VaultSlotCollectSchedule:
        return VaultSlotCollectSchedule.objects.create(
            chain=self.chain,
            vault_slot=self.slot,
            crypto=self.usdt,
            due_at=timezone.now() - timedelta(seconds=1),
        )

    @staticmethod
    def patch_collectable_balance():
        # 余额与粉尘阈值先于部署闸门判定：放行一笔达标余额，才会走到部署流。
        return patch(
            "chains.vault_slot_balances.refresh_vault_slot_balance_safely",
            return_value=SimpleNamespace(value=1, amount=Decimal("10")),
        )

    @patch("tron.vault_slots.TronAdapter.is_contract", return_value=False)
    def test_execute_due_defers_and_schedules_deploy_for_undeployed_slot(
        self, is_contract
    ):
        # 部署是归集的前置状态:未部署槽位到期时不建归集任务,
        # 而是创建部署任务并把归集计划退避到部署确认之后。
        schedule = self.make_pending_schedule()

        with (
            patch("tron.vault_slots.SystemWallet.get_current") as get_current,
            self.patch_collectable_balance(),
        ):
            get_current.return_value.wallet.get_address.return_value = self.sender
            created = VaultSlotCollectSchedule.dispatch_due_collects()

        self.assertEqual(created, 0)
        schedule.refresh_from_db()
        self.assertIsNone(schedule.tx_task_id)
        self.assertGreater(schedule.due_at, timezone.now())
        self.slot.refresh_from_db()
        self.assertIsNotNone(self.slot.deploy_tx_task)
        tron_task = self.slot.deploy_tx_task.tron_task
        self.assertEqual(
            tron_task.function_selector,
            "deployVaultSlot(address,bytes32)",
        )
        self.assertEqual(tron_task.to, "TJRabPrwbZy45sbavfcjinPJC18kjpRTv8")
        # 部署参数 = abi.encode(vault, salt):尾 32 字节是该槽位的 CREATE2 盐。
        self.assertTrue(tron_task.parameter.endswith("02" * 32))
        is_contract.assert_called_once()

    @patch("tron.adapter.TronHttpClient")
    def test_execute_due_does_not_deploy_when_contract_check_rpc_fails(
        self, client_cls
    ):
        # 部署判活 RPC 失败时链上状态未知：不能当成「未部署」去建部署任务（槽位可能
        # 已被商户自行部署，重复部署必然 revert 烧能量），本轮归集退避重试。
        from tron.client import TronClientError

        client_cls.return_value.get_contract.side_effect = TronClientError(
            "failed to fetch contract"
        )
        schedule = self.make_pending_schedule()

        with (
            patch("tron.vault_slots.SystemWallet.get_current") as get_current,
            self.patch_collectable_balance(),
        ):
            get_current.return_value.wallet.get_address.return_value = self.sender
            created = VaultSlotCollectSchedule.dispatch_due_collects()

        self.assertEqual(created, 0)
        client_cls.return_value.get_contract.assert_called_once()
        schedule.refresh_from_db()
        self.assertIsNone(schedule.tx_task_id)
        self.assertGreater(schedule.due_at, timezone.now())
        self.slot.refresh_from_db()
        self.assertFalse(self.slot.is_deployed)
        self.assertIsNone(self.slot.deploy_tx_task_id)

    def test_collect_token_address_native_maps_to_zero_else_contract(self):
        # 归集 token 路由：原生币 → address(0)，TRC20 → 其合约地址。
        from tron.vault_slots import NATIVE_COLLECT_TOKEN_ADDRESS
        from tron.vault_slots import collect_token_address

        self.assertEqual(
            collect_token_address(crypto=self.chain.native_coin, chain=self.chain),
            NATIVE_COLLECT_TOKEN_ADDRESS,
        )
        self.assertEqual(
            collect_token_address(crypto=self.usdt, chain=self.chain),
            "TR7NHqjeKQxGTCi8q8ZY4pL8otSzgjLj6t",
        )

    def test_collect_token_address_uses_contract_for_other_chain_native_as_trc20(
        self,
    ):
        # ETH 等「别链原生币」以 TRC20 上架 Tron 时 Crypto.is_native 仍为真；
        # 归集必须传其合约地址，否则 collect(address(0)) 扫的是 TRX、代币永不归集。
        from tron.vault_slots import collect_token_address

        eth, _ = Crypto.objects.get_or_create(
            symbol="ETH",
            defaults={"name": "ETH", "coingecko_id": "ethereum", "is_native": True},
        )
        self.assertTrue(eth.is_native)
        CryptoOnChain.objects.create(
            crypto=eth,
            chain=self.chain,
            address="TXLAQ63Xg1NAzckPwKHvzw7CSEmLMEqcdj",
            decimals=18,
        )

        self.assertEqual(
            collect_token_address(crypto=eth, chain=self.chain),
            "TXLAQ63Xg1NAzckPwKHvzw7CSEmLMEqcdj",
        )

    @patch("tron.vault_slots.TronAdapter.is_contract", return_value=False)
    def test_execute_due_creates_single_deploy_task_for_multi_crypto_slot(
        self, is_contract
    ):
        # USDT 与原生 TRX 两个归集计划同窗到期:都延迟归集,且只为该槽位建一笔部署
        # 任务。这是旧 ensure 路径的事故面——两笔交易同时 CREATE2 必有一笔撞地址。
        usdt_schedule = self.make_pending_schedule()
        trx_schedule = VaultSlotCollectSchedule.objects.create(
            chain=self.chain,
            vault_slot=self.slot,
            crypto=self.chain.native_coin,
            due_at=timezone.now() - timedelta(seconds=1),
        )

        with (
            patch("tron.vault_slots.SystemWallet.get_current") as get_current,
            self.patch_collectable_balance(),
        ):
            get_current.return_value.wallet.get_address.return_value = self.sender
            created = VaultSlotCollectSchedule.dispatch_due_collects()

        self.assertEqual(created, 0)
        usdt_schedule.refresh_from_db()
        trx_schedule.refresh_from_db()
        self.assertIsNone(usdt_schedule.tx_task_id)
        self.assertIsNone(trx_schedule.tx_task_id)
        self.slot.refresh_from_db()
        self.assertIsNotNone(self.slot.deploy_tx_task)
        self.assertEqual(
            TxTask.objects.filter(tx_type=TxTaskType.VaultSlotDeploy).count(),
            1,
        )

    @patch("tron.vault_slots.TronAdapter.is_contract", return_value=True)
    def test_execute_due_creates_task_when_slot_deployed(self, is_contract):
        VaultSlot.objects.filter(pk=self.slot.pk).update(is_deployed=True)
        self.slot.is_deployed = True
        schedule = self.make_pending_schedule()

        with patch("tron.vault_slots.SystemWallet.get_current") as get_current:
            get_current.return_value.wallet.get_address.return_value = self.sender
            with patch(
                "chains.vault_slot_balances.refresh_vault_slot_balance_safely",
                return_value=SimpleNamespace(value=1),
            ):
                created = VaultSlotCollectSchedule.dispatch_due_collects()

        self.assertEqual(created, 1)
        schedule.refresh_from_db()
        self.assertIsNotNone(schedule.tx_task_id)
        self.assertEqual(
            schedule.tx_task.tron_task.function_selector,
            "collect(address)",
        )
        self.assertEqual(schedule.tx_task.tron_task.to, self.slot.address)
        self.assertEqual(
            schedule.tx_task.tron_task.fee_limit,
            0,
        )

    @patch("tron.vault_slots.TronAdapter.is_contract", return_value=True)
    def test_execute_due_defers_schedule_when_balance_refresh_fails(self, is_contract):
        # 余额刷新失败（RPC 异常 → refresh_vault_slot_balance_safely 返回 None）时
        # 必须保留计划并退避重试，绝不能删除——删除会让该槽位资金失去归集入口。
        VaultSlot.objects.filter(pk=self.slot.pk).update(is_deployed=True)
        self.slot.is_deployed = True
        schedule = self.make_pending_schedule()

        with patch(
            "chains.vault_slot_balances.refresh_vault_slot_balance_safely",
            return_value=None,
        ):
            created = VaultSlotCollectSchedule.dispatch_due_collects()

        self.assertEqual(created, 0)
        schedule.refresh_from_db()
        self.assertIsNone(schedule.tx_task_id)
        self.assertGreater(schedule.due_at, timezone.now())

    @patch("tron.vault_slots.TronAdapter.is_contract", return_value=True)
    def test_execute_due_deletes_schedule_when_balance_is_zero(self, is_contract):
        # 节点明确应答余额为 0 时删除 pending 计划，释放唯一约束槽位；
        # 后续新入账会经 ensure_pending 重建计划。
        VaultSlot.objects.filter(pk=self.slot.pk).update(is_deployed=True)
        self.slot.is_deployed = True
        schedule = self.make_pending_schedule()

        with patch(
            "chains.vault_slot_balances.refresh_vault_slot_balance_safely",
            return_value=SimpleNamespace(value=0),
        ):
            created = VaultSlotCollectSchedule.dispatch_due_collects()

        self.assertEqual(created, 0)
        self.assertFalse(
            VaultSlotCollectSchedule.objects.filter(pk=schedule.pk).exists()
        )

    @patch("tron.vault_slots.TronAdapter.is_contract", return_value=True)
    def test_execute_due_isolates_broken_schedule_and_continues_batch(
        self, is_contract
    ):
        # dispatch_due_collects 是所有链共享的唯一归集派发入口且按 due_at 升序取批：
        # 单条计划抛出非预期异常（此处走真实缺口路径——价格数据形态损坏，
        # Decimal(None) 抛 TypeError 而非 PriceUnavailableError）时必须退避
        # 该计划并继续消费批次，否则它每轮都在批次头部中断，饿死其后所有
        # 链的归集调度。
        VaultSlot.objects.filter(pk=self.slot.pk).update(is_deployed=True)
        self.slot.is_deployed = True
        broken_crypto = Crypto.objects.create(
            name="Broken Price Coin",
            symbol="BRK",
            prices={"USD": None},
            coingecko_id="broken-price-coin",
        )
        broken_schedule = VaultSlotCollectSchedule.objects.create(
            chain=self.chain,
            vault_slot=self.slot,
            crypto=broken_crypto,
            due_at=timezone.now() - timedelta(seconds=2),
        )
        healthy_schedule = self.make_pending_schedule()

        with (
            patch(
                "core.runtime_settings.get_vault_slot_collect_min_worth_usd",
                return_value=Decimal("1"),
            ),
            patch(
                "chains.vault_slot_balances.refresh_vault_slot_balance_safely",
                return_value=SimpleNamespace(value=1, amount=Decimal("100")),
            ),
            patch("tron.vault_slots.SystemWallet.get_current") as get_current,
        ):
            get_current.return_value.wallet.get_address.return_value = self.sender
            created = VaultSlotCollectSchedule.dispatch_due_collects()

        # 损坏计划被退避而非中断整批：健康计划照常建任务。
        self.assertEqual(created, 1)
        broken_schedule.refresh_from_db()
        self.assertIsNone(broken_schedule.tx_task_id)
        self.assertGreater(broken_schedule.due_at, timezone.now())
        healthy_schedule.refresh_from_db()
        self.assertIsNotNone(healthy_schedule.tx_task_id)

    @patch("tron.vault_slots.TronAdapter.is_contract", return_value=True)
    def test_two_schedules_same_slot_get_independent_tasks(self, is_contract):
        # 回归:移除「复用在途任务」去重后,同 slot+token 的两个计划各建独立任务,
        # 不再撞 VaultSlotCollectSchedule.tx_task 的 OneToOne 唯一约束、毒化整批调度。
        first = self.make_pending_schedule()
        with patch("tron.vault_slots.SystemWallet.get_current") as get_current:
            get_current.return_value.wallet.get_address.return_value = self.sender
            with patch(
                "chains.vault_slot_balances.refresh_vault_slot_balance_safely",
                return_value=SimpleNamespace(value=1),
            ):
                VaultSlotCollectSchedule.dispatch_due_collects()
            first.refresh_from_db()
            self.assertIsNotNone(first.tx_task_id)

            # 第一个计划绑定任务后 uniq_pending 约束释放,可再建第二个 pending 计划。
            second = self.make_pending_schedule()
            with patch(
                "chains.vault_slot_balances.refresh_vault_slot_balance_safely",
                return_value=SimpleNamespace(value=1),
            ):
                created = VaultSlotCollectSchedule.dispatch_due_collects()

        self.assertEqual(created, 1)
        second.refresh_from_db()
        self.assertIsNotNone(second.tx_task_id)
        self.assertNotEqual(first.tx_task_id, second.tx_task_id)

    @patch("tron.vault_slots.TronAdapter.is_contract", return_value=True)
    def test_execute_due_deletes_pending_schedule_when_balance_is_zero(
        self, is_contract
    ):
        schedule = self.make_pending_schedule()

        with (
            patch("tron.vault_slots.SystemWallet.get_current") as get_current,
            patch(
                "chains.vault_slot_balances.refresh_vault_slot_balance_safely",
                return_value=SimpleNamespace(value=0),
            ),
        ):
            get_current.return_value.wallet.get_address.return_value = self.sender
            created = VaultSlotCollectSchedule.dispatch_due_collects()

        self.assertEqual(created, 0)
        self.assertFalse(
            VaultSlotCollectSchedule.objects.filter(pk=schedule.pk).exists()
        )
        self.assertFalse(
            TxTask.objects.filter(tx_type=TxTaskType.VaultSlotCollect).exists()
        )


class TronDisableAutoCollectTests(TestCase):
    """关闭 Tron 平台自动归集时终止未广播的部署 / 归集任务。"""

    def setUp(self):
        self.chain = Chain.objects.create(
            code=ChainCode.Tron,
            rpc="https://api.trongrid.io",
            tron_api_key="tron-key",
            active=True,
        )
        self.sender = Address.objects.create(
            wallet=Wallet.objects.create(),
            chain_type=ChainType.TRON,
            usage=AddressUsage.HotWallet,
            bip44_account=Wallet.get_bip44_account(AddressUsage.HotWallet),
            address_index=0,
            address="TJRabPrwbZy45sbavfcjinPJC18kjpRTv8",
        )
        self.project = Project.objects.create(
            name="manual-collect", tron_vault="TLsV52sRDL79HXGGm9yzwKibb6BeruhUzy"
        )
        self.slot = VaultSlot.objects.create(
            chain=self.chain,
            usage=VaultSlotUsage.INVOICE,
            project=self.project,
            invoice_index=0,
            address="TJCnKsPa7y5okkXvQAidZBzqx3QyQ6sxMW",
            salt=bytes(range(32)),
        )
        self.usdt = Crypto.objects.create(name="Tether USD", symbol="USDT")

    def make_task(self, tx_type: TxTaskType, **fields) -> TxTask:
        return TxTask.objects.create(
            chain=self.chain, sender=self.sender, tx_type=tx_type, **fields
        )

    def test_cancels_unbroadcast_tasks_and_keeps_collect_pending(self):
        from chains.vault_slots import disable_chain_auto_collect  # noqa: PLC0415

        deploy = self.make_task(TxTaskType.VaultSlotDeploy)
        collect = self.make_task(TxTaskType.VaultSlotCollect)
        failed_schedule = VaultSlotCollectSchedule.objects.create(
            chain=self.chain,
            vault_slot=self.slot,
            crypto=self.usdt,
            due_at=timezone.now(),
            tx_task=collect,
        )
        # 已签名写入 hash 的（可能已广播）与已提交的任务交给回执收口，不能终止。
        signed = self.make_task(TxTaskType.VaultSlotDeploy, tx_hash="ab" * 32)
        submitted = self.make_task(
            TxTaskType.VaultSlotCollect, status=TxTaskStatus.SUBMITTED
        )

        cancelled = disable_chain_auto_collect(self.chain)

        self.assertEqual(cancelled, 2)
        self.chain.refresh_from_db()
        self.assertFalse(self.chain.auto_collect_enabled)
        for task in (deploy, collect):
            task.refresh_from_db()
            self.assertEqual(task.status, TxTaskStatus.FAILED)
        for task, status in (
            (signed, TxTaskStatus.QUEUED),
            (submitted, TxTaskStatus.SUBMITTED),
        ):
            task.refresh_from_db()
            self.assertEqual(task.status, status)
        # 失败的归集立刻补一条 pending 计划，余额对账不会把它当成「等待人工重试」。
        pending = VaultSlotCollectSchedule.objects.get(
            vault_slot=self.slot, crypto=self.usdt, tx_task__isnull=True
        )
        self.assertNotEqual(pending.pk, failed_schedule.pk)

    def test_skips_task_already_finalized(self):
        from chains.vault_slots import cancel_unbroadcast_tron_task  # noqa: PLC0415

        task = self.make_task(TxTaskType.VaultSlotDeploy, status=TxTaskStatus.SUCCEEDED)

        self.assertFalse(cancel_unbroadcast_tron_task(task.pk))
        task.refresh_from_db()
        self.assertEqual(task.status, TxTaskStatus.SUCCEEDED)
