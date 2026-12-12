from unittest.mock import Mock
from unittest.mock import PropertyMock
from unittest.mock import call
from unittest.mock import patch

from django.core.cache import cache
from django.test import TestCase
from django.test import override_settings
from web3 import Web3

from chains.models import Chain
from chains.models import Transfer
from chains.models import TransferStatus
from chains.models import TxHash
from chains.models import TxTask
from chains.models import TxTaskStatus
from chains.models import TxTaskType
from chains.models import VaultSlot
from chains.models import VaultSlotUsage
from chains.tasks import confirm_transfer
from core.models import SYSTEM_SETTINGS_CACHE_KEY
from currencies.models import CryptoOnChain
from evm.scanner.constants import ERC20_TRANSFER_TOPIC0
from evm.scanner.constants import XCASH_NATIVE_RECEIVED_TOPIC0
from evm.scanner.logs import EvmLogScanner
from evm.scanner.rpc import EvmScannerRpcError
from evm.tests._fixtures import make_crypto
from evm.tests._fixtures import make_evm_chain
from evm.tests._fixtures import make_evm_system_address
from projects.models import Customer
from projects.models import Project


@override_settings(DEBUG=False)
class EvmLogScannerTests(TestCase):
    def setUp(self):
        cache.delete(SYSTEM_SETTINGS_CACHE_KEY)
        self.native = make_crypto(symbol="LOG-NATIVE", name="Log Native")
        self.chain = make_evm_chain(
            code="deposit-log-scan",
            chain_id=991001,
            native_coin=self.native,
        )
        self.token = make_crypto(symbol="LOG-USDT", name="Log USDT")
        self.token_on_chain = CryptoOnChain.objects.create(
            crypto=self.token,
            chain=self.chain,
            address=Web3.to_checksum_address("0x" + "aa" * 20),
            decimals=18,
        )
        self.vault = make_evm_system_address(suffix="bb")
        self.project = Project.objects.create(
            name="Deposit Log Project",
            webhook="https://example.com/webhook",
        )
        self.customer = Customer.objects.create(
            project=self.project,
            uid="deposit-log-customer",
        )
        self.slot = VaultSlot.objects.create(
            customer=self.customer,
            usage=VaultSlotUsage.DEPOSIT,
            chain=self.chain,
            address=Web3.to_checksum_address("0x" + "bd" * 20),
            salt=b"\x01" * 32,
        )
        self.payer = Web3.to_checksum_address("0x" + "cc" * 20)

    def tearDown(self):
        cache.delete(SYSTEM_SETTINGS_CACHE_KEY)
        super().tearDown()

    @staticmethod
    def _address_topic(address: str) -> str:
        normalized = Web3.to_checksum_address(address)
        return "0x" + "0" * 24 + normalized[2:].lower()

    def _native_log(self) -> dict:
        return {
            "address": self.slot.address,
            "topics": [
                Web3.keccak(text="XcashNativeReceived(address,uint256)"),
                self._address_topic(self.payer),
            ],
            "data": hex(10**18),
            "blockNumber": 99,
            "blockHash": bytes.fromhex("11" * 32),
            "logIndex": 3,
            "transactionHash": bytes.fromhex("12" * 32),
        }

    def _erc20_log(self) -> dict:
        return {
            "address": self.token_on_chain.address,
            "topics": [
                Web3.keccak(text="Transfer(address,address,uint256)"),
                self._address_topic(self.payer),
                self._address_topic(self.slot.address),
            ],
            "data": hex(2 * 10**18),
            "blockNumber": 99,
            "blockHash": bytes.fromhex("11" * 32),
            "logIndex": 4,
            "transactionHash": bytes.fromhex("23" * 32),
        }

    def observe_log(self, log, *, receipt=None):
        rpc = Mock()
        rpc.get_block_timestamp.return_value = 1_700_000_000
        rpc.get_transaction_receipt.return_value = receipt or {"logs": [log]}
        EvmLogScanner._process_logs(
            chain=self.chain,
            logs=[log],
            rpc_client=rpc,
            token_registry={self.token_on_chain.address: self.token_on_chain},
        )
        return Transfer.objects.get(hash=Web3.to_hex(log["transactionHash"]))

    def test_scanner_rejects_receipt_from_different_fork(self):
        log = self._erc20_log()
        with self.assertRaises(EvmScannerRpcError):
            self.observe_log(
                log, receipt={"blockHash": "0x" + "ff" * 32, "logs": [log]}
            )
        self.assertFalse(Transfer.objects.exists())

    @patch.object(Chain, "w3", new_callable=PropertyMock)
    def test_only_matching_canonical_native_and_token_events_confirm(self, w3):
        Chain.objects.filter(pk=self.chain.pk).update(latest_block_number=200)
        eth = w3.return_value.eth
        for log in (self._native_log(), self._erc20_log()):
            with self.subTest(address=log["address"]):
                transfer = self.observe_log(log)
                eth.get_transaction_receipt.return_value = dict(
                    log, status=1, logs=[log]
                )
                eth.get_block.return_value = {"hash": "0x" + "ff" * 32}
                with self.assertRaisesMessage(RuntimeError, "not canonical"):
                    confirm_transfer(Mock(), transfer_id=transfer.pk)
                transfer.refresh_from_db()
                self.assertEqual(transfer.status, TransferStatus.CONFIRMING)
                eth.get_block.return_value = {"hash": log["blockHash"]}
                confirm_transfer(Mock(), transfer_id=transfer.pk)
                transfer.refresh_from_db()
                self.assertEqual(transfer.status, TransferStatus.CONFIRMED)

    @patch.object(Chain, "w3", new_callable=PropertyMock)
    def test_reorg_success_cannot_confirm_an_absent_or_changed_event(self, w3):
        Chain.objects.filter(pk=self.chain.pk).update(latest_block_number=200)
        eth = w3.return_value.eth
        new_hash = "0x" + "ff" * 32
        eth.get_block.return_value = {"hash": new_hash, "timestamp": 1_700_000_100}
        original = self._erc20_log()
        log = dict(original, blockHash=new_hash)
        topic, payer, recipient = log["topics"]
        other = self._address_topic(self.vault.address)
        for logs in (
            [],
            [dict(log, data=hex(3 * 10**18))],
            [dict(log, address=self.vault.address)],
            [dict(log, topics=[topic, other, recipient])],
            [dict(log, topics=[topic, payer, other])],
        ):
            with self.subTest(logs=logs):
                transfer = self.observe_log(original)
                eth.get_transaction_receipt.return_value = dict(
                    log, status=1, logs=logs
                )
                confirm_transfer(Mock(), transfer_id=transfer.pk)
                self.assertFalse(Transfer.objects.filter(pk=transfer.pk).exists())

    @patch.object(Chain, "w3", new_callable=PropertyMock)
    def test_confirmation_replays_moved_event_beyond_scan_window_once(self, w3):
        self.chain.reset_scan_cursor(200)
        Chain.objects.filter(pk=self.chain.pk).update(latest_block_number=201)
        old = self._erc20_log()
        transfer = self.observe_log(old)
        moved = dict(old, blockHash="0x" + "ff" * 32, blockNumber=100, logIndex=5)
        eth = w3.return_value.eth
        eth.get_block.return_value = {
            "hash": moved["blockHash"],
            "timestamp": 1_700_000_100,
        }
        receipt = dict(
            moved, status=1, logs=[dict(moved, topics=[], logIndex=4), moved]
        )
        eth.get_transaction_receipt.return_value = receipt

        confirm_transfer(Mock(), transfer_id=transfer.pk)
        eth.get_transaction_receipt.assert_called_once_with(transfer.hash)
        replacement = Transfer.objects.get(hash=transfer.hash)
        self.assertNotEqual(replacement.pk, transfer.pk)
        self.assertEqual((replacement.block, replacement.event_index), (100, 1))
        confirm_transfer(Mock(), transfer_id=replacement.pk)
        # 正常扫描稍后回放同一事件，也只能找到这笔已确认的入账。
        self.assertEqual(
            self.observe_log(moved, receipt=receipt).status, TransferStatus.CONFIRMED
        )
        self.chain.refresh_from_db()
        self.assertEqual(self.chain.scan_cursor_block, 200)

    def test_paused_scanner_updates_head_without_scanning_logs(self):
        self.chain.reset_scan_cursor(80)
        self.chain.scan_enabled = False
        rpc = Mock()
        rpc.get_latest_block_number.return_value = 100
        EvmLogScanner.scan_chain(chain=self.chain, rpc_client=rpc)
        self.assertEqual(self.chain.latest_block_number, 100)
        self.chain.refresh_from_db()
        self.assertEqual(self.chain.scan_cursor_block, 80)
        rpc.get_logs.assert_not_called()

    @patch("evm.scanner.logs.EvmObservedTransferProcessor.process")
    def test_process_logs_delegates_external_logs_to_transfer_observation(
        self,
        transfer_processor_mock,
    ):
        native_log = self._native_log()
        transfer_processor_mock.return_value = 0
        rpc_client = Mock()
        token_registry = {self.token_on_chain.address: self.token_on_chain}

        result = EvmLogScanner._process_logs(
            chain=self.chain,
            logs=[native_log],
            rpc_client=rpc_client,
            token_registry=token_registry,
        )

        transfer_processor_mock.assert_called_once()
        processor_kwargs = transfer_processor_mock.call_args.kwargs
        self.assertEqual(processor_kwargs["chain"], self.chain)
        self.assertEqual(processor_kwargs["rpc_client"], rpc_client)
        self.assertEqual(processor_kwargs["raw_logs"], [native_log])
        self.assertEqual(processor_kwargs["token_registry"], token_registry)
        self.assertEqual(
            processor_kwargs["owned_addresses"], frozenset({self.slot.address})
        )
        self.assertIsNone(result)

    @patch("chains.service.TransferService.enqueue_processing")
    @patch("evm.scanner.logs.EvmScannerRpcClient.get_transaction")
    @patch("evm.scanner.logs.EvmScannerRpcClient.get_transaction_receipt")
    @patch("evm.scanner.logs.EvmScannerRpcClient.get_block_timestamp")
    @patch("evm.scanner.logs.EvmScannerRpcClient.get_logs")
    @patch("evm.scanner.logs.EvmScannerRpcClient.get_latest_block_number")
    def test_scan_chain_fetches_native_and_erc20_logs_with_scalable_filters(
        self,
        get_latest_block_number_mock,
        get_logs_mock,
        get_block_timestamp_mock,
        get_transaction_receipt_mock,
        get_transaction_mock,
        _enqueue_processing_mock,
    ):
        get_latest_block_number_mock.return_value = 100
        get_block_timestamp_mock.return_value = 1_700_000_000
        get_transaction_mock.side_effect = lambda *, tx_hash: {
            "0x" + "12" * 32: {"to": self.slot.address},
            "0x" + "23" * 32: {"to": self.token_on_chain.address},
        }[tx_hash]
        native_log = self._native_log()
        erc20_log = self._erc20_log()
        get_transaction_receipt_mock.side_effect = lambda *, tx_hash: {
            "0x" + "12" * 32: {"logs": [native_log]},
            "0x" + "23" * 32: {"logs": [erc20_log]},
        }[tx_hash]
        get_logs_mock.side_effect = [[native_log], [erc20_log]]

        result = EvmLogScanner.scan_chain(chain=self.chain)

        self.chain.refresh_from_db()
        # 首扫锚定链头：latest=100 时仅观测最新确认块 99。
        self.assertEqual(self.chain.scan_cursor_block, 99)
        self.assertIsNone(result)
        self.assertEqual(Transfer.objects.count(), 2)
        log_calls = [call.kwargs for call in get_logs_mock.call_args_list]
        self.assertEqual(len(log_calls), 2)
        self.assertIn(
            {
                "from_block": 99,
                "to_block": 99,
                "addresses": None,
                "topic0": XCASH_NATIVE_RECEIVED_TOPIC0,
                "summary": "获取 EVM Xcash 原生币入账日志失败",
            },
            log_calls,
        )
        self.assertIn(
            {
                "from_block": 99,
                "to_block": 99,
                "addresses": [self.token_on_chain.address],
                "topic0": ERC20_TRANSFER_TOPIC0,
                "summary": "获取 EVM ERC20 Transfer 日志失败",
            },
            log_calls,
        )
        for log_call in log_calls:
            self.assertNotIn(self.slot.address, log_call["addresses"] or [])

    @patch("evm.scanner.logs.EvmScannerRpcClient.get_logs")
    @patch("evm.scanner.logs.EvmScannerRpcClient.get_latest_block_number")
    def test_scan_chain_still_fetches_xcash_logs_without_cached_addresses(
        self,
        get_latest_block_number_mock,
        get_logs_mock,
    ):
        get_latest_block_number_mock.return_value = 120
        get_logs_mock.return_value = []

        result = EvmLogScanner.scan_chain(chain=self.chain)

        self.chain.refresh_from_db()
        # 首扫锚定链头：latest=120 时仅观测最新确认块 119。
        self.assertEqual(self.chain.scan_cursor_block, 119)
        self.assertIsNone(result)
        get_logs_mock.assert_has_calls(
            [
                call(
                    from_block=119,
                    to_block=119,
                    addresses=None,
                    topic0=XCASH_NATIVE_RECEIVED_TOPIC0,
                    summary="获取 EVM Xcash 原生币入账日志失败",
                ),
                call(
                    from_block=119,
                    to_block=119,
                    addresses=[self.token_on_chain.address],
                    topic0=ERC20_TRANSFER_TOPIC0,
                    summary="获取 EVM ERC20 Transfer 日志失败",
                ),
            ],
            any_order=True,
        )

    @patch("evm.scanner.logs.EvmObservedTransferProcessor.process")
    def test_process_logs_batches_watched_address_lookup_from_log_candidates(
        self,
        transfer_processor_mock,
    ):
        native_log = self._native_log()
        erc20_log = self._erc20_log()
        unknown_recipient = Web3.to_checksum_address("0x" + "ef" * 20)
        unknown_log = {
            **erc20_log,
            "topics": [
                erc20_log["topics"][0],
                self._address_topic(self.payer),
                self._address_topic(unknown_recipient),
            ],
            "logIndex": 5,
            "transactionHash": bytes.fromhex("24" * 32),
        }
        transfer_processor_mock.return_value = 0
        rpc_client = Mock()

        EvmLogScanner._process_logs(
            chain=self.chain,
            logs=[native_log, erc20_log, unknown_log],
            rpc_client=rpc_client,
            token_registry={self.token_on_chain.address: self.token_on_chain},
        )

        owned_addresses = transfer_processor_mock.call_args.kwargs["owned_addresses"]
        self.assertEqual(owned_addresses, {self.slot.address})

    def test_scanner_skips_logs_from_known_internal_tx_hash(self):
        tx_hash = "0x" + "23" * 32
        base_task = TxTask.objects.create(
            chain=self.chain,
            sender=self.vault,
            tx_type=TxTaskType.VaultSlotCollect,
            tx_hash=tx_hash,
            status=TxTaskStatus.SUBMITTED,
        )
        TxHash.objects.create(
            tx_task=base_task,
            chain=self.chain,
            hash=tx_hash,
            version=1,
        )
        rpc_client = Mock()

        result = EvmLogScanner._process_logs(
            chain=self.chain,
            logs=[self._erc20_log()],
            rpc_client=rpc_client,
            token_registry={self.token_on_chain.address: self.token_on_chain},
        )

        self.assertIsNone(result)
        self.assertFalse(Transfer.objects.filter(hash=tx_hash).exists())
        rpc_client.get_block_timestamp.assert_not_called()
