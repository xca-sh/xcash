import time
from datetime import timedelta
from decimal import Decimal
from unittest.mock import Mock
from unittest.mock import patch

from django.core.cache import cache
from django.test import SimpleTestCase
from django.test import TestCase
from django.test import override_settings
from django.utils import timezone
from web3 import Web3
from web3.exceptions import TransactionNotFound

from chains.constants import ChainCode
from chains.models import Address
from chains.models import AddressUsage
from chains.models import Chain
from chains.models import ChainType
from chains.models import Transfer
from chains.models import TxTask
from chains.models import TxTaskStatus
from chains.models import TxTaskType
from chains.models import VaultSlot
from chains.models import VaultSlotUsage
from chains.models import Wallet
from chains.runner import ChainLoop
from core.models import SYSTEM_SETTINGS_CACHE_KEY
from currencies.models import Crypto
from currencies.models import CryptoOnChain
from currencies.models import Fiat
from evm.models import EvmTxTask
from evm.scanner.logs import EvmLogScanner
from evm.scanner.rpc import EvmScannerRpcError
from evm.scanner.watchers import load_internal_sender_addresses_for_candidates
from evm.scanner.watchers import load_owned_addresses_for_candidates
from invoices.models import DifferRecipientAddress
from invoices.models import Invoice
from invoices.models import InvoiceStatus
from projects.models import Customer
from projects.models import Project


def create_active_evm_test_chain(*, code=ChainCode.BSC) -> Chain:
    chain = Chain.objects.create(code=code, rpc="", active=False)
    Chain.objects.filter(pk=chain.pk).update(
        rpc="http://scanner-chain.invalid",
        active=True,
    )
    chain.refresh_from_db()
    return chain


class EvmErc20ScanWindowTests(SimpleTestCase):
    def test_erc20_compute_scan_window_initial_cursor_anchors_to_chain_head(self):
        # 新建游标只从当前链头开始观测，绝不从创世块全量回扫历史日志。
        from_block, to_block = EvmLogScanner._compute_scan_window(
            scanned_block=0,
            latest_block=2000,
            batch_size=100,
        )

        self.assertEqual(from_block, 1999)
        self.assertEqual(to_block, 1999)

    def test_erc20_compute_scan_window_batch_size_is_net_forward_progress(self):
        from_block, to_block = EvmLogScanner._compute_scan_window(
            scanned_block=1000,
            latest_block=2000,
            batch_size=100,
        )

        self.assertEqual(from_block, 997)
        self.assertEqual(to_block, 1100)

    def test_erc20_compute_scan_window_caps_to_latest_when_near_chain_head(self):
        from_block, to_block = EvmLogScanner._compute_scan_window(
            scanned_block=1990,
            latest_block=2000,
            batch_size=100,
        )

        self.assertEqual(from_block, 1987)
        self.assertEqual(to_block, 1999)

    def test_erc20_compute_scan_window_replay_never_goes_below_first_block(self):
        from_block, to_block = EvmLogScanner._compute_scan_window(
            scanned_block=1,
            latest_block=10,
            batch_size=3,
        )

        self.assertEqual(from_block, 1)
        self.assertEqual(to_block, 4)

    def test_erc20_compute_scan_window_returns_none_when_latest_block_is_zero(self):
        scan_window = EvmLogScanner._compute_scan_window(
            scanned_block=0,
            latest_block=0,
            batch_size=100,
        )

        self.assertIsNone(scan_window)

    def test_erc20_compute_scan_window_returns_none_when_cursor_is_ahead_of_chain(self):
        scan_window = EvmLogScanner._compute_scan_window(
            scanned_block=1000,
            latest_block=900,
            batch_size=100,
        )

        self.assertIsNone(scan_window)


@override_settings(DEBUG=False)
class EvmErc20ScannerTests(TestCase):
    def setUp(self):
        cache.delete(SYSTEM_SETTINGS_CACHE_KEY)
        self.native = Crypto.objects.create(
            name="Scanner BNB",
            symbol="BNB-SCANNER",
            coingecko_id="binancecoin-scanner",
        )
        self.chain = create_active_evm_test_chain(code=ChainCode.BSC)
        self.token = Crypto.objects.create(
            name="Scanner Tether USD",
            symbol="USDT-SCANNER",
            coingecko_id="tether-scanner",
        )
        self.token_on_chain = CryptoOnChain.objects.create(
            crypto=self.token,
            chain=self.chain,
            address=Web3.to_checksum_address(
                "0x00000000000000000000000000000000000000aa"
            ),
            decimals=18,
        )
        self.wallet = Wallet.objects.create()
        self.addr = Address.objects.create(
            wallet=self.wallet,
            chain_type=ChainType.EVM,
            usage=AddressUsage.HotWallet,
            bip44_account=0,
            address_index=0,
            address=Web3.to_checksum_address(
                "0x00000000000000000000000000000000000000bb"
            ),
        )
        self.project = Project.objects.create(
            name="Scanner Project",
            webhook="https://example.com/webhook",
        )
        self.customer = Customer.objects.create(
            project=self.project,
            uid="scanner-customer",
        )
        self.vault_slot = VaultSlot.objects.create(
            customer=self.customer,
            usage=VaultSlotUsage.DEPOSIT,
            chain=self.chain,
            address=Web3.to_checksum_address(
                "0x00000000000000000000000000000000000000bc"
            ),
            salt=b"\x01" * 32,
        )

    def tearDown(self):
        cache.delete(SYSTEM_SETTINGS_CACHE_KEY)
        super().tearDown()

    @staticmethod
    def _address_topic(address: str) -> str:
        normalized = Web3.to_checksum_address(address)
        return "0x" + "0" * 24 + normalized[2:].lower()

    def _build_transfer_log(
        self,
        *,
        from_address: str,
        to_address: str,
        log_index: int = 5,
        value: int = 10**18,
        block_number: int = 100,
    ) -> dict:
        return {
            "address": self.token_on_chain.address,
            "topics": [
                Web3.keccak(text="Transfer(address,address,uint256)"),
                self._address_topic(from_address),
                self._address_topic(to_address),
            ],
            "data": hex(value),
            "blockNumber": block_number,
            "blockHash": bytes.fromhex("10" * 32),
            "logIndex": log_index,
            "transactionHash": bytes.fromhex("ab" * 32),
        }

    @staticmethod
    def _build_receipt(*logs: dict) -> dict:
        return {
            "status": 1,
            "blockNumber": logs[0]["blockNumber"],
            "blockHash": logs[0]["blockHash"],
            "logs": list(logs),
        }

    def _build_internal_erc20_task(
        self,
        *,
        tx_hash: str,
        recipient: str | None = None,
        value_raw: int = 123_000_000,
    ) -> tuple[TxTask, str]:
        recipient = recipient or Web3.to_checksum_address("0x" + "52" * 20)
        encoded_args = recipient.removeprefix("0x").rjust(64, "0") + hex(value_raw)[
            2:
        ].rjust(64, "0")
        base_task = TxTask.objects.create(
            chain=self.chain,
            sender=self.addr,
            tx_type=TxTaskType.VaultSlotCollect,
            tx_hash=tx_hash,
            status=TxTaskStatus.SUBMITTED,
        )
        EvmTxTask.objects.create(
            base_task=base_task,
            sender=self.addr,
            chain=self.chain,
            nonce=0,
            to=self.token_on_chain.address,
            value=0,
            data=f"0xa9059cbb{encoded_args}",
            gas=120_000,
            gas_price=1,
            signed_payload="0x01",
        )
        return base_task, encoded_args

    @patch("chains.service.TransferService.enqueue_processing")
    @patch("evm.scanner.logs.EvmScannerRpcClient.get_block_timestamp")
    @patch("evm.scanner.logs.EvmScannerRpcClient.get_logs")
    @patch("evm.scanner.logs.EvmScannerRpcClient.get_latest_block_number")
    def test_erc20_first_scan_starts_from_latest_tail_window(
        self,
        get_latest_block_number_mock,
        get_logs_mock,
        _get_block_timestamp_mock,
        _enqueue_processing_mock,
    ):
        # 首次创建统一日志游标时锚定链头，只观测最新确认块，不回扫历史。
        get_latest_block_number_mock.return_value = 100
        get_logs_mock.return_value = []

        EvmLogScanner.scan_chain(chain=self.chain, batch_size=32)

        self.chain.refresh_from_db()
        self.assertEqual(self.chain.scan_cursor_block, 99)

    @patch("chains.service.TransferService.enqueue_processing")
    @patch("evm.scanner.logs.EvmScannerRpcClient.get_transaction_receipt")
    @patch("evm.scanner.logs.EvmScannerRpcClient.get_block_timestamp")
    @patch("evm.scanner.logs.EvmScannerRpcClient.get_logs")
    @patch("evm.scanner.logs.EvmScannerRpcClient.get_latest_block_number")
    def test_scan_chain_creates_transfer_and_advances_cursor(
        self,
        get_latest_block_number_mock,
        get_logs_mock,
        get_block_timestamp_mock,
        get_transaction_receipt_mock,
        _enqueue_processing_mock,
    ):
        # 命中的 ERC20 Transfer 应落到统一 Transfer 表；首扫会直接对齐链头附近窗口。
        get_latest_block_number_mock.return_value = 100
        get_block_timestamp_mock.return_value = 1_700_000_000
        transfer_log = self._build_transfer_log(
            from_address=Web3.to_checksum_address(
                "0x00000000000000000000000000000000000000cc"
            ),
            to_address=self.vault_slot.address,
        )
        get_transaction_receipt_mock.return_value = self._build_receipt(transfer_log)
        get_logs_mock.side_effect = [
            [],
            [transfer_log],
            [],
        ]

        result = EvmLogScanner.scan_chain(chain=self.chain, batch_size=32)

        transfer = Transfer.objects.get()
        self.chain.refresh_from_db()

        self.assertIsNone(result)
        self.assertEqual(transfer.hash, "0x" + "ab" * 32)
        self.assertEqual(
            transfer.to_address, Web3.to_checksum_address(self.vault_slot.address)
        )
        self.assertEqual(transfer.amount, Decimal("1"))
        self.assertEqual(self.chain.scan_cursor_block, 99)

    @patch("chains.service.TransferService.create_observed_transfer")
    def test_scan_range_skips_malformed_erc20_logs_without_blocking_batch(
        self,
        create_observed_transfer_mock,
    ):
        sender = Web3.to_checksum_address("0x" + "cc" * 20)
        malformed_logs = [
            {
                **self._build_transfer_log(
                    from_address=sender,
                    to_address=self.addr.address,
                ),
                "data": "0xnope",
            },
            {
                key: value
                for key, value in self._build_transfer_log(
                    from_address=sender, to_address=self.addr.address
                ).items()
                if key != "transactionHash"
            },
            {
                **self._build_transfer_log(
                    from_address=sender,
                    to_address=self.addr.address,
                ),
                "blockNumber": "not-int",
            },
        ]
        rpc_client = type(
            "Rpc",
            (),
            {
                "get_logs": lambda *_args, **kwargs: (
                    malformed_logs
                    if kwargs["topic0"]
                    == Web3.to_hex(
                        Web3.keccak(text="Transfer(address,address,uint256)")
                    )
                    else []
                ),
                "get_transaction": lambda *_args, **_kwargs: {
                    "to": self.token_on_chain.address
                },
                "get_block_timestamp": lambda *_args, **_kwargs: 1_700_000_000,
            },
        )()
        token_registry = {self.token_on_chain.address: self.token_on_chain}

        created = EvmLogScanner.scan_range(
            chain=self.chain,
            rpc_client=rpc_client,
            token_registry=token_registry,
            from_block=100,
            to_block=100,
        )

        self.assertIsNone(created)
        create_observed_transfer_mock.assert_not_called()

    def test_erc20_scanner_persists_multiple_system_inbound_logs_from_same_tx(self):
        second_customer = Customer.objects.create(
            project=self.project,
            uid="scanner-customer-2",
        )
        second_slot = VaultSlot.objects.create(
            customer=second_customer,
            usage=VaultSlotUsage.DEPOSIT,
            chain=self.chain,
            address=Web3.to_checksum_address(
                "0x00000000000000000000000000000000000000bd"
            ),
            salt=b"\x02" * 32,
        )
        sender = Web3.to_checksum_address("0x" + "cc" * 20)
        logs = [
            self._build_transfer_log(
                from_address=sender,
                to_address=self.vault_slot.address,
                log_index=5,
            ),
            self._build_transfer_log(
                from_address=sender,
                to_address=second_slot.address,
                log_index=6,
            ),
        ]
        rpc_client = Mock()
        rpc_client.get_transaction_receipt.return_value = self._build_receipt(*logs)
        rpc_client.get_block_timestamp.return_value = 1_700_000_000

        created = EvmLogScanner._process_logs(
            chain=self.chain,
            logs=logs,
            rpc_client=rpc_client,
            token_registry={self.token_on_chain.address: self.token_on_chain},
        )

        self.assertIsNone(created)
        transfers = list(Transfer.objects.order_by("event_index"))
        self.assertEqual(len(transfers), 2)
        self.assertEqual([transfer.event_index for transfer in transfers], [0, 1])
        self.assertEqual(
            [transfer.to_address for transfer in transfers],
            [self.vault_slot.address, second_slot.address],
        )
        self.assertEqual({transfer.hash for transfer in transfers}, {"0x" + "ab" * 32})
        rpc_client.get_block_timestamp.assert_called_once_with(block_number=100)

    def test_erc20_scanner_event_index_is_receipt_local_not_filtered_rank(self):
        # event_index 必须是 receipt.logs 内的序号，而不是本轮过滤后入账日志的排名：
        # 过滤集会随地址注册、token 配置变化漂移，不能作为持久幂等身份。
        sender = Web3.to_checksum_address("0x" + "cc" * 20)
        transfer_log = self._build_transfer_log(
            from_address=sender,
            to_address=self.vault_slot.address,
            log_index=7,
        )
        prior_receipt_log = {
            **transfer_log,
            "topics": [Web3.keccak(text="Approval(address,address,uint256)")],
            "data": "0x0",
            "logIndex": 6,
        }
        logs = [transfer_log]
        receipt = self._build_receipt(
            prior_receipt_log,
            transfer_log,
        )
        rpc_client = Mock()
        rpc_client.get_transaction_receipt.return_value = receipt
        rpc_client.get_block_timestamp.return_value = 1_700_000_000

        EvmLogScanner._process_logs(
            chain=self.chain,
            logs=logs,
            rpc_client=rpc_client,
            token_registry={self.token_on_chain.address: self.token_on_chain},
        )

        transfer = Transfer.objects.get()
        self.assertEqual(transfer.event_index, 1)
        rpc_client.get_transaction_receipt.assert_called_once_with(
            tx_hash="0x" + "ab" * 32
        )

    def test_erc20_scanner_replay_keeps_existing_transfer_when_owned_set_expands(self):
        sender = Web3.to_checksum_address("0x" + "cc" * 20)
        future_slot_address = Web3.to_checksum_address(
            "0x00000000000000000000000000000000000000c1"
        )
        future_log = self._build_transfer_log(
            from_address=sender,
            to_address=future_slot_address,
            log_index=5,
        )
        existing_log = self._build_transfer_log(
            from_address=sender,
            to_address=self.vault_slot.address,
            log_index=6,
        )
        logs = [
            future_log,
            existing_log,
        ]
        rpc_client = Mock()
        rpc_client.get_transaction_receipt.return_value = self._build_receipt(*logs)
        rpc_client.get_block_timestamp.return_value = 1_700_000_000

        EvmLogScanner._process_logs(
            chain=self.chain,
            logs=logs,
            rpc_client=rpc_client,
            token_registry={self.token_on_chain.address: self.token_on_chain},
        )

        self.assertEqual(Transfer.objects.count(), 1)
        existing_transfer = Transfer.objects.get()
        self.assertEqual(existing_transfer.to_address, self.vault_slot.address)
        self.assertEqual(existing_transfer.event_index, 1)

        future_customer = Customer.objects.create(
            project=self.project,
            uid="scanner-future-customer",
        )
        VaultSlot.objects.create(
            customer=future_customer,
            usage=VaultSlotUsage.DEPOSIT,
            chain=self.chain,
            address=future_slot_address,
            salt=b"\x05" * 32,
        )

        EvmLogScanner._process_logs(
            chain=self.chain,
            logs=logs,
            rpc_client=rpc_client,
            token_registry={self.token_on_chain.address: self.token_on_chain},
        )

        transfers = list(Transfer.objects.order_by("event_index"))
        self.assertEqual(len(transfers), 2)
        self.assertEqual([transfer.event_index for transfer in transfers], [0, 1])
        self.assertEqual(
            [transfer.to_address for transfer in transfers],
            [future_slot_address, self.vault_slot.address],
        )
        self.assertEqual(
            Transfer.objects.filter(to_address=self.vault_slot.address).count(),
            1,
        )

    def test_erc20_scanner_aborts_round_when_receipt_not_visible(self):
        # receipt 暂不可见时绝不能跳过该条日志：调用方随后会把游标推过整个批次，
        # 跳过等于把一笔真实入账永久静默丢弃。必须上抛让本轮中断、游标停在原处。
        sender = Web3.to_checksum_address("0x" + "cc" * 20)
        missing_receipt_log = self._build_transfer_log(
            from_address=sender,
            to_address=self.vault_slot.address,
            log_index=5,
        )
        rpc_client = Mock()
        error = EvmScannerRpcError("wrapped missing receipt")
        error.__cause__ = TransactionNotFound("receipt missing")
        rpc_client.get_transaction_receipt.side_effect = error
        rpc_client.get_block_timestamp.return_value = 1_700_000_000

        with self.assertRaises(EvmScannerRpcError):
            EvmLogScanner._process_logs(
                chain=self.chain,
                logs=[missing_receipt_log],
                rpc_client=rpc_client,
                token_registry={self.token_on_chain.address: self.token_on_chain},
            )

        self.assertFalse(Transfer.objects.exists())

    def test_erc20_scanner_aborts_round_when_event_index_unlocatable(self):
        # logIndex 在 receipt 中匹配不上同样不能跳过：event_index 是持久幂等键，
        # 定位不到就无法安全落库，只能中断本轮由下一轮重扫。
        sender = Web3.to_checksum_address("0x" + "cc" * 20)
        mismatch_log = self._build_transfer_log(
            from_address=sender,
            to_address=self.vault_slot.address,
            log_index=6,
        )
        rpc_client = Mock()
        rpc_client.get_transaction_receipt.return_value = self._build_receipt(
            {**mismatch_log, "logIndex": 99}
        )
        rpc_client.get_block_timestamp.return_value = 1_700_000_000

        with self.assertRaises(EvmScannerRpcError):
            EvmLogScanner._process_logs(
                chain=self.chain,
                logs=[mismatch_log],
                rpc_client=rpc_client,
                token_registry={self.token_on_chain.address: self.token_on_chain},
            )

        self.assertFalse(Transfer.objects.exists())

    @patch("evm.scanner.logs.EvmScannerRpcClient.get_transaction_receipt")
    @patch("evm.scanner.logs.EvmScannerRpcClient.get_block_timestamp")
    @patch("evm.scanner.logs.EvmScannerRpcClient.get_logs")
    @patch("evm.scanner.logs.EvmScannerRpcClient.get_latest_block_number")
    def test_scan_chain_keeps_cursor_when_receipt_not_visible(
        self,
        get_latest_block_number_mock,
        get_logs_mock,
        get_block_timestamp_mock,
        get_transaction_receipt_mock,
    ):
        # 端到端护栏：receipt 不可见时游标必须停在原处，下一轮才能重扫补回该入账。
        self.chain.reset_scan_cursor(90)
        get_latest_block_number_mock.return_value = 100
        get_block_timestamp_mock.return_value = 1_700_000_000
        transfer_log = self._build_transfer_log(
            from_address=Web3.to_checksum_address("0x" + "cc" * 20),
            to_address=self.vault_slot.address,
        )
        get_logs_mock.side_effect = [[], [transfer_log], [], []]
        error = EvmScannerRpcError("wrapped missing receipt")
        error.__cause__ = TransactionNotFound("receipt missing")
        get_transaction_receipt_mock.side_effect = error

        with self.assertRaises(EvmScannerRpcError):
            EvmLogScanner.scan_chain(chain=self.chain, batch_size=32)

        self.chain.refresh_from_db()
        self.assertEqual(self.chain.scan_cursor_block, 90)
        self.assertNotEqual(self.chain.scan_last_error, "")
        self.assertFalse(Transfer.objects.exists())

    @patch("evm.scanner.observed_transfers.TransferService.create_observed_transfer")
    def test_erc20_scanner_skips_oversized_value_without_blocking_valid_event(
        self,
        create_observed_transfer_mock,
    ):
        second_customer = Customer.objects.create(
            project=self.project,
            uid="scanner-customer-oversized",
        )
        second_slot = VaultSlot.objects.create(
            customer=second_customer,
            usage=VaultSlotUsage.DEPOSIT,
            chain=self.chain,
            address=Web3.to_checksum_address(
                "0x00000000000000000000000000000000000000be"
            ),
            salt=b"\x03" * 32,
        )
        sender = Web3.to_checksum_address("0x" + "cc" * 20)
        logs = [
            self._build_transfer_log(
                from_address=sender,
                to_address=self.vault_slot.address,
                value=10**32,
                log_index=5,
            ),
            self._build_transfer_log(
                from_address=sender,
                to_address=second_slot.address,
                value=10**18,
                log_index=6,
            ),
        ]
        rpc_client = Mock()
        rpc_client.get_transaction_receipt.return_value = self._build_receipt(*logs)
        rpc_client.get_block_timestamp.return_value = 1_700_000_000

        created = EvmLogScanner._process_logs(
            chain=self.chain,
            logs=logs,
            rpc_client=rpc_client,
            token_registry={self.token_on_chain.address: self.token_on_chain},
        )

        self.assertIsNone(created)
        create_observed_transfer_mock.assert_called_once()
        observed = create_observed_transfer_mock.call_args.kwargs["observed"]
        # 超大值日志被过滤掉也不能改变后续日志的持久身份；仍取 receipt 内下标。
        self.assertEqual(observed.event_index, 1)
        self.assertEqual(observed.to_address, second_slot.address)

    @patch("chains.service.TransferService.enqueue_processing")
    @patch("evm.scanner.logs.EvmScannerRpcClient.get_transaction_receipt")
    @patch("evm.scanner.logs.EvmScannerRpcClient.get_block_timestamp")
    @patch("evm.scanner.logs.EvmScannerRpcClient.get_logs")
    @patch("evm.scanner.logs.EvmScannerRpcClient.get_latest_block_number")
    def test_scan_chain_keeps_cursor_and_records_error_when_enqueue_fails(
        self,
        get_latest_block_number_mock,
        get_logs_mock,
        get_block_timestamp_mock,
        get_transaction_receipt_mock,
        enqueue_processing_mock,
    ):
        # 入队与落库同一事务：Procrastinate 把暂时性 DB 故障改包成非 django.db.Error 的
        # ConnectorException，Transfer 随之回滚。扫描必须中断、游标停在原处并把错误写进
        # 游标供 /health/scanning 告警，绝不能当毒事件跳过后推进游标永久漏账。
        from procrastinate.exceptions import ConnectorException

        self.chain.reset_scan_cursor(90)
        get_latest_block_number_mock.return_value = 100
        get_block_timestamp_mock.return_value = 1_700_000_000
        transfer_log = self._build_transfer_log(
            from_address=Web3.to_checksum_address("0x" + "cc" * 20),
            to_address=self.vault_slot.address,
        )
        get_logs_mock.side_effect = [[], [transfer_log], [], []]
        get_transaction_receipt_mock.return_value = self._build_receipt(transfer_log)
        enqueue_processing_mock.side_effect = ConnectorException()

        with self.assertRaises(ConnectorException):
            EvmLogScanner.scan_chain(chain=self.chain, batch_size=32)

        enqueue_processing_mock.assert_called_once()
        self.chain.refresh_from_db()
        self.assertEqual(self.chain.scan_cursor_block, 90)
        self.assertIsNotNone(self.chain.scan_last_error_at)
        self.assertFalse(Transfer.objects.exists())

    @patch("evm.scanner.observed_transfers.TransferService.create_observed_transfer")
    def test_erc20_scanner_raises_on_transient_database_error(
        self,
        create_observed_transfer_mock,
    ):
        """暂时性 DB 故障必须上抛中断本轮扫描（游标不推进），不能当毒事件跳过。"""
        from django.db import OperationalError

        sender = Web3.to_checksum_address("0x" + "cc" * 20)
        logs = [
            self._build_transfer_log(
                from_address=sender,
                to_address=self.vault_slot.address,
                log_index=5,
            ),
        ]
        rpc_client = Mock()
        rpc_client.get_transaction_receipt.return_value = self._build_receipt(*logs)
        rpc_client.get_block_timestamp.return_value = 1_700_000_000
        create_observed_transfer_mock.side_effect = OperationalError(
            "server closed the connection unexpectedly"
        )

        with self.assertRaises(OperationalError):
            EvmLogScanner._process_logs(
                chain=self.chain,
                logs=logs,
                rpc_client=rpc_client,
                token_registry={self.token_on_chain.address: self.token_on_chain},
            )

    def test_erc20_scanner_does_not_route_known_internal_hash_to_processor(self):
        tx_hash = "0x" + "51" * 32
        recipient = Web3.to_checksum_address("0x" + "52" * 20)
        wrong_recipient = Web3.to_checksum_address("0x" + "53" * 20)
        value_raw = 123_000_000
        base_task, encoded_args = self._build_internal_erc20_task(
            tx_hash=tx_hash,
            recipient=recipient,
            value_raw=value_raw,
        )
        log = self._build_transfer_log(
            from_address=self.addr.address,
            to_address=wrong_recipient,
            value=value_raw,
            log_index=4,
            block_number=100,
        )
        log["transactionHash"] = bytes.fromhex("51" * 32)
        receipt = {
            "status": 1,
            "blockNumber": 100,
            "blockHash": "0x" + "61" * 32,
            "logs": [log],
        }
        rpc_client = Mock()
        rpc_client.get_transaction.return_value = {
            "hash": tx_hash,
            "from": self.addr.address,
            "to": self.token_on_chain.address,
            "input": f"0xa9059cbb{encoded_args}",
        }
        rpc_client.get_transaction_receipt.return_value = receipt
        rpc_client.get_block_timestamp.return_value = 1_700_000_000
        token_registry = {self.token_on_chain.address: self.token_on_chain}

        with patch(
            "evm.internal_tx.processor.process_internal_transaction"
        ) as processor_mock:
            created = EvmLogScanner._process_logs(
                chain=self.chain,
                logs=[log],
                rpc_client=rpc_client,
                token_registry=token_registry,
            )

        base_task.refresh_from_db()
        processor_mock.assert_not_called()
        rpc_client.get_transaction.assert_not_called()
        rpc_client.get_transaction_receipt.assert_not_called()
        self.assertIsNone(created)
        self.assertFalse(Transfer.objects.filter(hash=tx_hash).exists())
        self.assertEqual(base_task.status, TxTaskStatus.SUBMITTED)

    def test_erc20_scanner_skips_known_internal_hash_even_when_receipt_would_match(
        self,
    ):
        tx_hash = "0x" + "5a" * 32
        recipient = Web3.to_checksum_address("0x" + "5b" * 20)
        value_raw = 123_000_000
        _, encoded_args = self._build_internal_erc20_task(
            tx_hash=tx_hash,
            recipient=recipient,
            value_raw=value_raw,
        )
        log = self._build_transfer_log(
            from_address=self.addr.address,
            to_address=recipient,
            value=value_raw,
            log_index=11,
            block_number=100,
        )
        log["transactionHash"] = bytes.fromhex("5a" * 32)
        receipt = {
            "status": 1,
            "blockNumber": 100,
            "blockHash": "0x" + "61" * 32,
            "logs": [log],
        }
        rpc_client = Mock()
        rpc_client.get_transaction.return_value = {
            "hash": tx_hash,
            "from": self.addr.address,
            "to": self.token_on_chain.address,
            "input": f"0xa9059cbb{encoded_args}",
        }
        rpc_client.get_transaction_receipt.return_value = receipt
        token_registry = {self.token_on_chain.address: self.token_on_chain}

        created = EvmLogScanner._process_logs(
            chain=self.chain,
            logs=[log],
            rpc_client=rpc_client,
            token_registry=token_registry,
        )

        self.assertIsNone(created)
        rpc_client.get_transaction.assert_not_called()
        rpc_client.get_transaction_receipt.assert_not_called()
        self.assertFalse(Transfer.objects.filter(hash=tx_hash).exists())

    def test_erc20_scanner_does_not_require_internal_tx_details(self):
        tx_hash = "0x" + "54" * 32
        self._build_internal_erc20_task(tx_hash=tx_hash)
        log = self._build_transfer_log(
            from_address=self.addr.address,
            to_address=Web3.to_checksum_address("0x" + "55" * 20),
            log_index=7,
        )
        log["transactionHash"] = bytes.fromhex("54" * 32)
        rpc_client = Mock()
        rpc_client.get_transaction.return_value = None
        rpc_client.get_transaction_receipt.return_value = {"status": 1}
        token_registry = {self.token_on_chain.address: self.token_on_chain}

        result = EvmLogScanner._process_logs(
            chain=self.chain,
            logs=[log],
            rpc_client=rpc_client,
            token_registry=token_registry,
        )

        self.assertIsNone(result)
        rpc_client.get_transaction.assert_not_called()
        rpc_client.get_transaction_receipt.assert_not_called()
        rpc_client.get_block_timestamp.assert_not_called()
        self.assertEqual(Transfer.objects.count(), 0)

    def test_erc20_scanner_does_not_require_internal_tx_receipt(self):
        tx_hash = "0x" + "56" * 32
        _, encoded_args = self._build_internal_erc20_task(tx_hash=tx_hash)
        log = self._build_transfer_log(
            from_address=self.addr.address,
            to_address=Web3.to_checksum_address("0x" + "57" * 20),
            log_index=8,
        )
        log["transactionHash"] = bytes.fromhex("56" * 32)
        rpc_client = Mock()
        rpc_client.get_transaction.return_value = {
            "hash": tx_hash,
            "from": self.addr.address,
            "to": self.token_on_chain.address,
            "input": f"0xa9059cbb{encoded_args}",
        }
        rpc_client.get_transaction_receipt.return_value = None
        token_registry = {self.token_on_chain.address: self.token_on_chain}

        result = EvmLogScanner._process_logs(
            chain=self.chain,
            logs=[log],
            rpc_client=rpc_client,
            token_registry=token_registry,
        )

        self.assertIsNone(result)
        rpc_client.get_transaction.assert_not_called()
        rpc_client.get_transaction_receipt.assert_not_called()
        rpc_client.get_block_timestamp.assert_not_called()
        self.assertEqual(Transfer.objects.count(), 0)

    def test_erc20_scanner_processes_duplicate_internal_hash_once(self):
        tx_hash = "0x" + "58" * 32
        wrong_recipient = Web3.to_checksum_address("0x" + "59" * 20)
        _, encoded_args = self._build_internal_erc20_task(tx_hash=tx_hash)
        first_log = self._build_transfer_log(
            from_address=self.addr.address,
            to_address=wrong_recipient,
            value=123_000_000,
            log_index=9,
        )
        second_log = self._build_transfer_log(
            from_address=self.addr.address,
            to_address=wrong_recipient,
            value=456_000_000,
            log_index=10,
        )
        first_log["transactionHash"] = bytes.fromhex("58" * 32)
        second_log["transactionHash"] = bytes.fromhex("58" * 32)
        receipt = {
            "status": 1,
            "blockNumber": 100,
            "blockHash": "0x" + "61" * 32,
            "logs": [first_log],
        }
        rpc_client = Mock()
        rpc_client.get_transaction.return_value = {
            "hash": tx_hash,
            "from": self.addr.address,
            "to": self.token_on_chain.address,
            "input": f"0xa9059cbb{encoded_args}",
        }
        rpc_client.get_transaction_receipt.return_value = receipt
        token_registry = {self.token_on_chain.address: self.token_on_chain}

        created = EvmLogScanner._process_logs(
            chain=self.chain,
            logs=[first_log, second_log],
            rpc_client=rpc_client,
            token_registry=token_registry,
        )

        self.assertIsNone(created)
        rpc_client.get_transaction.assert_not_called()
        rpc_client.get_transaction_receipt.assert_not_called()
        self.assertEqual(Transfer.objects.count(), 0)

    @patch("chains.service.TransferService.enqueue_processing")
    @patch("evm.scanner.logs.EvmScannerRpcClient.get_transaction_receipt")
    @patch("evm.scanner.logs.EvmScannerRpcClient.get_block_timestamp")
    @patch("evm.scanner.logs.EvmScannerRpcClient.get_logs")
    @patch("evm.scanner.logs.EvmScannerRpcClient.get_latest_block_number")
    def test_manual_rescan_keeps_transfer_idempotent(
        self,
        get_latest_block_number_mock,
        get_logs_mock,
        get_block_timestamp_mock,
        get_transaction_receipt_mock,
        _enqueue_processing_mock,
    ):
        # 手动重扫同一区间会重复看到同一日志，但统一唯一键必须保证不会重复落库。
        get_latest_block_number_mock.return_value = 100
        get_block_timestamp_mock.return_value = 1_700_000_000
        repeated_log = self._build_transfer_log(
            from_address=Web3.to_checksum_address(
                "0x00000000000000000000000000000000000000cc"
            ),
            to_address=self.vault_slot.address,
            block_number=99,
        )
        get_transaction_receipt_mock.return_value = self._build_receipt(repeated_log)
        get_logs_mock.side_effect = [[], [repeated_log], [], [repeated_log]]

        first = EvmLogScanner.scan_chain(chain=self.chain, batch_size=100)
        second = EvmLogScanner.scan_chain(chain=self.chain, batch_size=100)

        self.chain.refresh_from_db()
        self.assertIsNone(first)
        self.assertIsNone(second)
        self.assertEqual(Transfer.objects.count(), 1)
        self.assertEqual(self.chain.scan_cursor_block, 99)

    @patch(
        "currencies.models.Crypto.get_decimals",
        side_effect=AssertionError("scanner should use prefetched token decimals"),
    )
    @patch("chains.service.TransferService.enqueue_processing")
    @patch("evm.scanner.logs.EvmScannerRpcClient.get_transaction_receipt")
    @patch("evm.scanner.logs.EvmScannerRpcClient.get_block_timestamp")
    @patch("evm.scanner.logs.EvmScannerRpcClient.get_logs")
    @patch("evm.scanner.logs.EvmScannerRpcClient.get_latest_block_number")
    def test_scan_chain_uses_crypto_on_chain_decimals_without_extra_lookup(
        self,
        get_latest_block_number_mock,
        get_logs_mock,
        get_block_timestamp_mock,
        get_transaction_receipt_mock,
        _enqueue_processing_mock,
        _crypto_get_decimals_mock,
    ):
        # ERC20 扫描已持有 CryptoOnChain 行数据，应直接复用链特定精度，避免逐条日志额外查库。
        self.token_on_chain.decimals = 6
        self.token_on_chain.save(update_fields=["decimals"])
        get_latest_block_number_mock.return_value = 100
        get_block_timestamp_mock.return_value = 1_700_000_000
        transfer_log = self._build_transfer_log(
            from_address=Web3.to_checksum_address(
                "0x00000000000000000000000000000000000000cc"
            ),
            to_address=self.vault_slot.address,
            value=10**6,
        )
        get_transaction_receipt_mock.return_value = self._build_receipt(transfer_log)
        get_logs_mock.side_effect = [
            [],
            [transfer_log],
            [],
        ]

        EvmLogScanner.scan_chain(chain=self.chain, batch_size=32)

        transfer = Transfer.objects.get()
        self.assertEqual(transfer.amount, Decimal("1"))

    @patch("chains.service.TransferService.create_observed_transfer")
    @patch("evm.scanner.logs.EvmScannerRpcClient.get_logs")
    @patch("evm.scanner.logs.EvmScannerRpcClient.get_latest_block_number")
    def test_scan_chain_ignores_logs_to_unowned_addresses(
        self,
        get_latest_block_number_mock,
        get_logs_mock,
        create_observed_transfer_mock,
    ):
        # 非系统地址相关的日志必须在扫描层被过滤，避免把全链事件都送进业务入口。
        get_latest_block_number_mock.return_value = 40
        get_logs_mock.return_value = [
            self._build_transfer_log(
                from_address=Web3.to_checksum_address(
                    "0x00000000000000000000000000000000000000cc"
                ),
                to_address=Web3.to_checksum_address(
                    "0x00000000000000000000000000000000000000dd"
                ),
                block_number=39,
            )
        ]

        result = EvmLogScanner.scan_chain(chain=self.chain, batch_size=40)

        self.assertIsNone(result)
        create_observed_transfer_mock.assert_not_called()
        self.assertEqual(Transfer.objects.count(), 0)

    @patch("evm.scanner.logs.EvmScannerRpcClient.get_logs")
    @patch("evm.scanner.logs.EvmScannerRpcClient.get_latest_block_number")
    def test_scan_chain_uses_prefixed_transfer_topic_for_rpc_logs(
        self,
        get_latest_block_number_mock,
        get_logs_mock,
    ):
        # 部分 RPC（如 NodeReal）要求日志 topic 必须是 0x 前缀 hex；少前缀会直接报 -32602。
        get_latest_block_number_mock.return_value = 100
        get_logs_mock.return_value = []

        EvmLogScanner.scan_chain(chain=self.chain, batch_size=32)

        topic0_values = [call.kwargs["topic0"] for call in get_logs_mock.call_args_list]
        self.assertIn(
            Web3.to_hex(Web3.keccak(text="Transfer(address,address,uint256)")),
            topic0_values,
        )

    @patch("evm.scanner.logs.EvmScannerRpcClient.get_logs")
    @patch("evm.scanner.logs.EvmScannerRpcClient.get_latest_block_number")
    def test_scan_chain_requests_logs_within_chain_max_block_range(
        self,
        get_latest_block_number_mock,
        get_logs_mock,
    ):
        # RPC 层不再切片，eth_getLogs 的区块跨度只由扫描器按链配置分段控制；
        # 任何一次请求越过 evm_log_max_block_range 都会被节点按跨度上限拒绝。
        Chain.objects.filter(pk=self.chain.pk).update(evm_log_max_block_range=10)
        self.chain.refresh_from_db(fields=["evm_log_max_block_range"])
        self.chain.reset_scan_cursor(100)
        get_latest_block_number_mock.return_value = 126
        get_logs_mock.return_value = []

        EvmLogScanner.scan_chain(chain=self.chain, batch_size=100)

        requested = sorted(
            {
                (call.kwargs["from_block"], call.kwargs["to_block"])
                for call in get_logs_mock.call_args_list
            }
        )
        # 窗口 [97, 125]（回放 4 块、扫到链头前一块），按 10 块一段。
        self.assertEqual(requested, [(97, 106), (107, 116), (117, 125)])

    @patch("evm.scanner.logs.EvmScannerRpcClient.get_logs")
    @patch("evm.scanner.logs.EvmScannerRpcClient.get_latest_block_number")
    def test_scan_chain_commits_progress_per_chunk_on_interrupt(
        self,
        get_latest_block_number_mock,
        get_logs_mock,
    ):
        """扫描窗口按 chunk 提交游标，中断只损失当前这一段。

        一个窗口会被拆成多次 eth_getLogs，中途可能遇到 RPC 失败或进程重启；若等整窗口
        扫完才提交，中断会把已扫完的区块一并回退，下一轮从同一起点重来，节点稍慢
        就永远追不上链头。
        """
        # 走 queryset.update 绕开 Chain.full_clean 的 RPC 连通性校验（测试无真实节点）。
        Chain.objects.filter(pk=self.chain.pk).update(evm_log_max_block_range=10)
        self.chain.refresh_from_db(fields=["evm_log_max_block_range"])
        self.chain.reset_scan_cursor(100)
        get_latest_block_number_mock.return_value = 200

        # 第三个 chunk（from_block=117 起）开始中断，前两段应已落盘。
        def get_logs(*, from_block, **_kwargs):
            if from_block >= 117:
                raise EvmScannerRpcError("node timeout")
            return []

        get_logs_mock.side_effect = get_logs

        with self.assertRaises(EvmScannerRpcError):
            EvmLogScanner.scan_chain(chain=self.chain, batch_size=100)

        self.chain.refresh_from_db()
        self.assertEqual(self.chain.scan_cursor_block, 116)
        self.assertIsNotNone(self.chain.scan_last_error_at)
        self.assertIn("node timeout", self.chain.scan_last_error)

    @patch("evm.scanner.logs.EvmScannerRpcClient.get_logs", return_value=[])
    @patch(
        "evm.scanner.logs.EvmScannerRpcClient.get_latest_block_number", return_value=200
    )
    def test_scan_chain_stops_between_chunks_when_round_budget_exhausted(
        self,
        _get_latest_block_number_mock,
        get_logs_mock,
    ):
        """预算耗尽时只在 chunk 之间收尾：首段照常扫完落盘，之后记失败并上抛。

        截止时刻在开扫前就已过，模拟节点极慢：仍须推进一段，否则每轮原地踏步。
        失败要写进游标，持续撞预算（追不上链头）才会被 /health/scanning 报出来。
        """
        from chains.scanning import ScanRoundBudgetExceeded

        Chain.objects.filter(pk=self.chain.pk).update(evm_log_max_block_range=10)
        self.chain.refresh_from_db(fields=["evm_log_max_block_range"])
        self.chain.reset_scan_cursor(100)

        with self.assertRaises(ScanRoundBudgetExceeded):
            EvmLogScanner.scan_chain(
                chain=self.chain, batch_size=100, deadline=time.monotonic() - 1
            )

        # 窗口从 97 起（回放 4 块），只扫了首段 [97, 106]。
        self.assertEqual(
            {call.kwargs["from_block"] for call in get_logs_mock.call_args_list}, {97}
        )
        self.chain.refresh_from_db()
        self.assertEqual(self.chain.scan_cursor_block, 106)
        self.assertIsNotNone(self.chain.scan_last_error_at)
        self.assertIn("ScanRoundBudgetExceeded", self.chain.scan_last_error)

    @patch("evm.scanner.logs.EvmScannerRpcClient.get_logs")
    @patch("evm.scanner.logs.EvmScannerRpcClient.get_latest_block_number")
    def test_scan_chain_advances_cursor_when_no_tokens_configured(
        self,
        get_latest_block_number_mock,
        get_logs_mock,
    ):
        # 即使链上尚未配置 ERC20 合约，统一日志扫描仍会扫描 Xcash 合约事件。
        self.token_on_chain.delete()
        get_latest_block_number_mock.return_value = 100

        result = EvmLogScanner.scan_chain(chain=self.chain, batch_size=32)

        self.chain.refresh_from_db()
        self.assertIsNone(result)
        self.assertEqual(self.chain.scan_cursor_block, 99)
        self.assertEqual(get_logs_mock.call_count, 1)
        self.assertIsNone(get_logs_mock.call_args.kwargs["addresses"])

    @patch("evm.scanner.logs.EvmScannerRpcClient.get_logs")
    @patch("evm.scanner.logs.EvmScannerRpcClient.get_latest_block_number")
    def test_scan_chain_never_rewinds_chain_latest_block_number(
        self,
        get_latest_block_number_mock,
        get_logs_mock,
    ):
        # 扫描链路只接受更高链高，避免异常 RPC / 节点回退把确认进度倒拨。
        Chain.objects.filter(pk=self.chain.pk).update(latest_block_number=200)
        self.chain.refresh_from_db()
        self.chain.reset_scan_cursor(100)
        get_latest_block_number_mock.return_value = 120
        get_logs_mock.return_value = []

        EvmLogScanner.scan_chain(chain=self.chain, batch_size=32)

        self.chain.refresh_from_db()
        self.assertEqual(self.chain.latest_block_number, 200)

    @patch("chains.tasks.enqueue_due_confirmations")
    @patch("evm.scanner.logs.EvmLogScanner.scan_range")
    @patch("evm.scanner.logs.EvmScannerRpcClient.get_latest_block_number")
    def test_scan_failure_does_not_block_confirmation_dispatch(
        self,
        get_latest_block_number_mock,
        scan_range_mock,
        enqueue_due_confirmations_mock,
    ):
        """扫描段抛出非 RPC 异常时，本轮确认派发仍要照常执行，循环也不中断。"""
        Transfer.objects.create(
            chain=self.chain,
            block=10,
            block_hash="0x" + "13" * 32,
            hash="0x" + "14" * 32,
            crypto=self.token,
            from_address=self.addr.address,
            to_address=self.vault_slot.address,
            value=1,
            amount=Decimal("1"),
            timestamp=1,
            datetime=timezone.now(),
            processed_at=timezone.now(),
        )

        # 真实执行刷新链高与确认派发，只在后续日志扫描阶段注入故障。
        get_latest_block_number_mock.return_value = 20
        scan_range_mock.side_effect = RuntimeError("scanner exploded")

        ChainLoop(self.chain).run_once()

        enqueue_due_confirmations_mock.assert_called_once_with(self.chain)

    @patch("chains.tasks.enqueue_due_confirmations")
    @patch("evm.scanner.logs.EvmLogScanner.scan_range")
    @patch("evm.scanner.logs.EvmScannerRpcClient.get_latest_block_number")
    def test_scan_evm_chain_dispatches_confirmation_checks_after_block_advance(
        self,
        get_latest_block_number_mock,
        scan_range_mock,
        enqueue_due_confirmations_mock,
    ):
        # EVM 链高由扫描链路刷新；一旦高度前进，已完成业务归类的 CONFIRMING
        # 转账必须继续进入统一确认检查，替代旧的 update_latest_block beat。
        Transfer.objects.create(
            chain=self.chain,
            block=10,
            block_hash="0x" + "11" * 32,
            hash="0x" + "12" * 32,
            crypto=self.token,
            from_address=self.addr.address,
            to_address=self.vault_slot.address,
            value=1,
            amount=Decimal("1"),
            timestamp=1,
            datetime=timezone.now(),
            processed_at=timezone.now(),
        )

        get_latest_block_number_mock.return_value = 20
        scan_range_mock.return_value = None

        ChainLoop(self.chain).run_once()

        enqueue_due_confirmations_mock.assert_called_once_with(self.chain)

    @patch("evm.scanner.logs.EvmObservedTransferProcessor.process")
    def test_owned_matching_queries_recipients_first_then_senders_of_hits(
        self,
        process_mock,
    ):
        # 第一段只拿收款方查库，与本系统无关的转账（两端都是外部地址）不进候选；
        # 第二段只查询系统控制的付款方，不能把商户钱包直收地址排除在外部充值之外。
        other_slot = VaultSlot.objects.create(
            customer=Customer.objects.create(project=self.project, uid="scanner-b"),
            usage=VaultSlotUsage.DEPOSIT,
            chain=self.chain,
            address=Web3.to_checksum_address("0x" + "bd" * 20),
            salt=b"\x02" * 32,
        )
        external_payer = Web3.to_checksum_address("0x" + "e1" * 20)
        unrelated_from = Web3.to_checksum_address("0x" + "e2" * 20)
        unrelated_to = Web3.to_checksum_address("0x" + "e3" * 20)
        logs = [
            self._build_transfer_log(
                from_address=external_payer, to_address=self.vault_slot.address
            ),
            self._build_transfer_log(
                from_address=other_slot.address,
                to_address=self.vault_slot.address,
                log_index=6,
            ),
            self._build_transfer_log(
                from_address=unrelated_from, to_address=unrelated_to, log_index=7
            ),
        ]

        with (
            patch(
                "evm.scanner.logs.load_owned_addresses_for_candidates",
                wraps=load_owned_addresses_for_candidates,
            ) as lookup_mock,
            patch(
                "evm.scanner.logs.load_internal_sender_addresses_for_candidates",
                wraps=load_internal_sender_addresses_for_candidates,
            ) as sender_lookup_mock,
        ):
            EvmLogScanner._process_logs(
                chain=self.chain,
                logs=logs,
                rpc_client=Mock(),
                token_registry={self.token_on_chain.address: self.token_on_chain},
            )

        queried = [call.kwargs["addresses"] for call in lookup_mock.call_args_list]
        self.assertEqual(
            queried,
            [{self.vault_slot.address, unrelated_to}],
        )
        sender_lookup_mock.assert_called_once_with(
            chain=self.chain, addresses={external_payer, other_slot.address}
        )
        owned = process_mock.call_args.kwargs["owned_addresses"]
        self.assertEqual(owned, {self.vault_slot.address})
        self.assertEqual(
            process_mock.call_args.kwargs["internal_sender_addresses"],
            {other_slot.address},
        )

    @patch("chains.service.TransferService.enqueue_processing")
    def test_direct_address_only_ingests_transfers_settling_an_invoice(
        self, enqueue_processing_mock
    ):
        # 直收地址无所有权证明：登记一个高频地址（如交易所热钱包）就能把它的全部流水
        # 引进来。只有金额与待支付账单 pay_amount 精确相等、可能结算账单的转入才落库，
        # 其余转入连 receipt 都不拉。
        differ_address = Web3.to_checksum_address("0x" + "d1" * 20)
        DifferRecipientAddress.objects.create(
            project=self.project,
            chain_type=ChainType.EVM,
            address=differ_address,
        )
        Fiat.objects.get_or_create(code="USD")
        Invoice.objects.create(
            project=self.project,
            out_no="evm-differ-gate",
            title="EVM differ invoice",
            currency_id="USD",
            amount=Decimal("12.5"),
            methods={self.token.symbol: [self.chain.code]},
            chain=self.chain,
            crypto=self.token,
            pay_address=differ_address,
            pay_amount=Decimal("12.5"),
            status=InvoiceStatus.WAITING,
            expires_at=timezone.now() + timedelta(minutes=10),
        )
        payer = Web3.to_checksum_address("0x" + "ee" * 20)
        settling_log = self._build_transfer_log(
            from_address=payer,
            to_address=differ_address,
            value=125 * 10**17,
            log_index=1,
        )
        settling_log["transactionHash"] = bytes.fromhex("01" * 32)
        unrelated_log = self._build_transfer_log(
            from_address=payer,
            to_address=differ_address,
            value=3 * 10**18,
            log_index=2,
        )
        unrelated_log["transactionHash"] = bytes.fromhex("02" * 32)
        rpc = Mock()
        rpc.get_transaction_receipt.return_value = self._build_receipt(settling_log)
        rpc.get_block_timestamp.return_value = 1_700_000_000

        EvmLogScanner._process_logs(
            chain=self.chain,
            logs=[settling_log, unrelated_log],
            rpc_client=rpc,
            token_registry={self.token_on_chain.address: self.token_on_chain},
        )

        transfer = Transfer.objects.get(chain=self.chain)
        self.assertEqual(transfer.hash, Web3.to_hex(settling_log["transactionHash"]))
        self.assertEqual(transfer.amount, Decimal("12.5"))
        rpc.get_transaction_receipt.assert_called_once_with(tx_hash=transfer.hash)
        enqueue_processing_mock.assert_called_once()

    @patch("chains.service.TransferService.enqueue_processing")
    def test_merchant_wallet_can_deposit_and_replay_without_duplicate(
        self, enqueue_processing_mock
    ):
        # 商户可用本项目或其他项目的钱包直收地址充值；停用仅影响新账单分配，
        # 同一窗口中该钱包也收到另一笔付款时，仍不能误判它发出的充值为内部交易。
        other_project = Project.objects.create(name="Merchant wallet owner")
        for index, (project, active) in enumerate(
            [(self.project, True), (other_project, True), (other_project, False)]
        ):
            with self.subTest(project=project.pk, active=active):
                payer = Web3.to_checksum_address("0x" + f"{210 + index:02x}" * 20)
                DifferRecipientAddress.objects.create(
                    project=project,
                    chain_type=ChainType.EVM,
                    address=payer,
                    active=active,
                )
                deposit_log = self._build_transfer_log(
                    from_address=payer,
                    to_address=self.vault_slot.address,
                    value=100 * 10**18,
                )
                deposit_log["transactionHash"] = bytes([index + 1]) * 32
                incoming_log = self._build_transfer_log(
                    from_address=Web3.to_checksum_address("0x" + "ee" * 20),
                    to_address=payer,
                    log_index=6,
                )
                incoming_log["transactionHash"] = bytes([index + 11]) * 32
                rpc = Mock()
                receipts = {
                    Web3.to_hex(log["transactionHash"]): self._build_receipt(log)
                    for log in [deposit_log, incoming_log]
                }
                rpc.get_transaction_receipt.side_effect = (
                    lambda *, tx_hash, receipts=receipts: receipts[tx_hash]
                )
                rpc.get_block_timestamp.return_value = 1_700_000_000
                for _ in range(2):
                    EvmLogScanner._process_logs(
                        chain=self.chain,
                        logs=[incoming_log, deposit_log],
                        rpc_client=rpc,
                        token_registry={
                            self.token_on_chain.address: self.token_on_chain
                        },
                    )
                transfer = Transfer.objects.get(
                    hash=Web3.to_hex(deposit_log["transactionHash"])
                )
                self.assertEqual(transfer.from_address, payer)
                self.assertEqual(transfer.to_address, self.vault_slot.address)
                self.assertEqual(transfer.amount, Decimal("100"))
                self.assertEqual(transfer.event_index, 0)
                self.assertEqual(
                    sum(
                        call.args[0].pk == transfer.pk
                        for call in enqueue_processing_mock.call_args_list
                    ),
                    1,
                )

    @patch("chains.service.TransferService.enqueue_processing")
    def test_scanner_excludes_system_wallet_and_slot_senders(self, enqueue_mock):
        for sender in [self.addr.address, self.vault_slot.address]:
            with self.subTest(sender=sender):
                EvmLogScanner._process_logs(
                    chain=self.chain,
                    logs=[
                        self._build_transfer_log(
                            from_address=sender, to_address=self.vault_slot.address
                        )
                    ],
                    rpc_client=Mock(),
                    token_registry={self.token_on_chain.address: self.token_on_chain},
                )
        self.assertFalse(Transfer.objects.exists())
        enqueue_mock.assert_not_called()

    def test_candidate_lookup_includes_vault_slots_and_excludes_system_addresses(self):
        # scanner 只观察本轮日志候选中的 VaultSlot 等入账地址，热钱包 Address 不承接外部入账。
        owned_addresses = load_owned_addresses_for_candidates(
            chain=self.chain,
            addresses={self.vault_slot.address, self.addr.address},
        )

        self.assertIn(self.vault_slot.address, owned_addresses)
        self.assertNotIn(self.addr.address, owned_addresses)

    @patch(
        "evm.scanner.logs.EvmScannerRpcClient.get_latest_block_number",
        side_effect=EvmScannerRpcError("rpc timeout"),
    )
    def test_erc20_scan_records_cursor_error_when_rpc_fails(
        self, _get_latest_block_number_mock
    ):
        # RPC 失败后必须把错误留在游标上，方便后台与运维定位扫描停滞原因。
        with self.assertRaises(EvmScannerRpcError):
            EvmLogScanner.scan_chain(chain=self.chain, batch_size=32)

        self.chain.refresh_from_db()
        self.assertEqual(self.chain.scan_cursor_block, 0)
        self.assertEqual(self.chain.scan_last_error, "rpc timeout")
        self.assertIsNotNone(self.chain.scan_last_error_at)

    def test_erc20_scan_records_full_cursor_error_when_rpc_error_is_long(self):
        # RPC 供应商返回的长错误通常包含限制规则和建议查询范围，游标必须完整保留。
        long_error = "rpc limit exceeded: " + "x" * 360

        with (
            patch(
                "evm.scanner.logs.EvmScannerRpcClient.get_latest_block_number",
                side_effect=EvmScannerRpcError(long_error),
            ),
            self.assertRaises(EvmScannerRpcError),
        ):
            EvmLogScanner.scan_chain(chain=self.chain, batch_size=32)

        self.chain.refresh_from_db()
        self.assertEqual(self.chain.scan_last_error, long_error)

    @patch("chains.service.TransferService.create_observed_transfer")
    @patch("evm.scanner.logs.EvmScannerRpcClient.get_logs")
    @patch("evm.scanner.logs.EvmScannerRpcClient.get_latest_block_number")
    def test_erc20_scan_ignores_zero_value_transfer(
        self,
        get_latest_block_number_mock,
        get_logs_mock,
        create_observed_transfer_mock,
    ):
        # ERC20 Transfer 事件 value=0 无业务意义（如某些代币的 approve 触发），应在扫描层过滤。
        get_latest_block_number_mock.return_value = 40
        get_logs_mock.return_value = [
            self._build_transfer_log(
                from_address=Web3.to_checksum_address(
                    "0x00000000000000000000000000000000000000cc"
                ),
                to_address=self.vault_slot.address,
                value=0,
                block_number=39,
            )
        ]

        result = EvmLogScanner.scan_chain(chain=self.chain, batch_size=40)

        self.assertIsNone(result)
        create_observed_transfer_mock.assert_not_called()
